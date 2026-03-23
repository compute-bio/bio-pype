"""Simplified parallel queue using handler-based architecture.

This is the minimal implementation showing how to use QueueCommandHandler.
All queue-specific logic is in ParallelCommandHandler.
All orchestration logic is in BaseQueue.
"""

import os
import shlex
import signal
import subprocess
from multiprocessing import Pool, Queue
from typing import Any, Dict, List, Optional, Tuple

import yaml
from psutil import cpu_count, virtual_memory

# Configuration
from pype.__config__ import PYPE_GPU, PYPE_MEM, PYPE_NCPU, PYPE_NPU
from pype.misc import bases_format
from pype.utils.compute_bio_api import initialize_api_watcher, stop_api_watchers
from pype.utils.queue_base import BaseQueue
from pype.utils.queue_commands import QueueCommandHandler
from pype.utils.queues import ResourceManager, update_job_status, yaml_dump
from pype.utils.snippets import snippets_modules_list

PYPE_SNIPPETS_MODULES = snippets_modules_list({})


if PYPE_NCPU:
    MAX_CPU = int(PYPE_NCPU)
else:
    MAX_CPU = cpu_count()

if PYPE_MEM:
    MAX_MEM = bases_format(PYPE_MEM, 1024)
else:
    MAX_MEM = virtual_memory()[1]

# GPU/NPU: None means "not tracked" (no limit); set via PYPE_GPU / PYPE_NPU
MAX_GPU = int(PYPE_GPU) if PYPE_GPU else None
MAX_NPU = int(PYPE_NPU) if PYPE_NPU else None


POLL_INTERVAL = 1  # seconds


# ===== Local Resource Manager =====


class LocalResourceManager(ResourceManager):
    """Manage local CPU and memory resources for parallel execution.

    Tracks CPU and memory allocation for tasks running in the local
    multiprocessing pool to ensure resource constraints are respected.
    """

    def __init__(
        self,
        max_cpus: int,
        max_mem: int,
        max_gpus: Optional[int] = None,
        max_npus: Optional[int] = None,
    ):
        """Initialize resource manager.

        Args:
            max_cpus: Maximum CPUs to use
            max_mem: Maximum memory in bytes
            max_gpus: Maximum GPUs to use (None = not tracked)
            max_npus: Maximum NPUs to use (None = not tracked)
        """
        self.max_cpus = max_cpus
        self.max_mem = max_mem
        self.max_gpus = max_gpus
        self.max_npus = max_npus
        self.allocated = {}  # job_id -> (cpus, mem, gpus, npus) mapping

    def can_allocate(self, cpus: int, mem: int, gpus: int = 0, npus: int = 0) -> bool:
        """Check if we have CPU, memory, GPU and NPU available.

        Args:
            cpus: CPUs required for task
            mem: Memory required in bytes
            gpus: GPUs required (0 if none)
            npus: NPUs required (0 if none)

        Returns:
            True if resources are available
        """
        used_cpu = sum(c for c, m, g, n in self.allocated.values())
        used_mem = sum(m for c, m, g, n in self.allocated.values())

        if used_cpu + cpus > self.max_cpus or used_mem + mem > self.max_mem:
            return False
        if self.max_gpus is not None:
            used_gpu = sum(g for c, m, g, n in self.allocated.values())
            if used_gpu + gpus > self.max_gpus:
                return False
        if self.max_npus is not None:
            used_npu = sum(n for c, m, g, n in self.allocated.values())
            if used_npu + npus > self.max_npus:
                return False
        return True

    def allocate(self, task_id: str, cpus: int, mem: int, gpus: int = 0, npus: int = 0) -> None:
        """Track resource allocation for a task.

        Args:
            task_id: Task identifier
            cpus: CPUs to allocate
            mem: Memory to allocate in bytes
            gpus: GPUs to allocate (0 if none)
            npus: NPUs to allocate (0 if none)
        """
        self.allocated[task_id] = (cpus, mem, gpus, npus)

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
            Dict with CPU, memory, GPU and NPU statistics
        """
        used_cpu = sum(c for c, m, g, n in self.allocated.values())
        used_mem = sum(m for c, m, g, n in self.allocated.values())

        stats = {
            "used_cpus": used_cpu,
            "max_cpus": self.max_cpus,
            "pct_cpu": 100.0 * used_cpu / self.max_cpus if self.max_cpus > 0 else 0,
            "used_mem": used_mem,
            "max_mem": self.max_mem,
            "pct_mem": 100.0 * used_mem / self.max_mem if self.max_mem > 0 else 0,
            "running_tasks": len(self.allocated),
        }
        if self.max_gpus is not None:
            used_gpu = sum(g for c, m, g, n in self.allocated.values())
            stats["used_gpus"] = used_gpu
            stats["max_gpus"] = self.max_gpus
            stats["pct_gpu"] = 100.0 * used_gpu / self.max_gpus if self.max_gpus > 0 else 0
        if self.max_npus is not None:
            used_npu = sum(n for c, m, g, n in self.allocated.values())
            stats["used_npus"] = used_npu
            stats["max_npus"] = self.max_npus
            stats["pct_npu"] = 100.0 * used_npu / self.max_npus if self.max_npus > 0 else 0
        return stats


# ===== Parallel Command Handler =====


class ParallelCommandHandler(QueueCommandHandler):
    """Local parallel execution command operations.

    Manages job execution via multiprocessing pool with CPU/memory constraints.
    Jobs are queued locally and executed in separate processes.
    """

    def __init__(
        self,
        max_cpus: int,
        max_mem: int,
        task_queue: Queue,
        log: Any = None,
        resource_manager: Optional[Any] = None,
        runtime_file: Optional[str] = None,
    ):
        """Initialize parallel command handler.

        Args:
            max_cpus: Maximum CPUs for local execution
            max_mem: Maximum memory in bytes for local execution
            task_queue: Multiprocessing Queue for queuing jobs
            log: Optional logger object (PypeLogger)
            resource_manager: Optional LocalResourceManager instance (shared with queue)
            runtime_file: Path to pipeline_runtime.yaml (for reading PIDs during cancel)
        """
        self.max_cpus = max_cpus
        self.max_mem = max_mem
        self.task_queue = task_queue
        self.log = log
        self.runtime_file = runtime_file
        # Use provided resource manager or create a new one
        self.resource_manager = resource_manager or LocalResourceManager(
            max_cpus, max_mem
        )
        self.running_jobs = {}  # job_id -> command mapping

    def submit_job(
        self,
        command: str,
        requirements: Dict[str, Any],
        run_id: Optional[str] = None,
        queue_deps: Optional[list] = None,
    ) -> Optional[str]:
        """Queue a job for local execution.

        Args:
            command: Command to execute
            requirements: Resource requirements (ncpu, mem)
            run_id: Pipeline run ID (used as job identifier for tracking)
            queue_deps: Unused for local execution (no native dependency system)

        Returns:
            Job ID (run_id) for tracking, or None if resources unavailable
        """

        cpus, mem, gpus, npus = self._get_task_requirements(requirements)

        # Check resource availability before submitting
        if not self.resource_manager.can_allocate(cpus, mem, gpus, npus):
            return None  # Defer until resources free up

        self.resource_manager.allocate(run_id, cpus, mem, gpus, npus)

        # Queue the task for execution
        task_data = {"command": command}
        self.task_queue.put((run_id, task_data))

        # Track running job
        self.running_jobs[run_id] = command

        return run_id

    def check_job_status(self, queue_id: str) -> Tuple[str, Optional[str]]:
        """Check local job status.

        For local execution, the worker process updates status directly in YAML.
        Read YAML first to pick up worker-written terminal states before falling
        back to in-memory resource tracking.

        Args:
            queue_id: Job ID (run_id)

        Returns:
            (status, reason) tuple
        """
        # Read YAML directly - worker writes terminal status there.
        # This prevents a race where the monitor overwrites "completed"/"failed"
        # back to "running" because the in-memory resource is still allocated.
        if self.runtime_file:
            try:
                with open(self.runtime_file, "r") as f:
                    runtime_data = yaml.safe_load(f) or {}
                job_data = runtime_data.get(queue_id, {})
                yaml_status = job_data.get("status")
                if yaml_status == "completed":
                    self.running_jobs.pop(queue_id, None)
                    return ("completed", None)
                elif yaml_status == "failed":
                    self.running_jobs.pop(queue_id, None)
                    return ("failed", job_data.get("error_msg", ""))
                elif yaml_status == "cancelled":
                    self.running_jobs.pop(queue_id, None)
                    return ("cancelled", None)
            except Exception:
                pass

        # Fall back to in-memory check
        if queue_id in self.resource_manager.allocated:
            return ("running", None)

        if queue_id in self.running_jobs:
            return ("running", None)

        return ("unknown", None)

    def _cancel_job_impl(self, queue_id: str) -> bool:
        """Cancel a local job by killing its subprocess.

        Reads the PID from the runtime YAML (stored by worker when job started)
        and sends SIGTERM to terminate the process.

        Args:
            queue_id: Job ID (run_id)

        Returns:
            True if successful (or job not found/already finished)
        """
        # Release resource tracking
        if queue_id in self.resource_manager.allocated:
            self.resource_manager.release(queue_id)

        if queue_id in self.running_jobs:
            del self.running_jobs[queue_id]

        # Try to kill the subprocess by PID (stored in runtime YAML by worker)
        if self.runtime_file:
            try:
                with open(self.runtime_file, "r") as f:
                    runtime_data = yaml.safe_load(f) or {}

                job_data = runtime_data.get(queue_id, {})
                pid = job_data.get("pid")

                if pid:
                    try:
                        # First try SIGTERM for graceful shutdown
                        os.kill(pid, signal.SIGTERM)
                        if self.log:
                            self.log.log.info(
                                f"Sent SIGTERM to process {pid} for job {queue_id}"
                            )
                        return True
                    except ProcessLookupError:
                        # Process already exited - that's fine
                        if self.log:
                            self.log.log.debug(
                                f"Process {pid} for job {queue_id} already exited"
                            )
                        return True
                    except PermissionError:
                        if self.log:
                            self.log.log.error(
                                f"Permission denied killing process {pid}"
                            )
                        return False
            except Exception as e:
                if self.log:
                    self.log.log.error(f"Error cancelling job {queue_id}: {e}")
                return False

        return True

    def get_queue_load(self) -> int:
        """Get number of running tasks.

        Returns:
            Count of jobs currently running locally
        """
        return len(self.resource_manager.allocated)

    # ===== Private Helper Methods =====

    def _get_task_requirements(self, requirements: Dict[str, Any]) -> Tuple[int, int, int, int]:
        """Extract CPU, memory, GPU and NPU requirements from task.

        Args:
            requirements: Requirements dict with ncpu, mem, gpu, npu

        Returns:
            Tuple of (cpus, mem_bytes, gpus, npus)
        """
        try:
            cpus = int(requirements.get("ncpu", 1))
        except (ValueError, TypeError):
            cpus = 1

        try:
            mem = bases_format(requirements.get("mem", "1gb"), 1024)
        except (ValueError, TypeError):
            mem = 1024**3  # Default 1GB

        try:
            gpus = int(requirements.get("gpu", 0))
        except (ValueError, TypeError):
            gpus = 0

        try:
            npus = int(requirements.get("npu", 0))
        except (ValueError, TypeError):
            npus = 0

        return cpus, mem, gpus, npus


def _worker_process(queue: Queue, runtime_file: str, log_parent: Any) -> None:
    """Worker process that executes queued tasks.

    Args:
        queue: Multiprocessing queue with tasks
        runtime_file: Path to pipeline_runtime.yaml
        log_parent: Parent logger for status updates
    """
    while True:
        try:
            task_id, task_data = queue.get(True)
        except KeyboardInterrupt:
            log_parent.log.error("KeyboardInterrupt intercepted")
            break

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

                # Store PID in runtime YAML for cancellation support
                update_job_status(runtime_file, task_id, None, pid=proc.pid)

                exit_code = proc.wait()

            # Clear PID and update status based on exit code
            if exit_code == 0:
                update_job_status(runtime_file, task_id, "completed", pid=None)
            elif exit_code == -signal.SIGTERM or exit_code == -signal.SIGKILL:
                # Process was killed by signal - mark as cancelled
                update_job_status(
                    runtime_file,
                    task_id,
                    "cancelled",
                    pid=None,
                    error_msg=f"Killed by signal {-exit_code}",
                )
            else:
                update_job_status(
                    runtime_file,
                    task_id,
                    "failed",
                    pid=None,
                    error_msg=f"Exit code: {exit_code}",
                )
        except Exception as e:
            update_job_status(
                runtime_file, task_id, "failed", pid=None, error_msg=str(e)
            )


class ParallelQueue(BaseQueue):
    """Local execution queue using multiprocessing with handler pattern.

    Minimal implementation:
    - Handler manages job submission to multiprocessing pool
    - BaseQueue handles all orchestration (submission loop, monitoring, blocking detection)
    - Only override queue-specific init/cleanup
    """

    def __init__(self, log: Any):
        """Initialize parallel queue with handler.

        Args:
            log: Logger object (PypeLogger)
        """
        root_dir = os.path.dirname(log.__path__)
        runtime_file = os.path.join(root_dir, "pipeline_runtime.yaml")

        # Create shared resource manager (used by both handler and queue for tracking)
        self.resource_manager = LocalResourceManager(MAX_CPU, MAX_MEM, MAX_GPU, MAX_NPU)

        # Create handler with shared resource manager and logger
        self.task_queue = Queue()
        handler = ParallelCommandHandler(
            MAX_CPU,
            MAX_MEM,
            self.task_queue,
            log=log,
            resource_manager=self.resource_manager,
            runtime_file=runtime_file,
        )

        # Initialize multiprocessing pool (will execute _worker_process)
        self.pool = Pool(MAX_CPU, _worker_process, (self.task_queue, runtime_file, log))

        # Track run_ids for which cascade cancel has already been triggered
        self._cascade_processed = set()

        # API watcher instances (initialized in _initialize_queue)
        self.api_client = None
        self.progress_watcher = None
        self.command_watcher = None

        # Pass handler to BaseQueue - it will use default implementations
        super().__init__(
            log, runtime_file, handler=handler, poll_interval=POLL_INTERVAL
        )

    def _initialize_queue(self) -> None:
        """Initialize queue-specific resources and store config for resume."""
        # Log resource limits
        max_mem_gb = MAX_MEM / (1024**3)
        self.log.log.info(f"Max CPUs: {MAX_CPU}")
        self.log.log.info(f"Max Memory: {max_mem_gb:.2f} GB ({MAX_MEM} bytes)")
        if MAX_GPU is not None:
            self.log.log.info(f"Max GPUs: {MAX_GPU}")
        if MAX_NPU is not None:
            self.log.log.info(f"Max NPUs: {MAX_NPU}")

        # Store parallel execution configuration in metadata for resume pattern
        try:
            with open(self.runtime_file, "r") as f:
                runtime_data = yaml.safe_load(f) or {}

            if "__pipeline_metadata__" in runtime_data:
                # Store queue configuration so resume uses same settings
                runtime_data["__pipeline_metadata__"]["queue_config"] = {
                    "max_cpu": MAX_CPU,
                    "max_mem": MAX_MEM,
                    "max_gpu": MAX_GPU,
                    "max_npu": MAX_NPU,
                }

                with open(self.runtime_file, "w") as f:
                    yaml.dump(
                        runtime_data, f, default_flow_style=False, sort_keys=False
                    )

                self.log.log.debug(
                    "Stored parallel configuration in metadata for resume"
                )
        except Exception as e:
            self.log.log.debug(f"Could not store queue config in metadata: {e}")

        # Initialize API watchers for compute.bio monitoring (optional)
        # Check for existing run_id and worker_id from previous execution (for resume)
        existing_run_id = None
        existing_worker_id = None
        try:
            with open(self.runtime_file, "r") as f:
                runtime_data = yaml.safe_load(f) or {}
                metadata = runtime_data.get("__pipeline_metadata__", {})
                existing_run_id = metadata.get("run_id")
                existing_worker_id = metadata.get("worker_id")
                if existing_run_id:
                    self.log.log.info(
                        f"Found existing run_id in metadata: {existing_run_id}"
                    )
                if existing_worker_id:
                    self.log.log.info(
                        f"Found existing worker_id in metadata: {existing_worker_id}"
                    )
        except Exception as e:
            self.log.log.debug(f"Could not read existing run_id/worker_id: {e}")

        # Initialize API watchers
        (
            self.api_client,
            self.progress_watcher,
            self.command_watcher,
            api_success,
        ) = initialize_api_watcher(
            self.runtime_file,
            self.log,
            existing_run_id=existing_run_id,
            existing_worker_id=existing_worker_id,
            queue_handler=self.handler,
        )

        if api_success:
            self.log.log.info("API watchers initialized and running")

            # Save run_id, run_hash, and worker_id to metadata if this is a new registration
            if (
                self.api_client
                and self.api_client.pipeline_id
                and existing_run_id is None
            ):
                try:
                    # Update runtime YAML directly with run_id, run_hash, and worker_id
                    with open(self.runtime_file, "r") as f:
                        runtime_data = yaml.safe_load(f) or {}

                    if "__pipeline_metadata__" in runtime_data:
                        runtime_data["__pipeline_metadata__"]["run_id"] = (
                            self.api_client.pipeline_id
                        )
                        runtime_data["__pipeline_metadata__"]["run_hash"] = (
                            self.api_client.pipeline_hash
                        )
                        runtime_data["__pipeline_metadata__"]["worker_id"] = (
                            self.api_client.worker_id
                        )

                        with open(self.runtime_file, "w") as f:
                            yaml.dump(
                                runtime_data,
                                f,
                                default_flow_style=False,
                                sort_keys=False,
                            )

                        self.log.log.info(
                            f"Saved run_id {self.api_client.pipeline_id} and worker_id {self.api_client.worker_id} to metadata"
                        )
                    else:
                        self.log.log.warning(
                            "No __pipeline_metadata__ section found in runtime YAML"
                        )
                except Exception as e:
                    self.log.log.warning(
                        f"Failed to save run_id/worker_id to metadata: {e}"
                    )
        else:
            self.log.log.info("API integration not configured or failed to initialize")

    def _cleanup_queue(self) -> None:
        """Close multiprocessing pool and stop API watchers."""
        # Send final progress update before stopping watchers
        if self.api_client:
            try:
                self.log.log.info("Sending final progress update...")
                self.api_client.send_progress(self.runtime_file)
                self.log.log.info("Final progress update sent")
            except Exception as e:
                self.log.log.error(f"Failed to send final progress update: {e}")

        # Stop API watchers before pool cleanup
        if self.progress_watcher or self.command_watcher:
            stop_api_watchers(self.progress_watcher, self.command_watcher, self.log)

        # Terminate pool and wait for worker processes to exit
        if self.pool:
            self.pool.terminate()
            self.pool.join()
            self.pool = None

    def _get_resource_manager(self):
        """Return the LocalResourceManager for progress tracking.

        BaseQueue uses this to display CPU and memory usage in progress output.
        """
        return self.resource_manager

    def _monitor_job_completion(self) -> None:
        """Monitor job completion by reading worker-written status.

        Unlike SLURM (where the main loop is the sole status writer), parallel
        workers write all status transitions directly to YAML. Calling
        super()._monitor_job_completion() would re-write "running" on top of a
        worker-written "completed", causing a race condition.

        Instead: read scheduler.runtime (already loaded this iteration), react
        to terminal states, and never write status ourselves.
        """
        for run_id, job_data in self.scheduler.runtime.items():
            if run_id.startswith("__"):
                continue

            status = job_data.get("status")
            if status in ("completed", "failed", "cancelled"):
                if run_id in self.resource_manager.allocated:
                    self.resource_manager.release(run_id)
                self.handler.running_jobs.pop(run_id, None)

            if status == "failed" and run_id not in self._cascade_processed:
                self._cascade_processed.add(run_id)
                self._cascade_cancel_on_failure(run_id)

    def _get_ready_jobs_queue_specific(self) -> List[Tuple[str, Dict[str, Any]]]:
        """Get jobs ready for local parallel execution.

        For local execution: Must wait for all dependencies to COMPLETE.
        Unlike SLURM, we cannot submit jobs with pending dependencies.

        Returns:
            List of (run_id, job_data) tuples ready to submit
        """
        return self.scheduler.get_ready_jobs()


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
        batch_id: Optional batch identifier

    Returns:
        Job run_id
    """
    run_id = yaml_dump(
        command,
        snippet_name,
        requirements,
        dependencies,
        log,
        profile,
        batch_id,
        PYPE_SNIPPETS_MODULES,
    )
    return run_id


def get_handler(
    runtime_data: Optional[Dict[str, Any]] = None,
    runtime_file: Optional[str] = None,
) -> ParallelCommandHandler:
    """Get a handler for queue operations (job cancellation, status checking, etc.).

    Used by resume and monitoring code to interact with the queue system.

    Args:
        runtime_data: Optional pipeline runtime data dict (from resume/metadata).
                     If provided, uses configuration from pipeline metadata.
                     If None, uses current system configuration.
        runtime_file: Optional path to pipeline_runtime.yaml (needed for cancel
                     operations to read PIDs).

    Returns:
        ParallelCommandHandler instance configured with system resources
    """
    # If runtime data provided, extract config from metadata
    if runtime_data:
        metadata = runtime_data.get("__pipeline_metadata__", {})
        config = metadata.get("queue_config", {})
        max_cpu = config.get("max_cpu", MAX_CPU)
        max_mem = config.get("max_mem", MAX_MEM)
        max_gpu = config.get("max_gpu", MAX_GPU)
        max_npu = config.get("max_npu", MAX_NPU)
    else:
        max_cpu = MAX_CPU
        max_mem = MAX_MEM
        max_gpu = MAX_GPU
        max_npu = MAX_NPU

    task_queue = Queue()
    resource_manager = LocalResourceManager(max_cpu, max_mem, max_gpu, max_npu)
    return ParallelCommandHandler(
        max_cpu, max_mem, task_queue, log=None,
        resource_manager=resource_manager, runtime_file=runtime_file
    )


def post_run(log: Any) -> None:
    """Execute all queued jobs with resource management.

    Args:
        log: Logger object
    """
    log.add_log("parallel_run")
    queuelog = log.programs_logs["parallel_run"]

    queuelog.log.info("=" * 80)
    queuelog.log.info("Parallel Queue Execution")
    queuelog.log.info("=" * 80)

    queue = ParallelQueue(queuelog)
    queue.post_run()
