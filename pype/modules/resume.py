"""Pipeline Resume Module

Manages resumption of existing pipeline runs from runtime YAML files.

This module provides functionality to resume previously-started pipelines,
including:
- Automatic environment restoration from pipeline metadata
- Status reporting
- Selective job re-execution
- Queue system override

Example:
    pype resume logs/251112224941.984109_GUB5_test_simple_chain/pipeline_runtime.yaml
    pype resume --status pipeline_runtime.yaml
    pype resume --queue slurm --force-errors pipeline_runtime.yaml
"""

import os
import sys
from datetime import datetime
from typing import Any, Optional

import yaml

from pype.__config__ import PYPE_QUEUE_POLL_INTERVAL
from pype.argparse import ArgumentParser, _SubParsersAction
from pype.exceptions import PipelineRunLockError, PypeError
from pype.logger import PypeLogger
from pype.misc import create_minimal_profile, get_module_method
from pype.utils.logs import PipelineLogDir, QueueLogDir
from pype.utils.queue_base import resample_timeline
from pype.utils.queues import (
    _archive_job_attempt,
    _restore_environment_from_yaml,
    extract_snippet_name,
    get_job_entries,
    is_metadata_key,
    load_queue_handler,
    read_pipeline_runtime,
)
from pype.utils.runlock import (
    FORCE_TAKEOVER_ENV,
    CoordinatorLock,
    force_takeover_requested,
)
from pype.utils.runtime import JobStatus

_RESAMPLE_INTERVAL: int = (
    PYPE_QUEUE_POLL_INTERVAL if PYPE_QUEUE_POLL_INTERVAL is not None else 10
)


def _extract_log_dir(command: str) -> Optional[str]:
    """Fallback log-dir extraction when no queue handler is available."""
    parts = command.split()
    try:
        return parts[parts.index("--log") + 1]
    except (ValueError, IndexError):
        return None


def _reset_to_pending(job_data: dict) -> None:
    """Archive current execution fields and reset job to pending.

    Used by _apply_force_mode and _sync_runtime_with_queue so the archival
    logic is not duplicated. Previous attempt data (queue_id, started_at,
    resource_timeline, etc.) is preserved in previous_attempts.
    """
    _archive_job_attempt(job_data)
    job_data["status"] = JobStatus.PENDING.value


def _sync_runtime_with_queue(
    runtime_data: dict,
    handler: Any,
    log: Any,
) -> None:
    """Reconcile pipeline_runtime.yaml with actual queue and log state.

    Modifies runtime_data in-place. No jobs are cancelled.

    Layer 1: bulk-query the queue handler if it supports get_all_job_states().
    Layer 2: log inspection via QueueLogDir/SnippetLogDir for all remaining jobs.

    Processing order for timeline reconstruction: completed/failed first,
    running jobs last (minimises the gap for still-live jobs).
    """
    now = datetime.now().isoformat()

    # Snapshot jobs already done before sync — their resource_timeline is complete
    # and must not be touched by the reconstruction pass.
    already_done = {
        job_id
        for job_id, job_data in runtime_data.items()
        if not is_metadata_key(job_id)
        and job_data.get("status")
        in (JobStatus.COMPLETED.value, JobStatus.FAILED.value)
    }

    # --- Layer 1: bulk queue query (handler.get_all_job_states returns {} if not implemented) ---
    queue_states: dict[str, tuple[str, Optional[str]]] = {}
    queue_ids = [
        job_data.get("queue_id")
        for job_id, job_data in runtime_data.items()
        if not is_metadata_key(job_id)
        and job_data.get("status") != JobStatus.COMPLETED.value
        and job_data.get("queue_id")
    ]
    if queue_ids and handler:
        try:
            queue_states = handler.get_all_job_states(queue_ids)
            if queue_states:
                log.log.info(
                    f"Sync: queried {len(queue_ids)} queue IDs, got {len(queue_states)} responses"
                )
        except Exception as e:
            log.log.warning(f"Sync: queue state query failed: {e}")

    # --- Status resolution pass ---
    for job_id, job_data in runtime_data.items():
        if is_metadata_key(job_id):
            continue
        if job_data.get("status") == JobStatus.COMPLETED.value:
            continue

        queue_id = job_data.get("queue_id")
        command = job_data.get("command", "")
        log_dir = (
            handler.extract_log_path(command)
            if handler
            else _extract_log_dir(command)
        )
        snippet_name = extract_snippet_name(command)

        queue_result = queue_states.get(queue_id) if queue_id else None
        queue_status = queue_result[0] if queue_result else None

        if queue_status in (JobStatus.COMPLETED.value, JobStatus.FAILED.value):
            job_data["status"] = queue_status
            if "completed_at" not in job_data or "started_at" not in job_data:
                snippet_log = (
                    QueueLogDir(log_dir).snippet_log(snippet_name)
                    if log_dir and snippet_name
                    else None
                )
                if "completed_at" not in job_data:
                    job_data["completed_at"] = (
                        snippet_log and snippet_log.completion_time()
                    ) or now
                if "started_at" not in job_data:
                    job_data["started_at"] = (
                        snippet_log and snippet_log.start_time()
                    ) or now
            log.log.info(f"Sync: {job_id} → {queue_status} (from queue)")

        elif queue_status == JobStatus.RUNNING.value:
            # Job is still running — preserve all existing state, just confirm status.
            # Do NOT archive: this is not a previous attempt, the job is still executing.
            job_data["status"] = JobStatus.RUNNING.value
            log.log.info(f"Sync: {job_id} → running (from queue)")

        elif queue_status in (
            JobStatus.PENDING.value,
            JobStatus.SUBMITTED.value,
        ):
            job_data["status"] = JobStatus.SUBMITTED.value
            log.log.info(f"Sync: {job_id} → submitted (still queued)")

        else:
            # Not found in queue or Layer 1 not available — inspect logs
            completed = False
            if log_dir and snippet_name:
                completed = (
                    QueueLogDir(log_dir)
                    .snippet_log(snippet_name)
                    .completed_successfully()
                )

            if completed:
                job_data["status"] = JobStatus.COMPLETED.value
                snippet_log = QueueLogDir(log_dir).snippet_log(snippet_name)
                if "completed_at" not in job_data:
                    job_data["completed_at"] = (
                        snippet_log.completion_time() or now
                    )
                if "started_at" not in job_data:
                    job_data["started_at"] = snippet_log.start_time() or now
                log.log.info(f"Sync: {job_id} → completed (from log)")
            elif queue_id:
                # Had a queue_id but now untraceable — archive and resubmit
                _reset_to_pending(job_data)
                log.log.info(
                    f"Sync: {job_id} → pending (untraceable, attempt archived)"
                )
            # else: no queue_id, never submitted — leave as pending

    # --- Timeline reconstruction: completed/failed first, running last ---
    for target_statuses in (
        {JobStatus.COMPLETED.value, JobStatus.FAILED.value},
        {JobStatus.RUNNING.value},
    ):
        for job_id, job_data in runtime_data.items():
            if is_metadata_key(job_id):
                continue
            if job_id in already_done:
                continue
            if job_data.get("status") not in target_statuses:
                continue

            command = job_data.get("command", "")
            log_dir = (
                handler.extract_log_path(command)
                if handler
                else _extract_log_dir(command)
            )
            snippet_name = extract_snippet_name(command)
            if not log_dir or not snippet_name:
                continue

            snippet_log = QueueLogDir(log_dir).snippet_log(snippet_name)
            samples = snippet_log.read_resource_samples()
            if samples:
                job_data["resource_timeline"] = resample_timeline(
                    samples, _RESAMPLE_INTERVAL
                )

            for field, reader in [
                ("resource_consumption", snippet_log.read_resource_consumption),
                ("data_sizes", snippet_log.read_data_sizes),
                ("snapshot_registry", snippet_log.read_snapshot_registry),
            ]:
                val = reader()
                if val:
                    job_data[field] = val


def _print_pipeline_status(runtime_yaml: str, log: Any) -> None:
    """Print pipeline status summary and exit.

    Status table goes to stdout (for scripting); errors go through the logger.

    Args:
        runtime_yaml: Path to pipeline_runtime.yaml file
        log: PypeLogger instance
    """
    try:
        runtime_data = read_pipeline_runtime(runtime_yaml)
        metadata = runtime_data.get("__pipeline_metadata__", {})

        # Count jobs by status (exclude metadata entries)
        jobs = get_job_entries(runtime_data)

        if not jobs:
            print("No jobs found in pipeline")
            return

        status_counts = {}
        for job_id, job_data in jobs.items():
            status = job_data.get("status", "unknown")
            status_counts[status] = status_counts.get(status, 0) + 1

        # Print summary
        print("=" * 80)
        print("Pipeline Status Summary")
        print("=" * 80)

        if metadata:
            print(f"Run Name: {metadata.get('run_name', 'Unknown')}")
            print(f"Pipeline: {metadata.get('pipeline_name', 'Unknown')}")
            print(f"Submitted: {metadata.get('submission_time', 'Unknown')}")
            print(f"Queue: {metadata.get('queue_system', 'Unknown')}")
            if metadata.get("run_id"):
                print(f"Run ID: {metadata.get('run_id')}")
            print(f"Log: {metadata.get('log_directory', 'Unknown')}")
            print("-" * 80)

        total = len(jobs)
        print(f"Total jobs: {total}")
        print()

        known = [
            s.value
            for s in (
                JobStatus.COMPLETED,
                JobStatus.RUNNING,
                JobStatus.SUBMITTED,
                JobStatus.PENDING,
                JobStatus.FAILED,
                JobStatus.CANCELLED,
            )
        ]
        for status in known:
            count = status_counts.get(status, 0)
            if count > 0:
                pct = 100.0 * count / total
                print(f"  {status.capitalize():12s}: {count:4d} ({pct:5.1f}%)")

        for status, count in status_counts.items():
            if status not in known:
                pct = 100.0 * count / total
                print(f"  {status.capitalize():12s}: {count:4d} ({pct:5.1f}%)")

        print("=" * 80)

    except Exception as e:
        log.log.error(f"Error reading pipeline status: {e}")
        sys.exit(1)


def _write_runtime_atomically(runtime_yaml: str, runtime_data: dict) -> None:
    """Write the runtime YAML through a temp file, as Runtime.flush() does.

    ProgressWatcher re-reads this file on a timer, so a plain truncate-and-write
    can be observed torn.
    """
    tmp = f"{runtime_yaml}.tmp"
    with open(tmp, "wt") as f:
        yaml.dump(runtime_data, f, default_flow_style=False, sort_keys=False)
    os.replace(tmp, runtime_yaml)


def _execute_resume(
    runtime_yaml: str,
    queue: Optional[str],
    log: Any,
    force_errors: bool = False,
    force_all: bool = False,
    cancel_running: bool = False,
) -> bool:
    """Execute pipeline resume.

    Reconciling the YAML with the queue and picking up where the previous
    coordinator left off is the default. Cancelling in-flight work first is
    opt-in, because it is unrecoverable and is almost never what a resume of a
    coordinator that hit its wall time should do.

    Args:
        runtime_yaml: Path to pipeline_runtime.yaml file
        queue: Queue system to use (or None to use original from metadata)
        log: PypeLogger instance (created in resume_args before env restoration)
        force_errors: Re-run failed jobs
        force_all: Re-run all jobs regardless of status
        cancel_running: Cancel running/submitted jobs before resuming

    Returns:
        True if resume completed successfully, False otherwise
    """
    # Reload PYPE_QUEUES after environment restoration — must happen after
    # _restore_environment_from_yaml() so the correct queue module is loaded.
    from pype.__config__ import reload_pype_queues

    PYPE_QUEUES = reload_pype_queues()

    try:
        runtime_data = read_pipeline_runtime(runtime_yaml)
        metadata = runtime_data.get("__pipeline_metadata__", {})

        if not queue:
            queue = metadata.get("queue_system")
            if not queue:
                raise ValueError(
                    "Queue system not found in metadata and not specified with --queue"
                )

        log.log.info("=" * 80)
        log.log.info("Pipeline Resume")
        log.log.info("=" * 80)
        log.log.info(f"Resuming from: {runtime_yaml}")
        log.log.info(f"Using queue: {queue}")
        if cancel_running:
            log.log.warning(
                "Cancel mode: every running and submitted job will be cancelled"
            )
        else:
            log.log.info(
                "Reconciling YAML with queue/log state (no cancellations)"
            )
        if force_errors:
            log.log.info("Force mode: Re-running failed jobs")
        if force_all:
            log.log.info("Force mode: Re-running all jobs")

        # Try to get queue handler
        queue_handler = load_queue_handler(
            PYPE_QUEUES, queue, runtime_data, runtime_file=runtime_yaml
        )
        if queue_handler:
            log.log.info(
                f"Queue handler loaded: {queue_handler.__class__.__name__}"
            )

        # Take the single-writer lock before touching anything. Reconciliation,
        # cancellation and force mode all write, and the queue's execute() used
        # to be the first thing to check the lock, which is far too late: a
        # resume against a live run would rewrite its runtime file and cancel
        # its jobs, and only then decline to proceed. Two resumes racing (a UI
        # button pressed twice) hit the same window, with the loser clobbering
        # the winner's state after it had already started submitting.
        lock = CoordinatorLock(
            PipelineLogDir(
                os.path.dirname(os.path.abspath(runtime_yaml))
            ).coordinator_lock,
            handler=queue_handler,
            log=log,
        )
        lock.acquire(force=force_takeover_requested())
    except PipelineRunLockError as e:
        if e.state == "alive":
            # Nothing to do rather than an error: a repeated resume of a run
            # that is already being driven is a no-op, not a failure. Only the
            # unresolved case is worth pointing at --force-takeover.
            log.log.info(
                f"This run is already being driven by {e.holder}; nothing to do"
            )
            return True
        log.log.error(str(e))
        return False
    except KeyboardInterrupt:
        raise
    except Exception as e:
        import traceback

        log.log.error(f"Error resuming pipeline: {e}")
        log.log.error(traceback.format_exc())
        return False

    try:
        if not cancel_running:
            # Reconcile YAML with actual queue/log state — no cancellations
            runtime_data = read_pipeline_runtime(runtime_yaml)
            _sync_runtime_with_queue(runtime_data, queue_handler, log)
            _write_runtime_atomically(runtime_yaml, runtime_data)
            log.log.info("Sync complete — YAML updated")
        else:
            # Opt-in: cancel running/submitted jobs to prevent duplicates
            if queue_handler:
                log.log.info(
                    "Cancelling any running/submitted jobs before resuming..."
                )
                _cancel_running_jobs(runtime_yaml, queue_handler, log)
                log.log.info(
                    "Resetting cancelled jobs to pending for re-execution..."
                )
            else:
                log.log.warning(
                    "No queue handler available - skipping job cancellation. "
                    "Resume may create duplicate jobs if some are still running in the queue system."
                )

        _apply_force_mode(runtime_yaml, force_errors, force_all, log)

        # Execute queue to process remaining jobs
        log.log.info(f"Execute queue {queue}")
        log.log.info(f"queue {PYPE_QUEUES}")

        execute = get_module_method(PYPE_QUEUES, queue, "execute")
        if execute is not None:
            execute(log)
            log.log.info("Pipeline resume completed")
            return True
        else:
            log.log.error(f"Queue module {queue} does not have execute method")
            return False

    except KeyboardInterrupt:
        raise
    except Exception as e:
        import traceback

        log.log.error(f"Error resuming pipeline: {e}")
        log.log.error(traceback.format_exc())
        return False
    finally:
        # The queue's own BaseQueue._acquire_run_lock took this same lock
        # re-entrantly and released it as a no-op, so we are the one that
        # actually clears it.
        lock.release()


def _cancel_running_jobs(
    runtime_yaml: str, queue_handler: Any, log: Any
) -> None:
    """Cancel all running or submitted jobs before resuming.

    This prevents duplicate job execution when resuming after a crash.
    Only cancels if queue_handler is available.

    Args:
        runtime_yaml: Path to pipeline_runtime.yaml
        queue_handler: QueueCommandHandler instance (or None to skip)
        log: Logger instance
    """
    if not queue_handler:
        log.log.debug("No queue handler available - skipping job cancellation")
        return

    try:
        runtime_data = read_pipeline_runtime(runtime_yaml)
        cancelled_count = 0
        for job_id, job_data in runtime_data.items():
            if is_metadata_key(job_id):  # Skip metadata
                continue

            status = job_data.get("status")
            queue_id = job_data.get("queue_id")

            # Cancel jobs that are running, submitted, or pending (queued)
            if (
                status
                in (
                    JobStatus.RUNNING.value,
                    JobStatus.SUBMITTED.value,
                    JobStatus.PENDING.value,
                )
                and queue_id
            ):
                try:
                    result = queue_handler.cancel({"queue_id": queue_id})
                    if result.get("success"):
                        log.log.info(
                            f"Cancelled job {job_id} (queue_id: {queue_id})"
                        )
                        job_data["status"] = JobStatus.CANCELLED.value
                        cancelled_count += 1
                    else:
                        log.log.warning(
                            f"Failed to cancel job {job_id} (queue_id: {queue_id})"
                        )
                except Exception as e:
                    log.log.debug(f"Error cancelling job {job_id}: {e}")

        # Write back updated statuses if any jobs were cancelled
        if cancelled_count > 0:
            with open(runtime_yaml, "wt") as f:
                yaml.dump(
                    runtime_data, f, default_flow_style=False, sort_keys=False
                )
            log.log.info(
                f"Successfully cancelled {cancelled_count} job(s) and marked as 'cancelled'"
            )

    except Exception as e:
        log.log.error(f"Error cancelling running jobs: {e}")


def _apply_force_mode(
    runtime_yaml: str, force_errors: bool, force_all: bool, log: Any
) -> None:
    """Apply force mode by resetting job statuses.

    Args:
        runtime_yaml: Path to pipeline_runtime.yaml
        force_errors: Reset failed and cancelled jobs to pending
        force_all: Reset all jobs to pending
        log: Logger instance
    """
    try:
        runtime_data = read_pipeline_runtime(runtime_yaml)
        modified = 0
        for job_id, job_data in runtime_data.items():
            if is_metadata_key(job_id):
                continue

            status = job_data.get("status")
            if status == JobStatus.CANCELLED.value:
                _reset_to_pending(job_data)
                modified += 1

            if force_all:
                _reset_to_pending(job_data)
                modified += 1
            elif force_errors and status == JobStatus.FAILED.value:
                _reset_to_pending(job_data)
                modified += 1

        if modified > 0:
            # Write back to file
            with open(runtime_yaml, "wt") as f:
                yaml.dump(
                    runtime_data, f, default_flow_style=False, sort_keys=False
                )
            log.log.info(f"Reset {modified} job(s) to pending status")

    except Exception as e:
        log.log.error(f"Failed to apply force mode: {e}")


def add_parser(
    subparsers: _SubParsersAction, module_name: str
) -> ArgumentParser:
    """Add resume command parser."""
    # Create empty parser - arguments are added in resume_args()
    # This prevents parent parse_known_args() from consuming our arguments
    return subparsers.add_parser(
        module_name,
        help="Resume a previous pipeline run",
        description="Resume pipeline execution from runtime YAML with environment restoration",
        add_help=False,
    )


def resume_args(
    parser: ArgumentParser, argv: list, profile: str
) -> Optional[Any]:
    """Process resume command arguments.

    Args:
        parser: Command parser
        argv: Command line arguments
        profile: Profile name (not used for resume, kept for API compatibility)

    Returns:
        None if resume executed successfully, parser namespace otherwise
    """
    # Add arguments to parser (done here to prevent parent from consuming them)
    parser.add_argument(
        "runtime_yaml", type=str, help="Path to pipeline_runtime.yaml file"
    )

    parser.add_argument(
        "--queue",
        dest="queue",
        type=str,
        default=None,
        help="Override queue system (default: use original from metadata)",
    )

    parser.add_argument(
        "--status",
        dest="status",
        action="store_true",
        help="Print pipeline status and exit (no execution)",
    )

    parser.add_argument(
        "--force-errors",
        dest="force_errors",
        action="store_true",
        help="Re-run failed jobs",
    )

    parser.add_argument(
        "--force-all",
        dest="force_all",
        action="store_true",
        help="Re-run all jobs regardless of status",
    )

    parser.add_argument(
        "--sync",
        dest="sync",
        action="store_true",
        help=(
            "Deprecated and accepted as a no-op: reconciling with the queue "
            "without cancelling anything is now the default."
        ),
    )

    parser.add_argument(
        "--cancel-running",
        dest="cancel_running",
        action="store_true",
        help=(
            "Cancel every running and submitted job before resuming. This was "
            "the old default. It destroys in-flight work, so it is now opt-in."
        ),
    )

    parser.add_argument(
        "--force-takeover",
        dest="force_takeover",
        action="store_true",
        help=(
            "Drive this run even though another coordinator holds its lock. "
            "Only use it when that coordinator is definitely gone."
        ),
    )

    # Parse arguments
    args = parser.parse_args(argv)

    # Restore environment FIRST (before importing queue modules)
    try:
        _restore_environment_from_yaml(args.runtime_yaml)
    except Exception as e:
        print(f"Error restoring environment: {e}", file=sys.stderr)
        sys.exit(1)

    # Create logger now — env is restored, log dir is known from the YAML path
    log_name = os.path.basename(os.path.dirname(args.runtime_yaml))
    log_dir = os.path.dirname(os.path.dirname(args.runtime_yaml))
    log = PypeLogger(log_name, log_dir, create_minimal_profile("resume"))

    # Handle status-only mode
    if args.status:
        _print_pipeline_status(args.runtime_yaml, log)
        return None

    if args.sync:
        log.log.warning(
            "--sync is deprecated: reconciling without cancelling is the default"
        )

    if args.force_takeover:
        os.environ[FORCE_TAKEOVER_ENV] = "1"

    # Execute resume
    try:
        success = _execute_resume(
            args.runtime_yaml,
            args.queue,
            log,
            force_errors=args.force_errors,
            force_all=args.force_all,
            cancel_running=args.cancel_running,
        )
    except KeyboardInterrupt:
        log.log.info("Shutdown requested (Ctrl+C)")
        sys.exit(0)

    if not success:
        sys.exit(1)

    return None


def resume(subparsers, module_name, argv, profile):
    """Resume command entry point.

    Args:
        subparsers: Parent parser's subparsers
        module_name: Name of this module
        argv: Command line arguments
        profile: Profile name

    Returns:
        Result of resume_args()
    """
    args = resume_args(add_parser(subparsers, module_name), argv, profile)
    return args
