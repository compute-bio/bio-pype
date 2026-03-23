"""Simplified SLURM queue using handler-based architecture.

This is the minimal implementation showing how to use QueueCommandHandler.
All SLURM-specific logic and the SlurmCommandHandler are self-contained in this module.
All orchestration logic is in BaseQueue.
"""

import os
import shlex
import subprocess
from typing import Any, Dict, List, Optional, Tuple

import yaml

from pype.utils.compute_bio_api import initialize_api_watcher, stop_api_watchers
from pype.utils.queue_base import BaseQueue
from pype.utils.queue_commands import QueueCommandHandler
from pype.utils.queues import (
    JobStatus,
    ResourceManager,
    update_job_status,
    yaml_dump,
)
from pype.utils.snippets import snippets_modules_list

PYPE_SNIPPETS_MODULES = snippets_modules_list({})

from pype.__config__ import (
    PYPE_MAX_JOBS_IN_QUEUE,
    PYPE_QUEUE_PARTITIONS_CONFIG,
    PYPE_QUEUE_POLL_INTERVAL,
)
from pype.utils.resource_matcher import (
    PartitionConfig,
    ResourceMatcher,
)

# Configuration
MAX_JOBS_IN_QUEUE: int = (
    PYPE_MAX_JOBS_IN_QUEUE if PYPE_MAX_JOBS_IN_QUEUE is not None else 100
)
POLL_INTERVAL: int = (
    PYPE_QUEUE_POLL_INTERVAL if PYPE_QUEUE_POLL_INTERVAL is not None else 10
)

# Get SLURM-specific settings
USER = os.environ.get("USER", "unknown")
PYPE_SLURM_ACCOUNT = os.environ.get("PYPE_SLURM_ACCOUNT")
PYPE_SLURM_PARTITION = os.environ.get("PYPE_SLURM_PARTITION")

# Lazily initialized to avoid triggering partition config loading on import
_RESOURCE_MATCHER = None


def _get_resource_matcher() -> ResourceMatcher:
    global _RESOURCE_MATCHER
    if _RESOURCE_MATCHER is None:
        config = PartitionConfig.from_file(PYPE_QUEUE_PARTITIONS_CONFIG)
        _RESOURCE_MATCHER = ResourceMatcher(
            config, default_partition=PYPE_SLURM_PARTITION
        )
    return _RESOURCE_MATCHER


class SlurmQuotaManager(ResourceManager):
    """Manage SLURM job queue with quota limits.

    Monitors job count in squeue and enforces a maximum number of
    concurrent jobs in the SLURM queue for quota-based throttling.
    """

    def __init__(self, max_jobs: int, username: str):
        """Initialize SLURM quota manager.

        Args:
            max_jobs: Maximum concurrent jobs allowed in queue
            username: User to monitor (for squeue queries)
        """
        self.max_jobs = max_jobs
        self.username = username
        self.submitted_jobs = {}  # run_id -> slurm_job_id mapping

    def get_current_queue_count(self) -> int:
        """Query squeue for current job count.

        Returns:
            Number of jobs currently in SLURM queue for this user
            Returns max_jobs if query fails (fail-safe for quota)
        """
        try:
            result = subprocess.run(
                ["squeue", "-u", self.username, "--noheader"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            # Count non-empty lines (one per job)
            count = len([line for line in result.stdout.split("\n") if line.strip()])
            return count
        except (subprocess.TimeoutExpired, FileNotFoundError):
            # If squeue fails, assume we're at quota to be safe
            return self.max_jobs

    def can_allocate(self, job_count: int = 1) -> bool:
        """Check if we can submit more jobs.

        Args:
            job_count: Number of jobs we want to submit

        Returns:
            True if we have available slots in queue
        """
        current = self.get_current_queue_count()
        available_slots = self.max_jobs - current
        return available_slots >= job_count

    def allocate(self, run_id: str, slurm_job_id: str) -> None:
        """Record a submitted job for quota tracking.

        Args:
            run_id: Pipeline job ID
            slurm_job_id: SLURM job ID returned by sbatch
        """
        self.submitted_jobs[run_id] = slurm_job_id

    def release(self, run_id: str) -> None:
        """Free a job from quota tracking (when it completes).

        Args:
            run_id: Pipeline job ID
        """
        if run_id in self.submitted_jobs:
            del self.submitted_jobs[run_id]

    def get_stats(self) -> Dict[str, Any]:
        """Get current queue statistics.

        Returns:
            Dict with queue load information
        """
        current = self.get_current_queue_count()
        return {
            "current_jobs": current,
            "max_jobs": self.max_jobs,
            "available_slots": self.max_jobs - current,
            "pct_full": 100.0 * current / self.max_jobs if self.max_jobs > 0 else 0,
        }


class SlurmCommandHandler(QueueCommandHandler):
    """SLURM-specific command operations.

    Implements all queue-specific operations for SLURM:
    - sbatch for job submission
    - squeue/sacct for job status
    - scancel for job cancellation
    - sjeff for resource analysis
    """

    def __init__(
        self,
        username: str,
        account: Optional[str] = None,
        partition: Optional[str] = None,
        max_jobs: int = 100,
    ):
        """Initialize SLURM handler.

        Args:
            username: User running jobs (for squeue queries)
            account: SLURM account to charge (optional)
            partition: SLURM partition to submit to (optional)
            max_jobs: Maximum concurrent jobs in queue (for quotas)
        """
        self.username = username
        self.account = account
        self.partition = partition
        self.quota_mgr = SlurmQuotaManager(max_jobs, username)

    def submit_job(
        self,
        command: str,
        requirements: Dict[str, Any],
        run_id: Optional[str] = None,
        queue_deps: Optional[List[str]] = None,
    ) -> Optional[str]:
        """Submit a job to SLURM via sbatch.

        Args:
            command: Full command to execute
            requirements: Resource requirements (ncpu, mem, time, etc.)
            run_id: Pipeline run ID (unused by SLURM, tracked externally)
            queue_deps: Optional list of SLURM job IDs to depend on

        Returns:
            SLURM job ID (e.g., "12345") or None if failed
        """
        # Build sbatch command with dependencies
        sbatch_cmd = self._build_sbatch_command(command, requirements, queue_deps)
        ### TODO debug job cmd here
        print(sbatch_cmd)
        # Submit to SLURM
        slurm_job_id = self._submit_to_slurm(sbatch_cmd)
        return slurm_job_id

    def check_job_status(self, queue_id: str) -> Tuple[str, Optional[str]]:
        """Check SLURM job status.

        Args:
            queue_id: SLURM job ID

        Returns:
            (status, reason) tuple
        """
        return self._check_job_completion(queue_id)

    def _cancel_job_impl(self, queue_id: str) -> bool:
        """Cancel a job via scancel.

        Args:
            queue_id: SLURM job ID

        Returns:
            True if cancellation successful
        """
        try:
            result = subprocess.run(
                ["scancel", queue_id],
                capture_output=True,
                timeout=5,
            )
            return result.returncode == 0
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return False

    def cancel_jobs(self, queue_ids: List[str]) -> bool:
        """Cancel multiple jobs with single scancel command.

        Args:
            queue_ids: List of SLURM job IDs

        Returns:
            True if all cancellations successful
        """
        if not queue_ids:
            return True

        try:
            result = subprocess.run(
                ["scancel"] + queue_ids,
                capture_output=True,
                timeout=5,
            )
            return result.returncode == 0
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return False

    def get_queue_load(self) -> int:
        """Get number of jobs currently in queue.

        Returns:
            Count of jobs for this user
        """
        return self.quota_mgr.get_current_queue_count()

    # ===== Private Helper Methods =====

    def _build_sbatch_command(
        self,
        command: str,
        requirements: Dict[str, Any],
        queue_deps: Optional[List[str]] = None,
    ) -> List[str]:
        """Build sbatch command with all required parameters.

        Args:
            command: Command to execute
            requirements: Resource requirements
            queue_deps: Optional list of SLURM job IDs to depend on

        Returns:
            List of command arguments for sbatch
        """
        # SELECT PARTITION DYNAMICALLY AND ADJUST REQUIREMENTS
        # Uses the optimized ResourceMatcher with pre-parsed partition limits
        resource_matcher = _get_resource_matcher()
        selected_partition, adjusted_requirements = resource_matcher.select_partition(
            requirements
        )

        # Final validation: ensure requirements don't exceed partition limits
        # Safety net for edge cases where select_partition might have missed something
        if selected_partition:
            adjusted_requirements = resource_matcher.validate_for_partition(
                selected_partition, adjusted_requirements
            )

        # Guard: fail fast if GPU job is routed to a non-GPU partition
        gpu_requested = int(adjusted_requirements.get("gpu", 0))
        if gpu_requested > 0 and selected_partition:
            partition_limits = resource_matcher.config.get(selected_partition)
            if partition_limits and partition_limits.max_gpus == 0:
                raise RuntimeError(
                    f"GPU job requires {gpu_requested} GPU(s) but selected partition "
                    f"'{selected_partition}' has no GPUs (max_gpus=0). "
                    f"Ensure PYPE_QUEUE_PARTITIONS_CONFIG is set and includes a GPU partition, "
                    f"or set PYPE_SLURM_PARTITION to a GPU-capable partition."
                )

        sbatch_args = ["sbatch"]

        # Job name (use first 50 chars of command)
        job_name = adjusted_requirements.get("name", "job")[:50]
        sbatch_args.extend(["--job-name", job_name])

        # Resource requirements (use adjusted values)
        if "ncpu" in adjusted_requirements:
            sbatch_args.extend(["--cpus-per-task", str(adjusted_requirements["ncpu"])])

        if "mem" in adjusted_requirements:
            mem_str = str(adjusted_requirements["mem"])
            # Convert if needed (already in SLURM format expected)
            sbatch_args.extend(["--mem", mem_str])

        if "time" in adjusted_requirements:
            time_str = self._format_time(adjusted_requirements["time"])
            sbatch_args.extend(["--time", time_str])

        # GPU support
        if "gpu" in adjusted_requirements and adjusted_requirements["gpu"] > 0:
            sbatch_args.extend([f"--gres=gpu:{adjusted_requirements['gpu']}"])

        # Dependencies (SLURM native --dependency=afterok:jobid1,jobid2)
        if queue_deps:
            depend_str = "afterok:" + ",".join(queue_deps)
            sbatch_args.extend(["--dependency", depend_str])

        # Optional SLURM parameters
        if self.account:
            sbatch_args.extend(["--account", self.account])

        # Disable automatic requeue on job failure (let pipeline handle retries)
        sbatch_args.append("--no-requeue")

        # USE SELECTED PARTITION (dynamically chosen based on requirements, or from env)
        if selected_partition:
            sbatch_args.extend(["--partition", selected_partition])

        # Extract log directory from command (if present) for stdout/stderr redirection
        # Command format: "... --log <log_dir> ..."
        try:
            command_parts = shlex.split(command)
            if "--log" in command_parts:
                log_index = command_parts.index("--log")
                if log_index + 1 < len(command_parts):
                    log_dir = command_parts[log_index + 1]
                    # Use SLURM's output/error redirection
                    sbatch_args.extend(["--output", f"{log_dir}/stdout"])
                    sbatch_args.extend(["--error", f"{log_dir}/stderr"])
        except (ValueError, IndexError):
            # No --log flag or couldn't parse, continue without redirection
            pass

        # Add command with --wrap
        sbatch_args.extend(["--wrap", command])

        return sbatch_args

    def _submit_to_slurm(self, sbatch_cmd: List[str]) -> Optional[str]:
        """Submit sbatch command and parse job ID.

        Args:
            sbatch_cmd: sbatch command arguments

        Returns:
            SLURM job ID or None if submission failed
        """
        try:
            result = subprocess.run(
                sbatch_cmd,
                capture_output=True,
                text=True,
                timeout=10,
            )

            if result.returncode != 0:
                # sbatch failed
                return None

            # Parse job ID from output (format: "Submitted batch job 12345")
            output = result.stdout.strip()
            if "Submitted batch job" in output:
                parts = output.split()
                if len(parts) >= 4:
                    return parts[3]

            return None

        except (subprocess.TimeoutExpired, FileNotFoundError):
            return None

    def _check_job_completion(self, slurm_job_id: str) -> Tuple[str, Optional[str]]:
        """Check SLURM job status using squeue (active) or sacct (completed).

        Strategy:
        1. Check squeue for pending/running jobs (shows reason if pending)
        2. If not in squeue, check sacct for completed/failed jobs

        Args:
            slurm_job_id: SLURM job ID

        Returns:
            Tuple of (status, reason)
        """
        try:
            # First try squeue - better for active jobs
            result = subprocess.run(
                ["squeue", "--job", slurm_job_id, "--noheader", "--format=%T %r"],
                capture_output=True,
                text=True,
                timeout=5,
            )

            if result.returncode == 0 and result.stdout.strip():
                parts = result.stdout.strip().split(maxsplit=1)
                if len(parts) >= 1:
                    state = parts[0].strip().upper()
                    reason = parts[1].strip() if len(parts) > 1 else None

                    # Map SLURM states to our states
                    if state in ("RUNNING", "R"):
                        return ("running", reason)
                    elif state in ("PENDING", "PD"):
                        return ("pending", reason)
                    elif state in ("COMPLETING", "CG"):
                        return ("running", "Completing")
                    elif state in ("SUSPENDED", "S"):
                        return ("running", "Suspended")
                    else:
                        return ("running", reason)

            # Not in squeue - check sacct for completed/failed jobs
            result = subprocess.run(
                [
                    "sacct",
                    "-j",
                    slurm_job_id,
                    "--format=State,ExitCode",
                    "--noheader",
                    "--parsable",
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )

            if result.returncode != 0:
                return ("unknown", None)

            # Get the first main job line (skip subordinate tasks with + suffix)
            for line in result.stdout.strip().split("\n"):
                line = line.strip()
                if not line or line.startswith("-"):
                    continue

                parts = line.split("|") if "|" in line else line.split()
                if len(parts) >= 1:
                    state_raw = parts[0].lower()
                    # Remove the + suffix (indicates subordinate tasks)
                    state = state_raw.rstrip("+")
                    exit_code = parts[1] if len(parts) > 1 else "0:0"

                    # Check for explicit failure states
                    if any(
                        x in state
                        for x in ["failed", "timeout", "node_fail", "out_of_memory"]
                    ):
                        return ("failed", state)

                    # Check for cancelled state
                    if "cancelled" in state:
                        return ("cancelled", None)

                    # For COMPLETED state, check exit code
                    if "completed" in state:
                        try:
                            main_exit_code = int(exit_code.split(":")[0])
                            if main_exit_code != 0:
                                return ("failed", f"Exit code: {main_exit_code}")
                            else:
                                return ("completed", None)
                        except (ValueError, IndexError):
                            return ("completed", None)

                    elif "running" in state:
                        return ("running", None)

            return ("unknown", None)

        except (subprocess.TimeoutExpired, FileNotFoundError):
            return ("unknown", None)

    def _format_time(self, time_str: str) -> str:
        """Convert time format to SLURM format (DD-HH:MM:SS).

        Args:
            time_str: Time string (e.g., "5:00:00:00", "HH:MM:SS", or minutes)

        Returns:
            SLURM format time string (DD-HH:MM:SS or HH:MM:SS)
        """
        if not time_str:
            return "00:60:00"  # Default 30 minutes

        # Handle 4-colon format (D:HH:MM:SS) by converting to SLURM format (D-HH:MM:SS)
        time_list = time_str.strip().split(":")
        if len(time_list) == 4:
            # Convert D:HH:MM:SS to D-HH:MM:SS
            slurm_time = f"{time_list[0]}-{time_list[1]}:{time_list[2]}:{time_list[3]}"
            return slurm_time

        # For other formats, return as-is (HH:MM:SS, MM, etc.)
        return time_str


class SlurmQueue(BaseQueue):
    """SLURM queue with quota management using handler pattern.

    Minimal implementation:
    - Handler manages SLURM operations (sbatch, squeue, sacct, scancel, sjeff)
    - BaseQueue handles all orchestration (submission loop, monitoring, blocking detection)
    - Only override queue-specific init/cleanup and ready job detection
    """

    def __init__(self, log: Any):
        """Initialize SLURM queue with handler.

        Args:
            log: Logger object
        """
        root_dir = os.path.dirname(log.__path__)
        runtime_file = os.path.join(root_dir, "pipeline_runtime.yaml")

        # Get SLURM-specific settings
        username = USER
        account = PYPE_SLURM_ACCOUNT
        partition = PYPE_SLURM_PARTITION

        # Create handler with SLURM configuration
        handler = SlurmCommandHandler(
            username=username,
            account=account,
            partition=partition,
            max_jobs=MAX_JOBS_IN_QUEUE,
        )

        # API watcher instances (initialized in _initialize_queue)
        self.api_client = None
        self.progress_watcher = None
        self.command_watcher = None

        # Pass handler to BaseQueue
        super().__init__(
            log, runtime_file, handler=handler, poll_interval=POLL_INTERVAL
        )

    def _initialize_queue(self) -> None:
        """Initialize queue-specific resources and API watchers."""
        # Log SLURM configuration
        self.log.log.info(f"Max jobs in queue: {MAX_JOBS_IN_QUEUE}")
        username = USER
        account = PYPE_SLURM_ACCOUNT
        partition = PYPE_SLURM_PARTITION

        self.log.log.info(f"SLURM User: {username}")
        self.log.log.info(f"SLURM Account: {account}")
        self.log.log.info(f"SLURM Partition: {partition}")

        # Store SLURM configuration in metadata for resume pattern
        try:
            with open(self.runtime_file, "r") as f:
                runtime_data = yaml.safe_load(f) or {}

            if "__pipeline_metadata__" in runtime_data:
                # Store queue configuration so resume uses same settings
                runtime_data["__pipeline_metadata__"]["queue_config"] = {
                    "username": username,
                    "account": account,
                    "partition": partition,
                    "max_jobs": MAX_JOBS_IN_QUEUE,
                }

                with open(self.runtime_file, "w") as f:
                    yaml.dump(
                        runtime_data, f, default_flow_style=False, sort_keys=False
                    )

                self.log.log.debug("Stored SLURM configuration in metadata for resume")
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
                except Exception as e:
                    self.log.log.warning(
                        f"Failed to save run_id/worker_id to metadata: {e}"
                    )
        else:
            self.log.log.info("API integration not configured or failed to initialize")

    def _cleanup_queue(self) -> None:
        """Stop API watchers and cleanup."""
        # Send final progress update before stopping watchers
        if self.api_client:
            try:
                self.log.log.info("Sending final progress update...")
                self.api_client.send_progress(self.runtime_file)
                self.log.log.info("Final progress update sent")
            except Exception as e:
                self.log.log.error(f"Failed to send final progress update: {e}")

        # Stop API watchers
        if self.progress_watcher or self.command_watcher:
            try:
                stop_api_watchers(self.progress_watcher, self.command_watcher, self.log)
            except Exception as e:
                self.log.log.warning(f"Error stopping API watchers: {e}")

    def _monitor_job_completion(self) -> None:
        """Monitor submitted jobs for completion and release quota when done.

        Extends BaseQueue's implementation to also release quota from the
        quota manager when jobs complete or fail.
        """
        # Call parent implementation to update job status
        # (resource_consumption.json is read automatically by update_job_status)
        super()._monitor_job_completion()

        # Release quota for all completed/failed/cancelled jobs
        for run_id, job_data in self.scheduler.runtime.items():
            if run_id.startswith("__"):
                continue

            status = job_data.get("status")
            if status in ("completed", "failed", "cancelled"):
                if run_id in self.handler.quota_mgr.submitted_jobs:
                    self.handler.quota_mgr.release(run_id)

    def _submit_job(self, run_id: str, job_data: Dict[str, Any]) -> Optional[str]:
        """Submit a SLURM job with dependency handling.

        Overrides BaseQueue._submit_job to handle SLURM dependencies.
        Converts pipeline dependency IDs to SLURM job IDs and builds
        --dependency=afterok flags for the sbatch command.

        Args:
            run_id: Pipeline job ID
            job_data: Job configuration dict (includes dependencies, queue_id mappings)

        Returns:
            SLURM job ID or None if submission failed
        """
        command = job_data.get("command")
        requirements = dict(
            job_data.get("requirements", {})
        )  # Make copy to avoid modifying original
        dependencies = job_data.get("dependencies", [])

        # Ensure requirements has a meaningful job name
        if "name" not in requirements:
            requirements["name"] = job_data.get("name", run_id)

        # Convert pipeline dependency IDs to SLURM job IDs
        queue_deps = []
        for dep_id in dependencies:
            dep_status = self.scheduler.runtime.get(dep_id, {}).get("status", "pending")
            if dep_status == "completed":
                # Job completed, no dependency flag needed
                continue
            elif dep_status in ("submitted", "running"):
                # Job submitted/running, add as dependency
                dep_queue_id = self.scheduler.runtime.get(dep_id, {}).get("queue_id")
                if dep_queue_id:
                    queue_deps.append(dep_queue_id)

        # Submit via handler with SLURM dependencies
        return self.handler.submit_job(command, requirements, queue_deps=queue_deps)

    def _get_ready_jobs_queue_specific(self) -> List[Tuple[str, Dict[str, Any]]]:
        """Get jobs ready for SLURM submission.

        SLURM-specific: Can submit jobs with unmet dependencies
        using native --dependency flags. A job is ready if all its
        dependencies are either submitted, completed, or running.

        Returns:
            List of (run_id, job_data) tuples ready to submit
        """
        pending_jobs = self.scheduler.get_pending_jobs()
        ready_jobs = []

        for run_id, job_data in pending_jobs:
            dependencies = job_data.get("dependencies", [])
            all_deps_ready = True

            for dep_id in dependencies:
                if dep_id not in self.scheduler.runtime:
                    # Dependency not found - can't submit
                    all_deps_ready = False
                    break

                dep_status = self.scheduler.runtime[dep_id].get("status", "pending")
                # For SLURM, dependencies are ready when submitted, running, or completed
                if dep_status not in ("submitted", "completed", "running"):
                    all_deps_ready = False
                    break

            if all_deps_ready:
                ready_jobs.append((run_id, job_data))

        return ready_jobs

    def _get_resource_manager(self):
        """Return the SlurmQuotaManager for progress tracking.

        BaseQueue uses this to display queue quota stats in progress output.
        Shows current job count and available slots in the progress display.
        """
        return self.handler.quota_mgr

    def _submit_ready_jobs(self) -> None:
        """Submit ready jobs respecting SLURM quota limits.

        Overrides BaseQueue._submit_ready_jobs to add quota checking.
        Jobs are submitted in batches as quota becomes available,
        respecting the MAX_JOBS_IN_QUEUE limit.
        """
        ready_jobs = self._get_ready_jobs_queue_specific()

        submitted_count = 0
        for run_id, job_data in ready_jobs:
            # Check if we still have quota available
            if not self.handler.quota_mgr.can_allocate(1):
                quota_stats = self.handler.quota_mgr.get_stats()
                self.log.log.debug(
                    f"Quota full ({quota_stats['current_jobs']} "
                    f"/ {quota_stats['max_jobs']}), "
                    f"stopping job submission. Will retry next iteration."
                )
                break

            # Submit the job
            queue_id = self._submit_job(run_id, job_data)
            if queue_id:
                # Record submission in metadata
                self.handler.quota_mgr.allocate(run_id, queue_id)
                update_job_status(
                    self.runtime_file,
                    run_id,
                    JobStatus.SUBMITTED.value,
                    queue_id=queue_id,
                )
                submitted_count += 1

        if submitted_count > 0:
            self.log.log.info(f"Submitted {submitted_count} job(s) to SLURM")


def submit(
    command: str,
    snippet_name: str,
    requirements: Dict[str, Any],
    dependencies: list,
    log: Any,
    profile: str,
    batch_id: Optional[str] = None,
) -> str:
    """Submit a job to SLURM.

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


def get_handler(runtime_data: Optional[Dict[str, Any]] = None) -> SlurmCommandHandler:
    """Get a handler for queue operations (job cancellation, status checking, etc.).

    When resuming a pipeline, uses SLURM configuration from the original pipeline's
    metadata stored in __pipeline_metadata__.queue_config. This ensures resumed jobs
    use the same SLURM settings (account, partition, etc.) as the original submission.

    Args:
        runtime_data: Optional pipeline runtime data dict (from resume/metadata).
                     If provided, uses SLURM configuration from pipeline metadata.
                     If None, uses current environment variables.

    Returns:
        SlurmCommandHandler instance configured with SLURM settings
    """
    # If runtime data provided, extract config from metadata (for resume)
    if runtime_data:
        metadata = runtime_data.get("__pipeline_metadata__", {})
        config = metadata.get("queue_config", {})
        username = config.get("username", USER)
        account = config.get("account", PYPE_SLURM_ACCOUNT)
        partition = config.get("partition", PYPE_SLURM_PARTITION)
        max_jobs = config.get("max_jobs", MAX_JOBS_IN_QUEUE)
    else:
        # Normal execution - use current environment
        username = USER
        account = PYPE_SLURM_ACCOUNT
        partition = PYPE_SLURM_PARTITION
        max_jobs = MAX_JOBS_IN_QUEUE

    return SlurmCommandHandler(
        username=username,
        account=account,
        partition=partition,
        max_jobs=max_jobs,
    )


def post_run(log: Any) -> None:
    """Submit jobs to SLURM respecting queue quotas.

    Args:
        log: Logger object
    """
    log.add_log("slurm_submission")
    queuelog = log.programs_logs["slurm_submission"]

    queuelog.log.info("=" * 80)
    queuelog.log.info("SLURM Queue with Quota Management")
    queuelog.log.info("=" * 80)

    queue = SlurmQueue(queuelog)
    queue.post_run()
