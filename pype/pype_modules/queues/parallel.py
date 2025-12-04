"""Improved parallel queue using ResourceManager and TaskScheduler.

This is a refactored version of parallel.py that uses the new queue
architecture (ResourceManager + TaskScheduler) while maintaining
identical functionality.

Features:
- Local execution with CPU/memory limits
- Multiprocessing pool for parallel task execution
- Dependency tracking via pipeline_runtime.yaml
- Better code organization and testability
"""

import os
import shlex
import subprocess
import sys
import time
from multiprocessing import Pool, Queue
from typing import Any, Dict, List, Optional, Tuple

import yaml
from psutil import cpu_count, virtual_memory

from pype.__config__ import PYPE_MEM, PYPE_NCPU
from pype.misc import bases_format
from pype.utils.compute_bio_api import initialize_api_watcher, stop_api_watchers
from pype.utils.progress import ProgressDisplay
from pype.utils.queues import (
    JobStatus,
    ResourceManager,
    TaskScheduler,
    update_job_status,
    yaml_dump,
)

# Configuration
if PYPE_NCPU:
    MAX_CPU = int(PYPE_NCPU)
else:
    MAX_CPU = cpu_count()

if PYPE_MEM:
    MAX_MEM = bases_format(PYPE_MEM, 1024)
else:
    MAX_MEM = virtual_memory()[1]

POLL_INTERVAL = 1  # seconds


class LocalResourceManager(ResourceManager):
    """Manage local CPU and memory resources for parallel execution.

    Tracks CPU and memory allocation for tasks running in the local
    multiprocessing pool.
    """

    def __init__(self, max_cpus: int, max_mem: int):
        """Initialize resource manager.

        Args:
            max_cpus: Maximum CPUs to use
            max_mem: Maximum memory in bytes
        """
        self.max_cpus = max_cpus
        self.max_mem = max_mem
        self.allocated = {}  # task_id -> (cpus, mem)

    def can_allocate(self, cpus: int, mem: int) -> bool:
        """Check if we have CPU and memory available.

        Args:
            cpus: CPUs required for task
            mem: Memory required in bytes

        Returns:
            True if resources are available
        """
        used_cpu = sum(c for c, m in self.allocated.values())
        used_mem = sum(m for c, m in self.allocated.values())

        return used_cpu + cpus <= self.max_cpus and used_mem + mem <= self.max_mem

    def allocate(self, task_id: str, cpus: int, mem: int) -> None:
        """Reserve resources for a task.

        Args:
            task_id: Task identifier
            cpus: CPUs to allocate
            mem: Memory to allocate in bytes
        """
        if not self.can_allocate(cpus, mem):
            raise RuntimeError(
                f"Cannot allocate {cpus} CPUs and {mem} bytes for {task_id}"
            )
        self.allocated[task_id] = (cpus, mem)

    def release(self, task_id: str) -> None:
        """Free resources used by a task.

        Args:
            task_id: Task identifier
        """
        if task_id in self.allocated:
            del self.allocated[task_id]

    def get_stats(self) -> Dict[str, Any]:
        """Get current resource utilization.

        Returns:
            dict with CPU and memory statistics
        """
        used_cpu = sum(c for c, m in self.allocated.values())
        used_mem = sum(m for c, m in self.allocated.values())

        return {
            "used_cpus": used_cpu,
            "max_cpus": self.max_cpus,
            "pct_cpu": 100.0 * used_cpu / self.max_cpus if self.max_cpus > 0 else 0,
            "used_mem": used_mem,
            "max_mem": self.max_mem,
            "pct_mem": 100.0 * used_mem / self.max_mem if self.max_mem > 0 else 0,
            "running_tasks": len(self.allocated),
        }


def submit(
    command: str,
    snippet_name: str,
    requirements: Dict[str, Any],
    dependencies: list,
    log: Any,
    profile: str,
    batch_id: Optional[str] = None,
) -> str:
    """Queue a job for local execution.

    Args:
        command: Bare snippet command
        snippet_name: Human-readable job name
        requirements: Resource requirements dict
        dependencies: List of job IDs to depend on
        log: Logger object
        profile: Profile name
        batch_id: Optional batch identifier for grouping related jobs

    Returns:
        Job run_id
    """
    run_id = yaml_dump(
        command, snippet_name, requirements, dependencies, log, profile, batch_id
    )
    return run_id


def _get_task_requirements(task_data: Dict[str, Any]) -> Tuple[int, int]:
    """Extract CPU and memory requirements from task.

    Args:
        task_data: Task data dict from runtime.yaml

    Returns:
        Tuple of (cpus, mem_bytes)
    """
    requirements = task_data.get("requirements", {})

    try:
        cpus = int(requirements.get("ncpu", 1))
    except (ValueError, TypeError):
        cpus = 1

    try:
        mem = bases_format(requirements.get("mem", "1gb"), 1024)
    except (ValueError, TypeError):
        mem = 1024**3  # Default 1GB

    return cpus, mem


def _worker_process(queue: Queue, runtime_file: str, log_parent: Any) -> None:
    """Worker process that executes queued tasks.

    Args:
        queue: Multiprocessing queue with tasks
        runtime_file: Path to pipeline_runtime.yaml
        log_parent: Parent logger for status updates
    """
    while True:
        task_id, task_data = queue.get(True)

        # Mark as running
        update_job_status(runtime_file, task_id, "running")

        # Execute command
        command_str = task_data["command"]
        command_list = shlex.split(command_str)

        # Extract log directory from command
        try:
            log_index = command_list.index("--log")
            log_path = command_list[log_index + 1]
        except (ValueError, IndexError):
            log_parent.log.error(
                f"Could not extract log path from command: {command_str}"
            )
            update_job_status(
                runtime_file, task_id, "failed", error_msg="Could not extract log path"
            )
            continue

        # Prepare stdout/stderr paths
        stdout = os.path.join(log_path, "stdout")
        stderr = os.path.join(log_path, "stderr")

        # Execute with output redirection
        try:
            with open(stdout, "wt") as out, open(stderr, "wt") as err:
                proc = subprocess.Popen(command_list, stdout=out, stderr=err)
                exit_code = proc.wait()

            # Update status based on exit code
            if exit_code == 0:
                update_job_status(runtime_file, task_id, "completed")
            else:
                update_job_status(
                    runtime_file, task_id, "failed", error_msg=f"Exit code: {exit_code}"
                )
        except Exception as e:
            update_job_status(runtime_file, task_id, "failed", error_msg=str(e))


def _show_progress(
    scheduler: TaskScheduler,
    resources: LocalResourceManager,
    log: Any,
    total: int,
    progress_display: Optional[ProgressDisplay] = None,
) -> None:
    """Display progress information.

    Args:
        scheduler: TaskScheduler instance
        resources: LocalResourceManager instance
        log: Logger object
        total: Total number of tasks
        progress_display: Optional ProgressDisplay for rich output
    """
    stats = scheduler.get_stats()
    res_stats = resources.get_stats()

    # Use progress display if available (shows job names + colors)
    if progress_display:
        # Filter out metadata entries (keys starting with __)
        jobs = [(k, v) for k, v in scheduler.runtime.items() if not k.startswith("__")]
        progress_display.show_pipeline_status(jobs, stats, res_stats)
    else:
        # Fallback to simple text progress
        completed = stats["completed"]
        pending = stats["pending"]
        running = res_stats["running_tasks"]

        pct_complete = 100.0 * completed / total if total > 0 else 0

        msg = (
            f"[{completed}/{total}] {pct_complete:.1f}% | "
            f"{running} running | "
            f"CPU {res_stats['pct_cpu']:.1f}% ({res_stats['used_cpus']}/{res_stats['max_cpus']}) | "
            f"Mem {res_stats['pct_mem']:.1f}% ({res_stats['used_mem']}/{res_stats['max_mem']} bytes)"
        )

        log.log.info(msg)
        progress(completed, total, msg)


def _check_for_blocked_jobs(
    scheduler: TaskScheduler,
    resources: LocalResourceManager,
    log: Any,
) -> Tuple[bool, Optional[str], Optional[List[str]]]:
    """Check if pipeline has jobs that cannot make progress.

    Uses candidate job detection:
    - Candidate jobs = ready jobs (can start now) + running jobs (executing)
    - If candidate jobs < pending jobs, some jobs are blocked

    Returns:
        Tuple of (has_blocked_jobs, diagnostic_message, blocked_job_ids)
    """
    stats = scheduler.get_stats()
    pending_count = stats["pending"]

    if pending_count == 0:
        return False, None, None

    # Calculate candidate jobs (jobs that can run or are running)
    ready_jobs = scheduler.get_ready_jobs()
    submitted_jobs = scheduler.get_submitted_jobs()
    candidate_count = len(ready_jobs) + len(submitted_jobs)

    # If candidate < pending, some jobs are blocked
    if candidate_count >= pending_count:
        return False, None, None

    blocked_count = pending_count - candidate_count

    # Analyze why jobs are blocked
    blocked_by_deps = scheduler.get_blocked_by_failed_deps()
    blocked_by_resources = scheduler.get_blocked_by_resources(resources)

    reason_lines = [
        "=" * 80,
        "WARNING: BLOCKED JOBS DETECTED",
        "=" * 80,
        f"Pipeline has jobs that cannot make progress",
        f"  Pending jobs: {pending_count}",
        f"  Candidate jobs (ready + running): {candidate_count}",
        f"  Blocked jobs: {blocked_count}",
    ]

    all_blocked_ids = []

    # Report jobs blocked by failed dependencies
    if blocked_by_deps:
        blocked_by_deps_ids = [run_id for run_id, _, _ in blocked_by_deps]
        all_blocked_ids.extend(blocked_by_deps_ids)

        reason_lines.append("")
        reason_lines.append("Jobs blocked by failed dependencies:")
        for run_id, job_data, failed_deps in blocked_by_deps[:10]:  # Show first 10
            job_name = job_data.get("name", run_id[:12])
            reason_lines.append(f"    - {job_name} (run_id: {run_id[:12]})")
            failed_dep_names = ", ".join([d[:12] for d in failed_deps])
            reason_lines.append(f"      Blocked by failed: {failed_dep_names}")

        if len(blocked_by_deps) > 10:
            reason_lines.append(f"    ... and {len(blocked_by_deps) - 10} more")

    # Report jobs blocked by impossible resources
    if blocked_by_resources:
        blocked_by_resource_ids = [run_id for run_id, _, _, _ in blocked_by_resources]
        all_blocked_ids.extend(blocked_by_resource_ids)

        reason_lines.append("")
        reason_lines.append("Jobs blocked by insufficient system resources:")
        for run_id, job_data, req_cpu, req_mem in blocked_by_resources[:5]:  # Show first 5
            job_name = job_data.get("name", run_id[:12])
            req_mem_gb = req_mem / (1024**3)
            max_mem_gb = resources.max_mem / (1024**3)
            reason_lines.append(f"    - {job_name} (run_id: {run_id[:12]})")
            reason_lines.append(
                f"      Requires: {req_cpu} CPUs, {req_mem_gb:.2f} GB memory"
            )
            reason_lines.append(
                f"      System max: {resources.max_cpus} CPUs, {max_mem_gb:.2f} GB memory"
            )

        if len(blocked_by_resources) > 5:
            reason_lines.append(f"    ... and {len(blocked_by_resources) - 5} more")

    reason_lines.append("=" * 80)

    reason = "\n".join(reason_lines)

    # De-duplicate blocked job IDs
    all_blocked_ids = list(set(all_blocked_ids))

    return True, reason, all_blocked_ids


def post_run(log: Any) -> None:
    """Execute all queued jobs with resource management.

    Main loop that:
    1. Gets ready jobs (dependencies satisfied)
    2. Checks if resources are available
    3. Submits to worker pool
    4. Monitors for completion
    5. Repeats until all jobs done

    Args:
        log: Logger object with __path__ attribute
    """
    log.add_log("parallel_run")
    queuelog = log.programs_logs["parallel_run"]

    root_dir = log.__path__
    runtime_file = os.path.join(root_dir, "pipeline_runtime.yaml")

    queuelog.log.info("=" * 80)
    queuelog.log.info("Parallel Queue Execution")
    queuelog.log.info("=" * 80)
    queuelog.log.info(f"Max CPUs: {MAX_CPU}")
    queuelog.log.info(f"Max Memory: {MAX_MEM} bytes")

    # Initialize components
    resources = LocalResourceManager(MAX_CPU, MAX_MEM)
    scheduler = TaskScheduler(runtime_file, resources, queuelog)
    progress_display = ProgressDisplay()

    if scheduler.is_complete():
        queuelog.log.info("No jobs to execute")
        return

    # Count actual jobs, excluding metadata entries (keys starting with __)
    total_jobs = len([k for k in scheduler.runtime.keys() if not k.startswith("__")])
    queuelog.log.info(f"Total jobs: {total_jobs}")

    # Create worker pool
    task_queue = Queue()
    queuelog.log.info(f"Starting worker pool with {MAX_CPU} processes")
    pool = Pool(MAX_CPU, _worker_process, (task_queue, runtime_file, queuelog))

    # Initialize API watchers for compute.bio monitoring (optional)
    # Check if there's an existing run_id and worker_id in metadata (for resume)
    existing_run_id = None
    existing_worker_id = None
    try:
        import yaml

        if os.path.isfile(runtime_file):
            with open(runtime_file, "r") as f:
                runtime_data = yaml.safe_load(f) or {}
                metadata = runtime_data.get("__pipeline_metadata__", {})
                existing_run_id = metadata.get("run_id")
                existing_worker_id = metadata.get("worker_id")
                if existing_run_id:
                    queuelog.log.info(
                        f"Found existing run_id in metadata: {existing_run_id}"
                    )
                if existing_worker_id:
                    queuelog.log.info(
                        f"Found existing worker_id in metadata: {existing_worker_id}"
                    )
    except Exception as e:
        queuelog.log.debug(f"Could not read existing run_id/worker_id: {e}")

    api_client, progress_watcher, command_watcher, api_success = initialize_api_watcher(
        runtime_file,
        queuelog,
        existing_run_id=existing_run_id,
        existing_worker_id=existing_worker_id,
    )
    if api_success:
        queuelog.log.info("API watchers initialized and running")

        # Save run_id, run_hash, and worker_id to metadata if this is a new registration
        if api_client and api_client.pipeline_id and existing_run_id is None:
            try:
                # Update runtime YAML directly with run_id, run_hash, and worker_id
                with open(runtime_file, "r") as f:
                    runtime_data = yaml.safe_load(f) or {}

                if "__pipeline_metadata__" in runtime_data:
                    runtime_data["__pipeline_metadata__"]["run_id"] = (
                        api_client.pipeline_id
                    )
                    runtime_data["__pipeline_metadata__"]["run_hash"] = (
                        api_client.pipeline_hash
                    )
                    runtime_data["__pipeline_metadata__"]["worker_id"] = (
                        api_client.worker_id
                    )

                    with open(runtime_file, "w") as f:
                        yaml.dump(
                            runtime_data, f, default_flow_style=False, sort_keys=False
                        )

                    queuelog.log.info(
                        f"Saved run_id {api_client.pipeline_id} and worker_id {api_client.worker_id} to metadata"
                    )
                else:
                    queuelog.log.warning(
                        "No __pipeline_metadata__ section found in runtime YAML"
                    )
            except Exception as e:
                queuelog.log.warning(
                    f"Failed to save run_id/worker_id to metadata: {e}"
                )
    else:
        queuelog.log.info("API integration not configured or failed to initialize")

    # Main execution loop
    iteration = 0
    shutdown_pending = False  # Set to True when blocked jobs detected, wait for running jobs to finish
    initial_jobs_observed = False  # Track if we've seen jobs start executing
    while not scheduler.is_complete():
        iteration += 1

        # Reload runtime to pick up job completions from workers
        scheduler.reload()

        # Check for blocked jobs (unless already shutting down)
        # Only check after jobs have completed/failed and we can't make progress
        # This prevents false positives on pipelines with normal dependency chains
        has_blocked = False
        blocked_ids = None

        if not shutdown_pending:
            submitted_jobs = scheduler.get_submitted_jobs()
            if len(submitted_jobs) > 0:
                initial_jobs_observed = True

            # Check for blocked jobs only if:
            # 1. We've had submitted jobs in a previous iteration, AND
            # 2. Now either no ready jobs remain OR no submitted jobs are running
            # (This prevents false positives when jobs are just queued/submitted)
            ready_jobs = scheduler.get_ready_jobs()

            # Count how many jobs have failed or completed
            stats = scheduler.get_stats()
            has_completed_or_failed = (stats["completed"] + stats["failed"]) > 0

            # Only trigger blocking check if:
            # - We have no ready jobs (all pending blocked by dependencies), AND
            # - We have no submitted jobs (nothing running to unblock them), AND
            # - Some jobs have failed (indicating a problem)
            should_check_blocking = (
                len(ready_jobs) == 0 and
                len(submitted_jobs) == 0 and
                has_completed_or_failed
            )

            if should_check_blocking:
                has_blocked, block_reason, blocked_ids = _check_for_blocked_jobs(
                    scheduler, resources, queuelog
                )

                if has_blocked:
                    # Log the diagnostic information
                    queuelog.log.warning("")
                    for line in block_reason.split("\n"):
                        queuelog.log.warning(line)
                    queuelog.log.warning("")

                    # Count running jobs
                    submitted_jobs = scheduler.get_submitted_jobs()
                    running_count = len(submitted_jobs)

                    if running_count > 0:
                        queuelog.log.warning(
                            f"Waiting for {running_count} running job(s) to complete before shutdown..."
                        )
                        queuelog.log.warning("=" * 80)

                    shutdown_pending = True

        # Check for completed jobs and release resources FIRST
        # This must happen before trying to allocate resources for new jobs
        # We need to check all jobs, not just submitted ones, because completed jobs
        # still have resources allocated that need to be released
        for task_id, task_data in scheduler.runtime.items():
            status = task_data.get("status")
            if status in ("completed", "failed", "cancelled"):
                # Only release if still allocated (avoid double-release)
                if task_id in resources.allocated:
                    resources.release(task_id)
                    queuelog.log.info(f"Job {task_id} {status}")

        # If shutdown is pending, check if any jobs are still running
        if shutdown_pending:
            submitted_jobs = scheduler.get_submitted_jobs()
            if len(submitted_jobs) == 0:
                # No more jobs running, time to exit gracefully
                queuelog.log.warning("=" * 80)
                queuelog.log.warning("GRACEFUL SHUTDOWN - NO MORE JOBS CAN RUN")
                queuelog.log.warning("=" * 80)

                # Mark blocked jobs as CANCELLED (if we have their IDs)
                if has_blocked and blocked_ids:
                    queuelog.log.info(f"Marking {len(blocked_ids)} blocked jobs as CANCELLED")
                    for job_id in blocked_ids:
                        update_job_status(
                            runtime_file,
                            job_id,
                            JobStatus.CANCELLED.value,
                            error_msg="Blocked by pipeline stall",
                        )

                # Break out of loop
                break

            # Continue waiting for running jobs
        else:
            # Get jobs ready to submit
            ready_jobs = scheduler.get_ready_jobs()

            # Submit those that have resources available
            if ready_jobs:
                submitted_this_iter = 0
                for task_id, task_data in ready_jobs:
                    cpus, mem = _get_task_requirements(task_data)

                    # Check if we have resources
                    if resources.can_allocate(cpus, mem):
                        try:
                            resources.allocate(task_id, cpus, mem)
                            # Mark as submitted before adding to queue
                            update_job_status(
                                runtime_file, task_id, JobStatus.SUBMITTED.value
                            )
                            task_queue.put((task_id, task_data))
                            submitted_this_iter += 1
                            queuelog.log.info(
                                f"Submitted {task_id} ({cpus} CPU, {mem} bytes)"
                            )
                        except RuntimeError as e:
                            queuelog.log.error(f"Failed to submit {task_id}: {e}")

                if submitted_this_iter > 0:
                    queuelog.log.info(
                        f"Submitted {submitted_this_iter} jobs this iteration"
                    )

        # Show progress with friendly names and optional rich formatting
        _show_progress(scheduler, resources, queuelog, total_jobs, progress_display)

        time.sleep(POLL_INTERVAL)

    # Send final progress update before stopping watchers
    if api_success and api_client:
        try:
            queuelog.log.info("Sending final progress update...")
            api_client.send_progress(runtime_file)
            queuelog.log.info("Final progress update sent")
        except Exception as e:
            queuelog.log.error(f"Failed to send final progress update: {e}")

    # Stop API watchers before pool cleanup
    if api_success:
        stop_api_watchers(progress_watcher, command_watcher, queuelog)
        queuelog.log.info("API watchers stopped")

    # Cleanup
    pool.close()
    pool.terminate()

    # Reload to get final job statuses from the YAML file
    scheduler.reload()

    # Show final job status table before summary
    queuelog.log.info("Final job statuses:")
    _show_progress(scheduler, resources, queuelog, total_jobs, progress_display)

    # Show final summary with friendly job information
    final_stats = scheduler.get_stats()
    progress_display.show_summary(
        total_jobs=total_jobs,
        completed=final_stats["completed"],
        failed=final_stats["failed"],
        cancelled=final_stats.get("cancelled", 0),
    )

    # Report final pipeline status
    if final_stats["failed"] > 0 or final_stats.get("cancelled", 0) > 0:
        queuelog.log.error(
            f"Pipeline completed with errors: "
            f"{final_stats['failed']} failed, {final_stats.get('cancelled', 0)} cancelled"
        )


def progress(count: int, total: int, status: str = "", bar_len: int = 60) -> None:
    """Display progress bar.

    Args:
        count: Current progress
        total: Total items
        status: Status message
        bar_len: Length of progress bar
    """
    filled_len = int(round(bar_len * count / float(total)))
    percents = round(100.0 * count / float(total), 1)
    bar = "=" * filled_len + "-" * (bar_len - filled_len)

    if percents < 100:
        sys.stdout.write(f"[{bar}] {percents}% ...{status}\r")
        sys.stdout.flush()
    else:
        sys.stdout.write(f"[{bar}] {percents}% ...{status}\n")
