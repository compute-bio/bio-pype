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

import atexit
import json
import os
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from datetime import datetime
from typing import Any, Optional

import yaml

from pype.__config__ import (
    PYPE_MONITOR_FLUSH_INTERVAL,
    PYPE_MONITOR_INTERVAL,
    PYPE_POWER_IDLE_W,
    PYPE_POWER_LOADED_W,
)
from pype.utils.carbon import (
    estimate_job_co2_from_samples,
    pipeline_power_curve,
)
from pype.utils.compute_bio_api import initialize_api_watcher, stop_api_watchers
from pype.utils.logs import PipelineLogDir, QueueLogDir
from pype.utils.overlay import _resolve_backend
from pype.utils.progress import ProgressDisplay
from pype.utils.queues import (
    ResourceManager,
    cascade_cancel_dependents,
    check_final_outputs,
    check_for_blocked_jobs,
    handle_graceful_shutdown,
    show_final_summary,
)
from pype.utils.resource_monitor import ResourceMonitor
from pype.utils.runlock import CoordinatorLock, force_takeover_requested
from pype.utils.runtime import JobStatus, Runtime
from pype.utils.scheduler import Scheduler


class NoOpResourceManager(ResourceManager):
    """ResourceManager that applies no constraints (used when quota tracking is not needed)."""

    def can_allocate(self, *args, **kwargs) -> bool:
        return True

    def allocate(self, *args, **kwargs) -> None:
        pass

    def release(self, *args, **kwargs) -> None:
        pass

    def get_stats(self) -> dict[str, Any]:
        return {}


def samples_to_point(
    samples: list[dict[str, Any]], t: Any = None
) -> dict[str, Any]:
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
    gpu_util = [
        dev.get("utilization_pct", 0)
        for s in samples
        for dev in s.get("gpu_devices", [])
    ]
    gpu_power = [
        dev["power_w"]
        for s in samples
        for dev in s.get("gpu_devices", [])
        if "power_w" in dev
    ]
    point: dict[str, Any] = {
        "t": t if t is not None else datetime.now().isoformat(),
        "cpu": round(sum(cpu) / len(cpu), 1) if cpu else 0,
        "mem_gb": round((sum(mem) / len(mem)) / 1024, 3) if mem else 0,
        "io_r": round(sum(io_r) / len(io_r), 3) if io_r else 0,
        "io_w": round(sum(io_w) / len(io_w), 3) if io_w else 0,
    }
    if gpu_util:
        point["gpu"] = round(sum(gpu_util) / len(gpu_util), 1)
    if gpu_power:
        point["gpu_w"] = round(sum(gpu_power) / len(gpu_power), 1)
    return point


def resample_timeline(
    samples: list[dict[str, Any]], poll_interval: int
) -> list[dict[str, Any]]:
    """Resample raw resource_samples.json entries into compact timeline points.

    Buckets samples by elapsed_seconds // poll_interval, averages each bucket
    using samples_to_point(). Used by resume --sync to reconstruct the timeline
    that the live coordinator would have produced incrementally.
    """
    if not samples:
        return []
    buckets: dict[int, list[dict[str, Any]]] = {}
    for s in samples:
        key = int(s.get("elapsed_seconds", 0) // poll_interval)
        buckets.setdefault(key, []).append(s)
    points = []
    for bucket in (buckets[k] for k in sorted(buckets)):
        ts = bucket[-1].get("timestamp")
        t = datetime.fromtimestamp(ts).isoformat() if ts else None
        points.append(samples_to_point(bucket, t=t))
    return points


# Backstop for _enqueue_runtime_change. Reached only if the loop is wedged or
# gone; normally a change is applied within milliseconds of being queued.
_CHANGE_TIMEOUT = 30.0


class _RuntimeChange:
    """One API-requested mutation, waiting for the main loop to apply it."""

    __slots__ = ("change", "done", "result")

    def __init__(self, change):
        self.change = change
        self.done = threading.Event()
        self.result: dict[str, Any] = {}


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
        self.run_lock: Optional[CoordinatorLock] = None
        self.handler = handler
        # Changes requested by the API arrive on the CommandWatcher thread, but
        # only this loop may mutate the runtime. The handler's seam is redirected
        # here so those changes are queued and applied by the loop instead.
        self._pending_changes: deque[_RuntimeChange] = deque()
        self._pending_lock = threading.Lock()
        self._command_event = threading.Event()
        if handler is not None:
            handler.runtime = self.runtime
            handler.apply_runtime_change = self._enqueue_runtime_change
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
        self._last_resource_sample_idx: dict[tuple[str, Optional[str]], int] = (
            {}
        )
        # Tracks (run_id, queue_id) pairs whose terminal transition has been
        # processed by this monitor session (update_job_status written +
        # _on_job_terminal called). This is monitor bookkeeping, not job state.
        # Keyed by queue_id so resubmission (new queue_id) is naturally re-tracked.
        self._terminal_jobs_handled: set = set()

    # ===== API Watcher Lifecycle Helpers =====

    def _save_queue_config_to_metadata(self, queue_config: dict) -> None:
        """Write queue config into __pipeline_metadata__ for resume support."""
        self.runtime.update_metadata(queue_config=queue_config)
        self.log.log.debug("Stored queue configuration in metadata for resume")

    def _initialize_api_watchers(self) -> None:
        """Start API watchers and register run_id/worker_id in metadata."""
        metadata = self.runtime.read_metadata()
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
            if (
                self.api_client
                and self.api_client.pipeline_id
                and existing_run_id is None
            ):
                self.runtime.update_metadata(
                    run_id=self.api_client.pipeline_id,
                    run_hash=self.api_client.pipeline_hash,
                    worker_id=self.api_client.worker_id,
                )
                self.log.log.info(
                    f"Saved run_id {self.api_client.pipeline_id} and "
                    f"worker_id {self.api_client.worker_id} to metadata"
                )
        else:
            self.log.log.info(
                "API integration not configured or failed to initialize"
            )

    def _cleanup_api_watchers(self) -> None:
        """Stop the API watcher threads.

        The shutdown sequence in _execute_run calls this, so a queue module
        does not have to and must not rely on doing it itself: forgetting left
        both threads running and no final push sent, with nothing in the log.
        Idempotent, so a queue that still calls it keeps working.

        Sending the final progress is deliberately *not* done here. See
        _send_final_progress.
        """
        if self.progress_watcher or self.command_watcher:
            try:
                stop_api_watchers(
                    self.progress_watcher, self.command_watcher, self.log
                )
            except Exception as e:
                self.log.log.warning(f"Error stopping API watchers: {e}")
            self.progress_watcher = None
            self.command_watcher = None

    def _send_final_progress(self) -> None:
        """Push the finished runtime to compute.bio. Must run last.

        send_progress re-reads pipeline_runtime.yaml from disk, so this has to
        follow both _finalize, which computes the carbon roll-up and the
        coordinator summary, and the flush that writes them. Sending it any
        earlier delivered a snapshot taken before those existed, which is why
        the web app showed per-step CO2eq (written into job entries during the
        run) but never the SCI or the coordinator's own consumption.
        """
        if not self.api_client:
            return
        try:
            self.log.log.info("Sending final progress update...")
            self.api_client.send_progress(self.runtime_file)
            self.log.log.info("Final progress update sent")
        except Exception as e:
            self.log.log.error(f"Failed to send final progress update: {e}")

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
        self._acquire_run_lock()
        self._start_coordinator_monitor()
        try:
            self._execute_run()
        finally:
            # No-op if _execute_run already stopped it before _finalize.
            self._stop_coordinator_monitor()
            self.run_lock.release()

    def _acquire_run_lock(self) -> None:
        """Take the single-writer lock for this run directory.

        Raises PipelineRunLockError when another coordinator is driving this
        run. A lock left behind by a killed coordinator is not a problem: it
        records who held it, so the next coordinator resolves it as dead and
        takes over. That is why there is no signal handler here.
        """
        lock_file = PipelineLogDir(
            os.path.dirname(os.path.abspath(self.runtime_file))
        ).coordinator_lock
        self.run_lock = CoordinatorLock(
            lock_file, handler=self.handler, log=self.log
        )
        self.run_lock.acquire(force=force_takeover_requested())
        atexit.register(self.run_lock.release)
        self._record_coordinator_identity()

    def _record_coordinator_identity(self) -> None:
        """Mirror the lock holder's identity into __pipeline_metadata__.

        The lock file already names this coordinator, but only something with
        access to the run directory can read it. __pipeline_metadata__ is
        uploaded to compute.bio wholesale at registration, so mirroring it here
        is what puts the scheduler job id, host and pid in front of the UI with
        no API change on either side. That is enough to find the coordinator in
        a queue (job id) or in a cloud console (instance id, when the queue
        knows it).

        Left in place when the coordinator dies: staleness is resolved from the
        heartbeat compute.bio already receives, not from this entry.
        """
        info = getattr(self.run_lock, "info", None)
        if not info:
            return
        # Merge: _stop_coordinator_monitor writes its own keys into the same
        # entry, and the two must not overwrite each other.
        metadata = self.runtime.read_metadata()
        if not metadata:
            # update_metadata is a no-op without the section, and a silently
            # missing coordinator entry in the UI is a confusing way to learn
            # that the runtime was written without one.
            self.log.log.warning(
                "No __pipeline_metadata__ section in "
                f"{self.runtime_file}; coordinator identity not recorded"
            )
            return
        entry = dict(metadata.get("coordinator") or {})
        entry.update(info)
        self.runtime.update_metadata(coordinator=entry)

    # ===== Runtime changes requested from outside the loop =====

    def _enqueue_runtime_change(self, change) -> dict[str, Any]:
        """Hand an API-requested change to the main loop and wait for the result.

        Replaces QueueCommandHandler.apply_runtime_change while a coordinator is
        running, so the loop stays the only writer. Called on the CommandWatcher
        thread, which is why blocking here is acceptable.

        The wait is short in practice because enqueuing wakes the loop out of its
        sleep. _CHANGE_TIMEOUT is only a backstop for a loop that is busy or gone.
        """
        pending = _RuntimeChange(change)
        with self._pending_lock:
            self._pending_changes.append(pending)
        self._command_event.set()

        if pending.done.wait(timeout=_CHANGE_TIMEOUT):
            return pending.result
        return {
            "success": False,
            "error": (
                "the pipeline coordinator did not apply this change within "
                f"{_CHANGE_TIMEOUT}s; it may be busy or shutting down"
            ),
        }

    def _apply_pending_commands(self) -> None:
        """Apply queued API changes. Must stay cheap: no sampling, no queue calls.

        This runs from inside the inter-cycle wait, so anything expensive added
        here would be driven by how often commands arrive rather than by
        poll_interval. That matters twice over: scheduler queries are rate-limited
        by site policy, and _poll_running_job_resources collapses everything since
        the last cycle into ONE resource_timeline point, so extra passes would
        distort every job's resource profile. Pinned by test_run_lock.py.
        """
        with self._pending_lock:
            if not self._pending_changes:
                return
            batch = list(self._pending_changes)
            self._pending_changes.clear()

        for pending in batch:
            try:
                pending.result = self.runtime.apply(pending.change)
            except Exception as e:
                self.log.log.error(f"API change failed: {e}")
                pending.result = {"success": False, "error": str(e)}
            finally:
                pending.done.set()

        self.runtime.flush()

    def _discard_pending_commands(self) -> None:
        """Release anyone waiting on a change this loop will never apply."""
        with self._pending_lock:
            batch = list(self._pending_changes)
            self._pending_changes.clear()
        for pending in batch:
            pending.result = {
                "success": False,
                "error": "pipeline coordinator stopped before applying this change",
            }
            pending.done.set()

    def _wait_for_next_cycle(self) -> None:
        """Sleep until the next cycle, waking early only to apply API changes.

        Command latency must not inherit poll_interval: that interval exists to
        be polite to the scheduler (sites ask for as much as 60s), and a cancel
        should not take a minute to land. A wake applies the queued changes and
        then waits out the *remainder* of the interval, so the loop itself still
        runs exactly once per poll_interval.
        """
        deadline = time.monotonic() + self.poll_interval
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._command_event.wait(remaining):
                return
            self._command_event.clear()
            self._apply_pending_commands()

    def _log_dir(self) -> PipelineLogDir:
        return PipelineLogDir(
            os.path.dirname(os.path.abspath(self.runtime_file))
        )

    def _start_coordinator_monitor(self) -> None:
        """Measure the coordinator itself for the whole run.

        The coordinator is the one process nothing was measuring: snippets carry
        their own monitor, so every stretch where no snippet is running counted
        as zero consumption even though a process sat there for the duration.

        Samples continue across resumes rather than starting over, because the
        coordinator is one logical process interrupted, unlike a snippet, which
        is resubmitted from scratch. The time it was *not* running contributes
        nothing, which is exactly right.
        """
        samples_path = self._log_dir().coordinator_resources
        previous: list[dict[str, Any]] = []
        if os.path.isfile(samples_path):
            try:
                with open(samples_path) as f:
                    previous = json.load(f)
            except (OSError, ValueError) as e:
                self.log.log.warning(f"Could not read coordinator samples: {e}")

        self.coordinator_monitor = ResourceMonitor(
            enable_gpu=False,
            log=self.log.log,
            flush_path=samples_path,
            flush_interval=PYPE_MONITOR_FLUSH_INTERVAL,
            # There is exactly one coordinator per run and it outlives every
            # snippet, so it is the natural process to refresh the shared
            # carbon cache: workers then read rather than fetch.
            carbon_role="coordinator",
        )
        # track_tree=False: on a local queue the snippets are children of this
        # process, and they already account for themselves.
        self.coordinator_monitor.start(
            os.getpid(),
            interval=PYPE_MONITOR_INTERVAL,
            track_tree=False,
            previous_samples=previous,
        )
        if previous:
            self.log.log.info(
                f"Coordinator monitor resumed with {len(previous)} earlier sample(s)"
            )

    def _stop_coordinator_monitor(self) -> None:
        """Stop the monitor and record the coordinator's own consumption."""
        monitor = getattr(self, "coordinator_monitor", None)
        if monitor is None or not monitor.is_running():
            return
        try:
            stats, samples = monitor.stop()
            with open(self._log_dir().coordinator_resources, "wt") as f:
                json.dump(samples, f, indent=2)
            # No ncpu: nothing sizes the coordinator, so it is priced on the
            # cores it actually used, which is what estimate_power_w does when
            # the request is unknown.
            summary = estimate_job_co2_from_samples(
                samples,
                power_idle_w=PYPE_POWER_IDLE_W,
                power_loaded_w=PYPE_POWER_LOADED_W,
            )
            # Merge rather than replace: _record_coordinator_identity wrote the
            # job id, host and pid into this same entry at lock time, and the
            # UI needs both halves.
            entry: dict[str, Any] = dict(
                self.runtime.read_metadata().get("coordinator") or {}
            )
            entry.update(
                {
                    "monitored_seconds": stats.get("duration_seconds", 0.0),
                    "sample_count": stats.get("sample_count", 0),
                    "cpu_percent_avg": stats.get("cpu_percent_avg", 0.0),
                    "memory_rss_mb_max": stats.get("memory_rss_mb_max", 0.0),
                }
            )
            if summary:
                entry["co2"] = summary
            self.runtime.update_metadata(coordinator=entry)
        except Exception as e:
            self.log.log.warning(f"Could not record coordinator resources: {e}")

    def _execute_run(self) -> None:
        """Execution loop proper. See execute(), which holds the run lock."""
        self.log.log.info("=" * 80)
        self.log.log.info("Queue Initialization")
        self.log.log.info("=" * 80)

        # Initialize queue-specific services
        self._initialize_queue()
        self._setup_scheduler()
        self._clean_after_unobserved_completions()

        # Persist queue config, API metadata, run_id written during init
        self.runtime.flush()

        total_jobs = self._count_jobs()

        # A run with nothing left to do still falls through to the loop below,
        # which exits immediately, so finalisation happens in exactly one place.
        # The summary describes the run as a whole rather than the work this
        # invocation happened to do, so `pype resume` on a completed pipeline
        # must still report carbon/SCI and check the final outputs.
        if self.scheduler.is_complete():
            self.log.log.info("No jobs to execute")
        else:
            self.log.log.info(f"Total jobs to execute: {total_jobs}")

        self.log.log.info("=" * 80)
        self.log.log.info("Queue Execution")
        self.log.log.info("=" * 80)

        has_blocked = False
        blocked_ids = None

        try:
            while not self.scheduler.is_complete():
                # Scheduler reflects end-of-last-cycle state (rebuilt at loop bottom)
                stats = self.scheduler.get_stats()

                if not self.shutdown_pending:
                    ready_jobs = self._get_ready_jobs_queue_specific()
                    submitted_jobs = self.scheduler.get_submitted_jobs()

                    if len(submitted_jobs) > 0:
                        self.initial_jobs_observed = True

                    # Include cancelled: an externally-cancelled job with pending
                    # dependents should trigger the blocking check even if no job
                    # has failed or completed yet.
                    has_any_terminal = (
                        stats["completed"]
                        + stats["failed"]
                        + stats["cancelled"]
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

                    # Nothing of this run is executing anywhere right now, and
                    # nothing will be until _submit_ready_jobs below. A queue
                    # that has to rearrange the storage its jobs read from can
                    # only do it here, on this thread, for exactly that reason.
                    if not self.shutdown_pending and not submitted_jobs:
                        self._on_queue_drained()

                    if not self.shutdown_pending:
                        self._submit_ready_jobs()

                # Always monitor completions — even during shutdown we need to
                # drain running jobs so _handle_shutdown sees an empty queue.
                self._monitor_job_completion()

                if self.shutdown_pending:
                    if self._handle_shutdown(has_blocked, blocked_ids):
                        break

                # One write per cycle; then rebuild scheduler from updated state
                self.runtime.flush()
                self.scheduler = Scheduler(self.runtime.read())

                # Show progress with fresh scheduler state
                self._show_progress(total_jobs)

                self._wait_for_next_cycle()

        finally:
            # Release the queue's resources first.  These are the only steps
            # with a running cost: a cloud queue's instances keep billing until
            # something terminates them, while everything below is bookkeeping
            # that can be redone from the run directory.  Ordering cleanup last
            # meant an exception, or a second Ctrl+C landing in _finalize,
            # stranded every live instance.
            #
            # Each step is isolated for the same reason: one failure must not
            # skip the rest.  KeyboardInterrupt is caught explicitly because it
            # is not an Exception, and interrupting a shutdown is exactly when
            # this matters most.
            for label, step in (
                ("queue cleanup", self._cleanup_queue),
                # Owned here rather than by each queue module: the ordering
                # below is the whole point, and a queue that wired it into its
                # own _cleanup_queue put the final push three steps too early.
                ("stop api watchers", self._cleanup_api_watchers),
                ("discard pending commands", self._discard_pending_commands),
                # Before _finalize, so the carbon roll-up sees the coordinator.
                ("stop coordinator monitor", self._stop_coordinator_monitor),
                ("finalize", lambda: self._finalize(total_jobs)),
                # After _finalize so carbon metadata (update_metadata) is included
                ("flush runtime", self.runtime.flush),
                # Last: send_progress re-reads the file, so it must follow the
                # flush or compute.bio never receives the carbon roll-up.
                ("send final progress", self._send_final_progress),
            ):
                try:
                    step()
                except (Exception, KeyboardInterrupt) as e:
                    self.log.log.warning(f"Shutdown step '{label}' failed: {e}")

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

    def _on_queue_drained(self) -> None:
        """Called on the loop thread when no job of this run is executing.

        Default no-op. Override for work that must not overlap with a running
        job: it is called before _submit_ready_jobs, so nothing is in flight
        and nothing has been launched yet, and it runs *on the loop thread*, so
        nothing can be launched while it works. That blocking is the point, not
        a limitation. It costs wall time and nothing else, since a drained
        queue has no workers billing.

        Called on every cycle that finds the queue empty, which in a DAG is
        often, so an override decides for itself whether there is anything
        worth doing.
        """

    def _get_ready_jobs_queue_specific(
        self,
    ) -> list[tuple[str, dict[str, Any]]]:
        """Get jobs ready to submit.

        Default: a job is ready when all its dependencies are completed.
        Override only if your queue system has additional constraints.

        Returns:
            List of (run_id, job_data) tuples for jobs ready to submit
        """
        return self.scheduler.get_ready_jobs()

    def _get_all_job_statuses(
        self,
        jobs: list[tuple[str, dict[str, Any]]],
    ) -> dict[str, tuple[str, Optional[str]]]:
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
        job_data: dict[str, Any],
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
        job_data: dict[str, Any],
    ) -> tuple[str, Optional[str]]:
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

    def _detect_blocked_jobs(
        self,
    ) -> tuple[bool, Optional[str], Optional[list[str]]]:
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
        blocked_ids: Optional[list[str]],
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

    def _admits_another_job(self) -> bool:
        """Whether the backend will accept one more submission right now.

        Override for a queue with an admission limit (a scheduler quota, a
        cloud instance cap). Returning False stops this cycle's submissions;
        the remaining ready jobs are retried on the next one.
        """
        return True

    def _get_allocation_unit(self, run_id: str) -> Optional[str]:
        """Return the partition/queue name or instance type the job was just
        submitted against, or None if the backend has no such concept.

        Called once, right after a successful submission. Default: unknown
        — override where the value is already known at submission time
        (e.g. the resource matcher's selected partition, or a cloud queue's
        chosen instance type).
        """
        return None

    def _submit_ready_jobs(self) -> None:
        """Get ready jobs and submit them.

        Calls _submit_job() for each ready job and updates status in YAML.
        """
        submitted_count = 0
        for run_id, job_data in self._get_ready_jobs_queue_specific():
            if not self._admits_another_job():
                break
            queue_id = self._submit_job(run_id, job_data)
            if queue_id:
                allocation_unit = self._get_allocation_unit(run_id)
                kwargs = (
                    {"allocation_unit": allocation_unit}
                    if allocation_unit
                    else {}
                )
                self.runtime.update(
                    run_id, JobStatus.SUBMITTED.value, queue_id=queue_id, **kwargs
                )
                submitted_count += 1

        if submitted_count > 0:
            self.log.log.debug(f"Submitted {submitted_count} job(s)")

    def _get_jobs_to_monitor(self) -> list[tuple[str, dict[str, Any]]]:
        """Return jobs to inspect this poll cycle.

        Default: submitted and running jobs (appropriate for remote queues like
        SLURM where the monitor is the sole status writer).

        Override for queues where workers write status directly (e.g. parallel),
        so that worker-written terminal states are also visible.
        """
        return self.scheduler.get_submitted_jobs()

    def _collect_job_artifacts(
        self, run_id: str, job_data: dict[str, Any]
    ) -> None:
        """Put a finished job's log files where the coordinator can read them.

        Called just before the terminal status is written, because that write
        is the only moment Runtime attaches them to the job entry.  Default:
        nothing to do, since a scheduler-backed queue's job wrote them to
        storage the coordinator already shares.  Override where the job ran on
        a machine of its own.
        """
        pass

    def _on_job_terminal(self, run_id: str, status: str) -> None:
        """Hook called once when a job reaches a terminal state.

        Override to release queue-specific resources (e.g. CPU/memory pool slots).
        Called after the YAML status has been written and before cascade cancellation.

        Args:
            run_id: Pipeline job ID
            status: Terminal status ('completed', 'failed', or 'cancelled')
        """
        pass

    def _clean_after_completion(self, run_id: str) -> None:
        """Remove the paths a completed job's step declared in clean_after.

        Runs on the loop thread, so the runtime keeps a single writer. A
        failure is logged and never fails the run.
        """
        paths = self.runtime.read().get(run_id, {}).get("clean_after")
        if not paths:
            return
        try:
            self._clean_outputs(paths)
        except Exception as e:
            self.log.log.warning(
                "clean_after for %s failed: %s" % (run_id, e)
            )

    def _clean_after_unobserved_completions(self) -> None:
        """Run clean_after for every job already completed at startup.

        A job can complete while no coordinator watches it (walltime hit,
        then resume syncs it to completed), so the hook above never fired.
        Backends treat an already removed path as done, so repeating it on
        every start is harmless.
        """
        for run_id, job in self.runtime.job_entries().items():
            if job.get("status") == JobStatus.COMPLETED.value and job.get(
                "clean_after"
            ):
                self._clean_after_completion(run_id)

    def _clean_outputs(self, paths: list[str]) -> None:
        """Remove finished intermediates through the storage backend.

        Override where outputs live somewhere the backend cannot reach from
        here (e.g. a cloud queue's snapshot registry).
        """
        _resolve_backend(self.log).remove(paths)

    def _read_job_resource_samples(
        self, run_id: str, job_data: dict[str, Any]
    ) -> Optional[list[dict[str, Any]]]:
        """Return every sample the job has flushed so far, or None.

        Default: read the file the snippet writes, which works wherever the
        coordinator shares a filesystem with the job (SLURM, LSF, local).
        Override where it does not — a cloud queue's samples sit on an instance
        and have to be fetched — and the epoch and resampling logic in
        _poll_running_job_resources is then reused unchanged.
        """
        log_base_dir = QueueLogDir.from_command(job_data.get("command", ""))
        if log_base_dir is None:
            return None
        snippet_log = QueueLogDir(log_base_dir.path).find_snippet_log()
        if not snippet_log:
            return None
        return snippet_log.read_resource_samples()

    def _poll_running_job_resources(
        self, run_id: str, job_data: dict[str, Any]
    ) -> Optional[dict]:
        """Resample a job's new samples into one timeline point.

        Returns the point dict, or None if there are no new samples or on error.
        The caller batches all points and writes them in a single operation.
        """
        try:
            samples = self._read_job_resource_samples(run_id, job_data)
            if not samples or not isinstance(samples, list):
                return None

            queue_id = job_data.get("queue_id")
            cache_key = (run_id, queue_id)
            last_idx = self._last_resource_sample_idx.get(cache_key, 0)
            new_samples = samples[last_idx:]
            if not new_samples:
                return None

            self._last_resource_sample_idx[cache_key] = last_idx + len(
                new_samples
            )
            return samples_to_point(new_samples)

        except Exception as e:
            self.log.log.warning(f"Failed to poll resources for {run_id}: {e}")
            return None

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

        # Collect resource points for all jobs — written in one batch at the end
        # instead of one write per job, reducing N read-modify-write cycles to one.
        resource_points: dict[str, dict] = {}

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
                point = self._poll_running_job_resources(run_id, job_data)
                if point:
                    resource_points[run_id] = point

            elif terminal_key not in self._terminal_jobs_handled:
                if status not in ("completed", "failed", "cancelled"):
                    continue  # pending / unknown — not terminal yet

                point = self._poll_running_job_resources(run_id, job_data)
                if point:
                    resource_points[run_id] = point

                # Before the status write, not after: Runtime.update attaches
                # resource_consumption, data_sizes and snapshot_registry from
                # the job's log directory at the moment it records a terminal
                # status, and never looks again.  A queue whose jobs write
                # those files somewhere else has to put them in place first,
                # or they are silently dropped — the run ends with
                # jobs_with_co2: 0 and no per-job resource record, while the
                # files sit on disk seconds later.
                self._collect_job_artifacts(run_id, job_data)

                if status == "completed":
                    if self.runtime.update(
                        run_id,
                        JobStatus.COMPLETED.value,
                        queue_id_guard=queue_id,
                    ):
                        self._terminal_jobs_handled.add(terminal_key)
                        self.log.log.debug(f"[COMPLETED] {run_id}")
                        self._on_job_terminal(run_id, "completed")
                        self._clean_after_completion(run_id)

                elif status == "cancelled":
                    if self.runtime.update(
                        run_id,
                        JobStatus.CANCELLED.value,
                        queue_id_guard=queue_id,
                    ):
                        self._terminal_jobs_handled.add(terminal_key)
                        self.log.log.info(f"[CANCELLED] {run_id}")
                        self._on_job_terminal(run_id, "cancelled")
                        self._cascade_cancel_on_failure(run_id)

                elif status == "failed":
                    error_msg = (
                        f"Job failed: {reason}" if reason else "Job failed"
                    )
                    if self.runtime.update(
                        run_id,
                        JobStatus.FAILED.value,
                        queue_id_guard=queue_id,
                        error_msg=error_msg,
                    ):
                        self._terminal_jobs_handled.add(terminal_key)
                        self.log.log.error(
                            f"[FAILED] {run_id}: {reason or 'unknown'}"
                        )
                        self._on_job_terminal(run_id, "failed")
                        self._cascade_cancel_on_failure(run_id)

        # Single write for all resource points collected this cycle.
        self.runtime.batch_update_resources(resource_points)

    def _cascade_cancel_on_failure(self, failed_job_id: str) -> None:
        """Cancel all jobs that depend on a failed job (cascade cancellation).

        Finds all jobs (transitively) that depend on the failed job and:
        - Cancels submitted/running jobs via handler.cancel_jobs()
          (monitoring will detect and update status)
        - Marks pending jobs as cancelled in runtime state

        Args:
            failed_job_id: Run ID of the job that failed
        """
        # Find all jobs that need to be cancelled
        to_cancel = cascade_cancel_dependents(
            self.runtime.read(),
            failed_job_id,
            self.log,
        )

        if not to_cancel:
            return

        # Separate jobs with queue_id (submitted/running) from pending jobs
        jobs_with_queue_id = [
            (run_id, queue_id, name)
            for run_id, queue_id, name in to_cancel
            if queue_id
        ]
        pending_jobs = [
            (run_id, name)
            for run_id, queue_id, name in to_cancel
            if not queue_id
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
                self.log.log.error(
                    f"Failed to cancel jobs via queue system: {e}"
                )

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

    def _on_pipeline_complete(
        self, manifest_path: str, runtime_data: dict[str, Any]
    ) -> None:
        """Post-pipeline hook: integrity check on declared final outputs.

        Override in cloud-specific queues to add behaviour (e.g. object storage
        transfer) before or after the default integrity check. Call super() to
        keep the default check.

        Args:
            manifest_path: Path to pipeline_outputs.tsv written by Pipeline.submit()
            runtime_data: Current in-memory runtime snapshot
        """

        check_final_outputs(manifest_path, runtime_data, self.log)

    def _finalize(self, total_jobs: int) -> None:
        """Show final summary and update carbon metadata; caller flushes afterward."""
        show_final_summary(
            self.scheduler,
            self.progress_display,
            self.log,
            total_jobs,
            runtime=self.runtime,
        )
        runtime_data = self.runtime.read()
        log_dir = PipelineLogDir(os.path.dirname(self.runtime_file))
        manifest_path = log_dir.pipeline_outputs_tsv
        self._write_power_profile(log_dir, runtime_data)
        self._on_pipeline_complete(manifest_path, runtime_data)

    def _write_power_profile(
        self, log_dir: PipelineLogDir, runtime_data: dict[str, Any]
    ) -> None:

        try:
            curve = pipeline_power_curve(runtime_data)
            if not curve:
                self.log.log.error(
                    "Pipeline power profile: no timeline data available, skipping"
                )
                return
            with open(log_dir.pipeline_power_profile, "wt") as f:
                yaml.dump(curve, f, default_flow_style=False)
            self.log.log.info(
                f"Wrote pipeline power profile ({len(curve)} bins)"
            )
        except Exception as e:
            self.log.log.error(f"Failed to write pipeline power profile: {e}")
