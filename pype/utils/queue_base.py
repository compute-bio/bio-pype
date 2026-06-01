"""Abstract base class for queue implementations using template method pattern.

This module provides a reusable framework for implementing queue systems
(local multiprocessing, SLURM, PBS, etc.) by defining:

1. Template method: post_run() - orchestrates the entire execution loop
2. Abstract methods: Implementation-specific operations (submission, monitoring)
3. Concrete helpers: Shared functionality (blocking detection, graceful shutdown)

To implement a new queue type, subclass BaseQueue and implement:
- _initialize_queue(): Start queue-specific services
- _cleanup_queue(): Stop queue-specific services
- _get_ready_jobs_queue_specific(): Find jobs ready to submit (queue-specific logic)
- _submit_job(): Submit a single job to the queue system
- _check_job_status(): Check if job completed or failed
"""

import os
import sys
import time
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import yaml

from pype.utils.compute_bio_api import initialize_api_watcher, stop_api_watchers
from pype.utils.logs import PipelineLogDir, QueueLogDir
from pype.utils.progress import ProgressDisplay
from pype.utils.queues import (
    ResourceManager,
    cascade_cancel_dependents,
    check_for_blocked_jobs,
    handle_graceful_shutdown,
    show_final_summary,
)
from pype.utils.runtime import JobStatus, Runtime, read_json_from_log_subdirs
from pype.utils.scheduler import Scheduler


class NoOpResourceManager(ResourceManager):
    """ResourceManager that applies no constraints (used when quota tracking is not needed)."""

    def can_allocate(self, *args, **kwargs) -> bool:
        return True

    def allocate(self, *args, **kwargs) -> None:
        pass

    def release(self, *args, **kwargs) -> None:
        pass

    def get_stats(self) -> Dict[str, Any]:
        return {}


def samples_to_point(samples: List[Dict[str, Any]], t: Any = None) -> Dict[str, Any]:
    """Average a list of raw resource samples into one compact timeline point.

    Used both by the live coordinator (one point per poll interval) and by
    resume --sync (one point per resampled time bucket). Keeping the logic
    here ensures both paths produce identical point formats.

    Args:
        samples: List of resource sample dicts from resource_samples.json.
        t: Timestamp for the point. Defaults to current time ISO string.
    """
    cpu = [s.get("cpu_percent", 0) for s in samples]
    mem = [s.get("memory_rss_mb", 0) for s in samples]
    io_r = [s.get("io_read_mb_s", 0) for s in samples]
    io_w = [s.get("io_write_mb_s", 0) for s in samples]
    gpu = [
        dev.get("utilization_pct", 0)
        for s in samples
        for dev in s.get("gpu_devices", [])
    ]
    point: Dict[str, Any] = {
        "t": t if t is not None else datetime.now().isoformat(),
        "cpu": round(sum(cpu) / len(cpu), 1) if cpu else 0,
        "mem_gb": round((sum(mem) / len(mem)) / 1024, 3) if mem else 0,
        "io_r": round(sum(io_r) / len(io_r), 3) if io_r else 0,
        "io_w": round(sum(io_w) / len(io_w), 3) if io_w else 0,
    }
    if gpu:
        point["gpu"] = round(sum(gpu) / len(gpu), 1)
    return point


def resample_timeline(
    samples: List[Dict[str, Any]], poll_interval: int
) -> List[Dict[str, Any]]:
    """Resample raw resource_samples.json entries into compact timeline points.

    Buckets samples by elapsed_seconds // poll_interval, averages each bucket
    using samples_to_point(). Used by resume --sync to reconstruct the timeline
    that the live coordinator would have produced incrementally.
    """
    if not samples:
        return []
    buckets: Dict[int, List[Dict[str, Any]]] = {}
    for s in samples:
        key = int(s.get("elapsed_seconds", 0) // poll_interval)
        buckets.setdefault(key, []).append(s)
    points = []
    for bucket in (buckets[k] for k in sorted(buckets)):
        ts = bucket[-1].get("timestamp")
        t = datetime.fromtimestamp(ts).isoformat() if ts else None
        points.append(samples_to_point(bucket, t=t))
    return points


class BaseQueue(ABC):
    """Abstract base class for queue implementations.

    Implements template method pattern with:
    - Concrete execute() orchestrating main execution loop
    - Abstract methods for queue-specific operations
    - Helper methods using shared utilities

    Subclasses must implement 5 abstract methods:
    1. _initialize_queue() - Queue-specific startup
    2. _cleanup_queue() - Queue-specific cleanup
    3. _get_ready_jobs_queue_specific() - Find ready jobs (can vary by queue type)
    4. _submit_job() - Submit a job to queue system
    5. _check_job_status() - Check job completion/failure

    Example usage:

        class MyQueue(BaseQueue):
            def _initialize_queue(self):
                # Start queue service
                pass

            def _cleanup_queue(self):
                # Stop queue service
                pass

            def _get_ready_jobs_queue_specific(self):
                # Get jobs ready to submit
                return self.scheduler.get_ready_jobs()

            def _submit_job(self, run_id, job_data):
                # Submit job and return queue ID
                return queue_id_or_none

            def _check_job_status(self, run_id, job_data):
                # Check job status
                return status, reason

        queue = MyQueue(log)
        queue.execute()
    """

    def __init__(
        self,
        log: Any,
        runtime_file: str,
        handler: Any = None,
        poll_interval: int = 1,
    ):
        """Initialize base queue handler.

        Args:
            log: Logger object for output
            runtime_file: Path to pipeline_runtime.yaml
            handler: Optional QueueCommandHandler for queue-specific operations
                     If provided, concrete implementations of abstract methods will use it
            poll_interval: Seconds between status check iterations (default: 1)
        """
        self.log = log
        self.runtime_file = runtime_file
        self.runtime = Runtime(runtime_file)
        self.handler = handler
        self.poll_interval = poll_interval
        self.scheduler = None
        self.progress_display = None
        self.shutdown_pending = False
        self.initial_jobs_observed = False
        self.api_client = None
        self.progress_watcher = None
        self.command_watcher = None
        # File-offset cache for incremental resource_timeline updates.
        # Keyed by (run_id, queue_id) so a resubmission (new queue_id) starts
        # from offset 0 without any explicit reset logic.
        self._last_resource_sample_idx: Dict[Tuple[str, Optional[str]], int] = {}
        # Tracks (run_id, queue_id) pairs whose terminal transition has been
        # processed by this monitor session (update_job_status written +
        # _on_job_terminal called). This is monitor bookkeeping, not job state.
        # Keyed by queue_id so resubmission (new queue_id) is naturally re-tracked.
        self._terminal_jobs_handled: set = set()

    # ===== API Watcher Lifecycle Helpers =====

    def _save_queue_config_to_metadata(self, queue_config: dict) -> None:
        """Write queue config into __pipeline_metadata__ for resume support.

        Args:
            queue_config: Dict of queue-specific settings to persist.
        """
        try:
            with open(self.runtime_file, "r") as f:
                runtime_data = yaml.safe_load(f) or {}
            if "__pipeline_metadata__" in runtime_data:
                runtime_data["__pipeline_metadata__"]["queue_config"] = queue_config
                with open(self.runtime_file, "w") as f:
                    yaml.dump(
                        runtime_data, f, default_flow_style=False, sort_keys=False
                    )
                self.log.log.debug("Stored queue configuration in metadata for resume")
        except Exception as e:
            self.log.log.debug(f"Could not store queue config in metadata: {e}")

    def _initialize_api_watchers(self) -> None:
        """Start API watchers and register run_id/worker_id in metadata."""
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

            # Save run_id, run_hash, and worker_id if this is a new registration
            if (
                self.api_client
                and self.api_client.pipeline_id
                and existing_run_id is None
            ):
                try:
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
                            f"Saved run_id {self.api_client.pipeline_id} and "
                            f"worker_id {self.api_client.worker_id} to metadata"
                        )
                except Exception as e:
                    self.log.log.warning(
                        f"Failed to save run_id/worker_id to metadata: {e}"
                    )
        else:
            self.log.log.info("API integration not configured or failed to initialize")

    def _cleanup_api_watchers(self) -> None:
        """Send final progress and stop API watcher processes."""
        if self.api_client:
            try:
                self.log.log.info("Sending final progress update...")
                self.api_client.send_progress(self.runtime_file)
                self.log.log.info("Final progress update sent")
            except Exception as e:
                self.log.log.error(f"Failed to send final progress update: {e}")

        if self.progress_watcher or self.command_watcher:
            try:
                stop_api_watchers(self.progress_watcher, self.command_watcher, self.log)
            except Exception as e:
                self.log.log.warning(f"Error stopping API watchers: {e}")

    # ===== Template Method - Main Execution Loop =====
    # This is the core orchestration logic shared by all queue types.
    # Do not override this method - instead override the abstract methods.

    def execute(self) -> None:
        """Main execution loop (template method).

        Orchestrates:
        1. Queue initialization
        2. Scheduler setup
        3. Main loop:
           - Submit ready jobs
           - Monitor job completion
           - Detect and handle blocking
           - Graceful shutdown on pipeline stall
        4. Final summary display
        5. Queue cleanup

        Do not override this method. Instead, implement the abstract methods
        to customize behavior for your queue system.
        """
        self.log.log.info("=" * 80)
        self.log.log.info("Queue Initialization")
        self.log.log.info("=" * 80)

        # Initialize queue-specific services
        self._initialize_queue()
        self._setup_scheduler()

        # Check if there are jobs to execute
        if self.scheduler.is_complete():
            self.log.log.info("No jobs to execute")
            self._cleanup_queue()
            return

        total_jobs = self._count_jobs()
        self.log.log.info(f"Total jobs to execute: {total_jobs}")

        self.log.log.info("=" * 80)
        self.log.log.info("Queue Execution")
        self.log.log.info("=" * 80)

        has_blocked = False
        blocked_ids = None

        try:
            while not self.scheduler.is_complete():
                # Refresh scheduler from YAML each cycle — always current state
                self.scheduler = Scheduler(self.runtime.read())

                if not self.shutdown_pending:
                    ready_jobs = self._get_ready_jobs_queue_specific()
                    submitted_jobs = self.scheduler.get_submitted_jobs()

                    if len(submitted_jobs) > 0:
                        self.initial_jobs_observed = True

                    stats = self.scheduler.get_stats()
                    # Include cancelled: an externally-cancelled job with pending
                    # dependents should trigger the blocking check even if no job
                    # has failed or completed yet.
                    has_any_terminal = (
                        stats["completed"] + stats["failed"] + stats["cancelled"]
                    ) > 0

                    # Blocking check: idle queue (nothing running or ready) with
                    # at least one terminal job (so we're past the initial state).
                    should_check_blocking = (
                        len(ready_jobs) == 0
                        and len(submitted_jobs) == 0
                        and has_any_terminal
                    )

                    if should_check_blocking:
                        has_blocked, block_msg, blocked_ids = (
                            self._detect_blocked_jobs()
                        )
                        if has_blocked:
                            self._log_block_message(block_msg)
                            self.shutdown_pending = True

                    if not self.shutdown_pending:
                        self._submit_ready_jobs()

                # Always monitor completions — even during shutdown we need to
                # drain running jobs so _handle_shutdown sees an empty queue.
                self._monitor_job_completion()

                if self.shutdown_pending:
                    if self._handle_shutdown(has_blocked, blocked_ids):
                        break

                # Show progress
                self._show_progress(total_jobs)

                time.sleep(self.poll_interval)

        finally:
            # Final summary and cleanup
            self._finalize(total_jobs)
            self._cleanup_queue()

    # ===== Abstract Methods - Must Implement in Subclass =====

    @abstractmethod
    def _initialize_queue(self) -> None:
        """Queue-specific initialization.

        Called at the start of post_run() to set up queue system.

        Examples:
        - Create multiprocessing pool (parallel)
        - Query SLURM user and quotas (SLURM)
        - Initialize connection to queue system (PBS, LSF, etc.)

        Should raise an exception if initialization fails.
        """
        pass

    @abstractmethod
    def _cleanup_queue(self) -> None:
        """Queue-specific cleanup.

        Called at the end of post_run() to shut down queue system.

        Examples:
        - Close and terminate multiprocessing pool (parallel)
        - Stop quota manager threads (SLURM)
        - Close external connections
        """
        pass

    def _get_ready_jobs_queue_specific(
        self,
    ) -> List[Tuple[str, Dict[str, Any]]]:
        """Get jobs ready to submit.

        Default: a job is ready when all its dependencies are completed.
        Override only if your queue system has additional constraints.

        Returns:
            List of (run_id, job_data) tuples for jobs ready to submit
        """
        return self.scheduler.get_ready_jobs()

    def _get_all_job_statuses(
        self,
        jobs: List[Tuple[str, Dict[str, Any]]],
    ) -> Dict[str, Tuple[str, Optional[str]]]:
        """Get status for all monitored jobs.

        Default: per-job calls to _check_job_status.
        Override for bulk queries (e.g. SLURM squeue/sacct in one call).

        Returns:
            {run_id: (status, reason)}
        """
        return {
            run_id: self._check_job_status(run_id, job_data)
            for run_id, job_data in jobs
        }

    def _submit_job(
        self,
        run_id: str,
        job_data: Dict[str, Any],
    ) -> Optional[str]:
        """Submit a single job to queue system.

        Called for each ready job. Should update runtime YAML status internally
        or return queue ID for tracking.

        Default implementation (if handler provided):
            - Extracts command and requirements from job_data
            - Passes run_id to handler for tracking
            - Delegates to handler.submit_job()
            - Returns queue ID for tracking

        Args:
            run_id: Pipeline job ID (internal tracking)
            job_data: Job configuration dict from runtime YAML
                     Contains: command, requirements, dependencies, etc.

        Returns:
            Queue-specific job ID (e.g., SLURM job number) or None if failed

        Override if you need custom submission logic beyond the handler.
        """
        if self.handler:
            command = job_data.get("command")
            requirements = job_data.get("requirements", {})
            return self.handler.submit_job(command, requirements, run_id=run_id)
        # Subclasses must override if no handler provided
        raise NotImplementedError(
            "_submit_job must be implemented or handler must be provided"
        )

    def _check_job_status(
        self,
        run_id: str,
        job_data: Dict[str, Any],
    ) -> Tuple[str, Optional[str]]:
        """Check if a submitted job completed/failed.

        Called for each submitted job to determine its current state.

        Default implementation (if handler provided):
            - Gets queue_id from job_data
            - Delegates to handler.check_job_status()
            - Returns status tuple

        Args:
            run_id: Pipeline job ID
            job_data: Job configuration dict (includes queue_id)

        Returns:
            Tuple of (status, reason):
            - status: One of 'completed', 'failed', 'running', 'pending', 'unknown'
            - reason: Optional message explaining state (e.g., "Exit code: 1")

        Override if you need custom status checking logic beyond the handler.
        """
        if self.handler:
            queue_id = job_data.get("queue_id")
            if not queue_id:
                return ("unknown", "No queue_id")
            return self.handler.check_job_status(queue_id)
        # Subclasses must override if no handler provided
        raise NotImplementedError(
            "_check_job_status must be implemented or handler must be provided"
        )

    # ===== Concrete Helper Methods (Can override for customization) =====

    def _setup_scheduler(self) -> None:
        """Set up Scheduler and ProgressDisplay."""
        self.scheduler = Scheduler(self.runtime.read())
        self.progress_display = ProgressDisplay()

    def _get_resource_manager(self) -> ResourceManager:
        """Get ResourceManager implementation (override for custom managers).

        Default: NoOpResourceManager (no constraints, used when quota tracking is not needed).
        Override to return LocalResourceManager (parallel) or SlurmQuotaManager (SLURM).
        """
        return NoOpResourceManager()

    def _count_jobs(self) -> int:
        """Count actual jobs (excluding metadata entries)."""
        return len(self.scheduler.snap)

    def _detect_blocked_jobs(self) -> Tuple[bool, Optional[str], Optional[List[str]]]:
        """Detect blocked jobs using common utility function."""
        return check_for_blocked_jobs(
            self.scheduler,
            self.log,
            self._get_resource_manager(),
        )

    def _log_block_message(self, message: str) -> None:
        """Log blocked job diagnostic message with formatting."""
        self.log.log.warning("")
        for line in message.split("\n"):
            self.log.log.warning(line)
        self.log.log.warning("")

    def _handle_shutdown(
        self,
        has_blocked: bool,
        blocked_ids: Optional[List[str]],
    ) -> bool:
        """Handle graceful shutdown.

        Args:
            has_blocked: Whether blocking was detected
            blocked_ids: List of blocked job IDs to cancel (if any)

        Returns:
            True if we should break from main loop, False to continue waiting
        """
        submitted = self.scheduler.get_submitted_jobs()
        if len(submitted) == 0:
            # No jobs running - safe to shutdown
            handle_graceful_shutdown(
                self.runtime,
                self.log,
                blocked_ids,
            )
            return True  # Break from loop

        return False  # Continue waiting for jobs to finish

    def _submit_ready_jobs(self) -> None:
        """Get ready jobs and submit them.

        Calls _submit_job() for each ready job and updates status in YAML.
        """
        ready_jobs = self._get_ready_jobs_queue_specific()

        submitted_count = 0
        for run_id, job_data in ready_jobs:
            queue_id = self._submit_job(run_id, job_data)
            if queue_id:
                self.runtime.update(
                    run_id, JobStatus.SUBMITTED.value, queue_id=queue_id
                )
                submitted_count += 1

        if submitted_count > 0:
            self.log.log.debug(f"Submitted {submitted_count} job(s)")

    def _get_jobs_to_monitor(self) -> List[Tuple[str, Dict[str, Any]]]:
        """Return jobs to inspect this poll cycle.

        Default: submitted and running jobs (appropriate for remote queues like
        SLURM where the monitor is the sole status writer).

        Override for queues where workers write status directly (e.g. parallel),
        so that worker-written terminal states are also visible.
        """
        return self.scheduler.get_submitted_jobs()

    def _on_job_terminal(self, run_id: str, status: str) -> None:
        """Hook called once when a job reaches a terminal state.

        Override to release queue-specific resources (e.g. CPU/memory pool slots).
        Called after the YAML status has been written and before cascade cancellation.

        Args:
            run_id: Pipeline job ID
            status: Terminal status ('completed', 'failed', or 'cancelled')
        """
        pass

    def _poll_running_job_resources(
        self, run_id: str, job_data: Dict[str, Any]
    ) -> None:
        """Read resource_samples.json for a running job and append new points to timeline.

        Reads only samples beyond the last processed index to avoid reprocessing.

        Args:
            run_id: Pipeline job ID
            job_data: Job configuration dict (contains 'command' with --log path)
        """
        try:
            command = job_data.get("command", "")
            if "--log" not in command:
                return
            command_parts = command.split()
            log_index = command_parts.index("--log")
            if log_index + 1 >= len(command_parts):
                return
            log_base_dir = command_parts[log_index + 1]
            samples = read_json_from_log_subdirs(log_base_dir, "resource_samples.json")
            if not samples or not isinstance(samples, list):
                return

            queue_id = job_data.get("queue_id")
            cache_key = (run_id, queue_id)
            last_idx = self._last_resource_sample_idx.get(cache_key, 0)
            new_samples = samples[last_idx:]
            if not new_samples:
                return

            # Compute compact summary over new samples
            cpu_values = [s.get("cpu_percent", 0) for s in new_samples]
            mem_values = [s.get("memory_rss_mb", 0) for s in new_samples]
            io_r_values = [s.get("io_read_mb_s", 0) for s in new_samples]
            io_w_values = [s.get("io_write_mb_s", 0) for s in new_samples]
            gpu_values = []
            for s in new_samples:
                for dev in s.get("gpu_devices", []):
                    gpu_values.append(dev.get("utilization_pct", 0))

            point: Dict[str, Any] = {
                "t": datetime.now().isoformat(),
                "cpu": round(sum(cpu_values) / len(cpu_values), 1) if cpu_values else 0,
                "mem_gb": round((sum(mem_values) / len(mem_values)) / 1024, 3)
                if mem_values
                else 0,
                "io_r": round(sum(io_r_values) / len(io_r_values), 3)
                if io_r_values
                else 0,
                "io_w": round(sum(io_w_values) / len(io_w_values), 3)
                if io_w_values
                else 0,
            }
            if gpu_values:
                point["gpu"] = round(sum(gpu_values) / len(gpu_values), 1)

            self.runtime.update_resources(run_id, point)
            self._last_resource_sample_idx[cache_key] = last_idx + len(new_samples)

        except (ValueError, IndexError, KeyError, TypeError):
            pass

    def _monitor_job_completion(self) -> None:
        """Monitor jobs for completion and status transitions.

        Uses _get_jobs_to_monitor() to determine which jobs to inspect, so
        subclasses can change the iteration scope without reimplementing the
        full reaction logic.

        _terminal_jobs_handled is keyed by (run_id, queue_id). This is monitor
        bookkeeping — it records which specific job instances have had their
        terminal transition processed (_on_job_terminal called). It is necessary
        because parallel-queue workers write status directly to the YAML, so the
        YAML status alone cannot distinguish "worker wrote it, monitor hasn't
        processed it yet" from "monitor already processed it". After resubmission
        the new queue_id produces a new key, so tracking resumes naturally.
        """
        jobs = self._get_jobs_to_monitor()
        if not jobs:
            return
        statuses = self._get_all_job_statuses(jobs)

        for run_id, job_data in jobs:
            status, reason = statuses.get(run_id, ("unknown", None))
            queue_id = job_data.get("queue_id")
            terminal_key = (run_id, queue_id)

            if status == "running":
                # Only write the submitted→running transition; guard against stale
                # queue_id so a mid-cycle resubmission is not overwritten.
                yaml_status = self.scheduler.snap.get(run_id, {}).get("status")
                if yaml_status == JobStatus.SUBMITTED.value:
                    if self.runtime.update(
                        run_id, JobStatus.RUNNING.value, queue_id_guard=queue_id
                    ):
                        self.log.log.debug(f"[RUNNING] {run_id}")
                self._poll_running_job_resources(run_id, job_data)

            elif terminal_key not in self._terminal_jobs_handled:
                if status not in ("completed", "failed", "cancelled"):
                    continue  # pending / unknown — not terminal yet

                self._poll_running_job_resources(run_id, job_data)

                if status == "completed":
                    if self.runtime.update(
                        run_id, JobStatus.COMPLETED.value, queue_id_guard=queue_id
                    ):
                        self._terminal_jobs_handled.add(terminal_key)
                        self.log.log.debug(f"[COMPLETED] {run_id}")
                        self._on_job_terminal(run_id, "completed")

                elif status == "cancelled":
                    if self.runtime.update(
                        run_id, JobStatus.CANCELLED.value, queue_id_guard=queue_id
                    ):
                        self._terminal_jobs_handled.add(terminal_key)
                        self.log.log.info(f"[CANCELLED] {run_id}")
                        self._on_job_terminal(run_id, "cancelled")
                        self._cascade_cancel_on_failure(run_id)

                elif status == "failed":
                    self._poll_running_job_resources(run_id, job_data)
                    error_msg = f"Job failed: {reason}" if reason else "Job failed"
                    if self.runtime.update(
                        run_id,
                        JobStatus.FAILED.value,
                        queue_id_guard=queue_id,
                        error_msg=error_msg,
                    ):
                        self._terminal_jobs_handled.add(terminal_key)
                        self.log.log.error(f"[FAILED] {run_id}: {reason or 'unknown'}")
                        self._on_job_terminal(run_id, "failed")
                        self._cascade_cancel_on_failure(run_id)

    def _cascade_cancel_on_failure(self, failed_job_id: str) -> None:
        """Cancel all jobs that depend on a failed job (cascade cancellation).

        Finds all jobs (transitively) that depend on the failed job and:
        - Cancels submitted/running jobs via handler.cancel_jobs()
          (monitoring will detect and update status)
        - Marks pending jobs as cancelled in runtime YAML

        Args:
            failed_job_id: Run ID of the job that failed
        """
        # Find all jobs that need to be cancelled
        to_cancel = cascade_cancel_dependents(
            self.runtime_file,
            failed_job_id,
            self.log,
        )

        if not to_cancel:
            return

        # Separate jobs with queue_id (submitted/running) from pending jobs
        jobs_with_queue_id = [
            (run_id, queue_id, name) for run_id, queue_id, name in to_cancel if queue_id
        ]
        pending_jobs = [
            (run_id, name) for run_id, queue_id, name in to_cancel if not queue_id
        ]

        # Cancel submitted/running jobs via queue system
        # Monitoring will detect the cancellation and update YAML
        if jobs_with_queue_id:
            queue_ids = [queue_id for _, queue_id, _ in jobs_with_queue_id]
            job_names = ", ".join([name for _, _, name in jobs_with_queue_id])
            self.log.log.warning(
                f"Cascade cancelling {len(jobs_with_queue_id)} submitted/running job(s) "
                f"that depend on failed job {failed_job_id}: {job_names}"
            )

            try:
                self.handler.cancel_jobs(queue_ids)
            except Exception as e:
                self.log.log.error(f"Failed to cancel jobs via queue system: {e}")

        # Mark pending jobs as cancelled (they haven't been submitted yet)
        if pending_jobs:
            self.log.log.warning(
                f"Marking {len(pending_jobs)} pending job(s) as cancelled "
                f"due to failed dependency {failed_job_id}"
            )
            for run_id, name in pending_jobs:
                self.runtime.update(
                    run_id,
                    JobStatus.CANCELLED.value,
                    error_msg=f"Dependency failed: {failed_job_id}",
                )
                self.log.log.info(f"[CASCADE CANCEL] {name} ({run_id})")

    def _show_progress(self, total_jobs: int) -> None:
        """Display current progress.

        Shows job table with status counts and resource utilization.
        """
        stats = self.scheduler.get_stats()
        resource_stats = self._get_resource_manager().get_stats()

        # Filter out metadata entries
        jobs = self.scheduler.get_job_entries()

        self.progress_display.show_pipeline_status(jobs, stats, resource_stats)

    def _on_pipeline_complete(self, manifest_path: str) -> None:
        """Post-pipeline hook: integrity check on declared final outputs.

        Override in cloud-specific queues to add behaviour (e.g. object storage
        transfer) before or after the default integrity check. Call super() to
        keep the default check.

        Args:
            manifest_path: Path to pipeline_outputs.tsv written by Pipeline.submit()
        """
        from pype.utils.queues import check_final_outputs

        check_final_outputs(manifest_path, self.runtime_file, self.log)

    def _finalize(self, total_jobs: int) -> None:
        """Show final summary and cleanup.

        Args:
            total_jobs: Total number of jobs in pipeline
        """
        show_final_summary(
            self.scheduler,
            self.progress_display,
            self.log,
            total_jobs,
            runtime=self.runtime,
        )
        manifest_path = PipelineLogDir(
            os.path.dirname(self.runtime_file)
        ).pipeline_outputs_tsv
        self._on_pipeline_complete(manifest_path)
