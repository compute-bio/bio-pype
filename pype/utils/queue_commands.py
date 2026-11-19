"""Abstract base class for queue-specific command handlers.

This module defines the QueueCommandHandler interface that all queue
implementations must follow. Each queue system (parallel, SLURM, PBS, etc.)
provides its own handler subclass.

Queue implementations are discovered via PYPE_MODULES environment variable,
which points to a folder containing queue modules in <PYPE_MODULES>/queues/.

Each queue module is self-contained:
- Defines its own QueueCommandHandler subclass
- Implements BaseQueue orchestration
- Provides get_handler() function for handler instantiation

Example:
    # In pype/pype_modules/queues/parallel.py
    class ParallelCommandHandler(QueueCommandHandler):
        def submit_job(self, command, requirements):
            # Implementation
            pass

    # Resume or monitoring code imports from active PYPE_MODULES
    from queues.parallel import ParallelCommandHandler
    handler = ParallelCommandHandler(max_cpus=4, max_mem=8gb)
    handler.cancel_job(queue_id)
"""

import json
import os
import re
import shlex
from abc import ABC, abstractmethod
from graphlib import TopologicalSorter
from pathlib import Path
from typing import Any, Optional, Union

from pype.utils.logs import QueueLogDir
from pype.utils.runlock import default_host_info
from pype.utils.runtime import Runtime, _archive_job_attempt

# Statuses that mean a dependency will eventually complete. "failed"/"cancelled"
# are the only ones that block a dependent from ever running; a job reset under
# such a parent would sit pending forever ("BLOCKED JOBS DETECTED"). Anything
# else is fine to wait on: each queue's _get_ready_jobs_queue_specific decides
# when a pending job actually goes out (SLURM/PBS/LSF once parents have a
# queue_id, coordinator-scheduled queues once parents complete).
_WILL_COMPLETE = {"completed", "pending", "submitted", "running"}


def api_command(_method=None, *, needs_run_lock: bool = False):
    """Mark a handler method as callable through the compute.bio API.

    needs_run_lock marks a command that acts on the run rather than just reading
    it. The listener daemon takes the coordinator lock before executing those,
    so it can never act on a run some coordinator is still driving. Read-only
    commands skip the lock: Runtime serves them from an in-memory snapshot and
    flush() is atomic, so a reader sees the old file or the new one, never a
    torn one.

    execute_command dispatches only to methods carrying this marker. Without it
    the command_type field of an API message reaches *any* handler attribute,
    including internals that take a single argument and hand it to subprocess
    (e.g. _submit_to_slurm, _submit_to_lsf) — a dict is a valid argv sequence,
    so that is arbitrary command execution on the worker.

    Queue modules loaded from PYPE_MODULES expose their own commands by
    decorating them the same way; the method name still has to match
    command_type exactly.
    """

    def decorate(method):
        method._pype_api_command = True
        method._pype_needs_run_lock = needs_run_lock
        return method

    return decorate(_method) if _method is not None else decorate


def command_needs_run_lock(
    handler: "QueueCommandHandler", cmd: dict[str, Any]
) -> bool:
    """True if this command acts on the run and must hold the coordinator lock."""
    cmd_type = cmd.get("type") or cmd.get("command_type", "")
    method = (
        getattr(handler, cmd_type, None) if isinstance(cmd_type, str) else None
    )
    return bool(getattr(method, "_pype_needs_run_lock", False))


def parse_command_data(
    cmd: dict[str, Any],
    runtime_file: Optional[Union[str, Path]] = None,
) -> dict[str, Any]:
    """Parse API command and return data dict for handler.

    Simply parses the JSON message field and adds runtime context.
    No field-specific extraction - handlers receive all data from API.

    Args:
        cmd: Command dict from API with 'message' field containing JSON string
        runtime_file: Path to pipeline_runtime.yaml (added to result)

    Returns:
        Dict containing all fields from the parsed message plus runtime_file
    """
    cmd_message = cmd.get("message", "{}")
    try:
        data = (
            json.loads(cmd_message)
            if isinstance(cmd_message, str)
            else cmd_message
        )
    except (json.JSONDecodeError, ValueError, TypeError):
        data = {}

    # Add runtime context
    data["runtime_file"] = str(runtime_file) if runtime_file else None
    data["_cmd"] = cmd  # Original command if needed

    return data


def execute_command(
    handler: "QueueCommandHandler",
    cmd: dict[str, Any],
    runtime_file: Optional[Union[str, Path]] = None,
) -> dict[str, Any]:
    """Execute an API command through the handler.

    Shared command execution logic used by both:
    - Listener daemon (pype.modules.compute_bio) for inactive workers
    - CommandWatcher (pype.utils.compute_bio_api) for active pipelines

    Dispatch is by name — handler method names must match API command_type
    exactly (e.g., "get_snippet_logs", "cancel") — but only methods marked with
    @api_command are reachable. The API is an untrusted input here: it is a
    remote party telling a process running as the pipeline owner what to do, so
    an unrestricted getattr() would expose every handler internal.

    Args:
        handler: QueueCommandHandler instance
        cmd: Command dict from API with 'command_type' and 'message' fields
        runtime_file: Path to pipeline_runtime.yaml

    Returns:
        Dict with execution result (always includes 'success' key)
    """
    cmd_type = cmd.get("type") or cmd.get("command_type", "unknown")
    data = parse_command_data(cmd, runtime_file)

    # isinstance guard: getattr() raises TypeError on a non-string name, and the
    # API controls this field entirely (JSON gives no guarantee it is a string).
    method = (
        getattr(handler, cmd_type, None) if isinstance(cmd_type, str) else None
    )
    if method is None or not getattr(method, "_pype_api_command", False):
        return {"success": False, "error": f"Unknown command: {cmd_type}"}

    try:
        return method(data)
    except Exception as e:
        return {"success": False, "error": str(e)}


def _update_command_requirements(command: str, new_resources: dict) -> str:
    """Merge new_resources into PYPE_SNIPPET_REQUIREMENTS in the command string.

    PYPE_SNIPPET_REQUIREMENTS is always written by shlex.quote(json.dumps(...)),
    which produces single-quoted JSON, so the regex is reliable.
    If the variable is absent (snippet had no requirements override at registration
    time), it is injected at the front of the command so the override takes effect.
    This rewrite is what makes an edited ncpu or mem reach the job: without it the
    snippet would keep using the requirements it was registered with.
    """
    pattern = r"PYPE_SNIPPET_REQUIREMENTS='([^']*)'"
    match = re.search(pattern, command)
    if not match:
        token = f"PYPE_SNIPPET_REQUIREMENTS={shlex.quote(json.dumps(new_resources))}"
        return f"{token} {command}"
    try:
        existing = json.loads(match.group(1))
    except (json.JSONDecodeError, TypeError):
        existing = {}
    existing.update(new_resources)
    token = f"PYPE_SNIPPET_REQUIREMENTS={shlex.quote(json.dumps(existing))}"
    # Callable replacement: re.sub expands backslash escapes (\1, \g<0>, \\) in a
    # *string* replacement, and the requirement values reaching this point can
    # contain backslashes, which would corrupt the JSON or inject a capture group.
    return re.sub(pattern, lambda _: token, command)


class QueueCommandHandler(ABC):
    """Abstract base for queue-specific operations.

    Subclasses implement queue-specific logic (SLURM, Torque, PBS, etc.).
    Generic operations (log handling) are provided here.

    All queue-specific logic is centralized in handler subclasses,
    making it easy to:
    - Add new queue systems
    - Use queue commands from other modules
    - Test queue-specific behavior in isolation
    """

    # Injected by BaseQueue.__init__ when the handler is attached to an execution loop.
    # Declared here so the linter knows the attribute exists and its type.
    runtime: "Runtime"

    # Environment variables through which this scheduler tells a running job its
    # own id. Set by the scheduler daemon, so they identify the *coordinator*
    # when the coordinator was itself submitted as a batch job (the common case
    # where compute on the login node is not allowed). Empty for queues that
    # run the coordinator locally. See pype.utils.runlock.
    JOB_ID_ENV_VARS: tuple[str, ...] = ()

    def coordinator_host_info(self) -> dict[str, Any]:
        """Fields identifying the host the coordinator runs on.

        The default is hostname and pid, which is the right answer for any
        queue whose coordinator runs on a machine the user can already name.
        Override in a queue that can do better in the terms its provider's
        console uses, such as a cloud instance id.

        An override need not call super(): the caller merges these defaults
        underneath whatever it returns (see pype.utils.runlock). Raising is
        tolerated there too, so an unreachable metadata endpoint costs the
        extra identity, not the run.
        """
        return default_host_info()

    # ===== SHARED UTILITIES =====

    @staticmethod
    def extract_log_path(command: str) -> Optional[str]:
        """Return the --log directory from a snippet command string, or None.

        Works whether the command is a plain pype invocation or wrapped inside
        an overlay sh -c '...' — the regex searches the full string.
        """
        m = re.search(r"--log\s+(\S+)", command)
        return m.group(1) if m else None

    def apply_runtime_change(self, change) -> dict[str, Any]:
        """Apply a mutation to pipeline_runtime.yaml and report the outcome.

        This default is the *standalone* path, used by the listener daemon,
        which has no execution loop and holds the coordinator lock for the
        duration of the command: it applies the change and persists it here.

        When a handler is attached to a running coordinator, BaseQueue replaces
        this with a version that hands the change to the main loop instead, so
        that exactly one thread ever mutates the runtime. Handlers are written
        against this seam and do not know which mode they are in; what they must
        never do is touch runtime._data themselves.

        Args:
            change: callable taking the live runtime dict, returning a result
                dict. It runs under the runtime lock, so it must be quick and
                must re-check anything it validated against an earlier snapshot.
        """
        result = self.runtime.apply(change)
        self.runtime.flush()
        return result

    # ===== API INPUT VALIDATION =====
    # Identifiers arriving from the API name things on this machine, so each one
    # is resolved against the pipeline's own runtime state before it is used.
    # Without this a caller can, for instance, cancel queue jobs that belong to
    # the user but not to this pipeline.

    @staticmethod
    def _validated_run_id(run_id: Any, runtime_data: dict[str, Any]) -> str:
        """Return run_id if it names a job in this pipeline, else raise ValueError.

        Rejects the ``__pipeline_metadata__`` / ``__pipeline_environment__``
        sections, which are dicts and would otherwise accept job mutations.
        """
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("Missing run_id")
        if Runtime.is_metadata_key(run_id) or run_id not in runtime_data:
            raise ValueError(f"Job '{run_id}' not found")
        if not isinstance(runtime_data[run_id], dict):
            raise ValueError(f"Job '{run_id}' is not a job entry")
        return run_id

    @staticmethod
    def _validated_queue_id(queue_id: Any, runtime_data: dict[str, Any]) -> str:
        """Return queue_id if this pipeline owns it, else raise ValueError.

        The queue id is passed to scancel/bkill, which act on any job of this
        user, so it is only honoured when some job entry claims it.
        """
        if not isinstance(queue_id, (str, int)) or queue_id == "":
            raise ValueError("Invalid queue_id")
        owned = {
            job.get("queue_id")
            for key, job in runtime_data.items()
            if not Runtime.is_metadata_key(key)
            and isinstance(job, dict)
            and job.get("queue_id")
        }
        if queue_id not in owned:
            raise ValueError(
                f"Queue job '{queue_id}' does not belong to this pipeline"
            )
        return queue_id

    @staticmethod
    def current_attempt(job: dict[str, Any]) -> int:
        """Which run of this job is the current one, counting from 1.

        ``_archive_job_attempt`` files each finished run under
        ``previous_attempts`` and only does so for a job that was actually
        submitted, so the count reflects real executions.
        """
        return len(job.get("previous_attempts", []) or []) + 1

    @classmethod
    def _validated_attempt(cls, attempt: Any, job: dict[str, Any]) -> None:
        """Refuse a command aimed at an iteration of the job that has moved on.

        Optional: a caller that sends no ``attempt`` gets the old behaviour, so
        an older UI keeps working.

        Without it a resubmit issued against attempt 3, arriving after the
        coordinator already started attempt 4, resubmits the job a second time.
        A job entry holds one ``queue_id``, so the newer submission overwrites
        the older one and the first job keeps running with nothing tracking it.
        """
        if attempt is None:
            return
        if isinstance(attempt, bool) or not isinstance(attempt, int):
            raise ValueError(f"Invalid attempt: {attempt!r}")
        current = cls.current_attempt(job)
        if attempt != current:
            raise ValueError(
                f"This command was issued for attempt {attempt}, but the job is "
                f"now on attempt {current}. Nothing was changed; reissue it "
                "against the current attempt."
            )

    @staticmethod
    def _validated_resources(resources: Any) -> dict[str, Any]:
        """Return resources if it is a flat scalar mapping, else raise ValueError.

        These values are serialised into PYPE_SNIPPET_REQUIREMENTS on the job's
        command line and into queue submission flags, so nested structures are
        refused rather than silently stringified.
        """
        if not isinstance(resources, dict) or not resources:
            raise ValueError("Missing or invalid resources dict")
        for key, value in resources.items():
            if not isinstance(key, str) or not re.fullmatch(
                r"[A-Za-z0-9_.-]+", key
            ):
                raise ValueError(f"Invalid resource key: {key!r}")
            if not isinstance(value, (str, int, float, bool)):
                raise ValueError(
                    f"Invalid value for resource '{key}': must be scalar"
                )
        return resources

    # ===== ABSTRACT METHODS - Queue-Specific Operations =====
    # Subclasses MUST implement these methods

    @abstractmethod
    def submit_job(
        self,
        command: str,
        requirements: dict[str, Any],
        run_id: Optional[str] = None,
        queue_deps: Optional[list] = None,
    ) -> Optional[str]:
        """Submit a job to the queue system.

        Args:
            command: Full command to execute (already wrapped/prepared)
            requirements: Resource requirements dict with keys:
                - ncpu: Number of CPUs (int)
                - mem: Memory requirement (str, e.g., "8gb")
                - time: Time limit (str, e.g., "02:00:00" or "1-12:00:00")
                - Other queue-specific keys (partition, account, etc.)
            run_id: Pipeline run ID (used as job identifier for tracking)
            queue_deps: Optional list of native queue job IDs to depend on
                (e.g., SLURM afterok dependencies, PBS -W depend= targets)

        Returns:
            Queue-specific job ID (e.g., SLURM job number, process ID)
            or None if submission failed

        Raises:
            Should NOT raise exceptions - log errors and return None
        """

    @abstractmethod
    def check_job_status(self, queue_id: str) -> tuple[str, Optional[str]]:
        """Check the status of a submitted job.

        Args:
            queue_id: Queue-specific job identifier

        Returns:
            Tuple of (status, reason) where:
            - status: One of 'running', 'pending', 'completed', 'failed', 'unknown'
            - reason: Optional explanation (e.g., "Exit code: 1", "Dependency pending")

        Notes:
            - Should handle both active and completed jobs
            - Return 'completed' for successfully finished jobs
            - Return 'failed' for jobs that exited with error or were killed
            - Return 'running' for active jobs
            - Return 'pending' for queued but not started jobs
            - Return 'unknown' if status cannot be determined
        """

    @abstractmethod
    def _cancel_job_impl(self, queue_id: str) -> bool:
        """Cancel a single job (queue-specific implementation).

        Args:
            queue_id: Queue-specific job identifier

        Returns:
            True if cancellation was successful, False otherwise

        Notes:
            - Should handle already-completed jobs gracefully
            - Should NOT raise exceptions
            - Called by cancel_job() API handler
        """

    @abstractmethod
    def get_queue_load(self) -> int:
        """Get current number of jobs in the queue.

        Returns:
            Number of jobs currently queued/running for this user
            Returns large number if query fails (fail-safe for quotas)

        Notes:
            - Used for quota enforcement and throttling decisions
            - Should include only jobs for this user/account
        """

    def get_all_job_states(
        self, queue_ids: list[str]
    ) -> dict[str, tuple[str, Optional[str]]]:
        """Bulk-query the queue for the current state of the given job IDs.

        Returns a dict mapping queue_id → (pype_status, reason). Jobs not found
        in the queue are absent from the result (caller should treat as unknown).

        Default returns {} (queue does not support bulk state queries). Override
        in queue-specific handlers that have an efficient bulk API (e.g. Slurm
        sacct + squeue).
        """
        return {}

    def cancel_jobs(self, queue_ids: list) -> bool:
        """Cancel multiple jobs (default: calls _cancel_job_impl for each).

        Override this for batch operations (e.g., scancel job1 job2 job3).

        Args:
            queue_ids: List of queue-specific job identifiers

        Returns:
            True if all cancellations succeeded, False if any failed
        """
        success = True
        for queue_id in queue_ids:
            if not self._cancel_job_impl(queue_id):
                success = False
        return success

    # ===== CONCRETE METHODS - Queue-Naive Operations =====
    # Generic implementations that don't need to be overridden

    def _fetch_remote_logs(
        self,
        task_id: str,
        job_data: dict[str, Any],
        log_path: str,
        log_lines: Optional[int] = None,
    ) -> Optional[str]:
        """Return a running job's log from wherever it is being written, or None.

        Default: nothing to do.  Every scheduler-backed queue writes stdout and
        stderr to storage the coordinator shares, so the local file already is
        the live view.  Override where the job runs on a machine of its own.

        `log_path` is the same absolute path on both sides, so an override
        usually needs only a way to reach the host.
        """
        return None

    def _read_snippet_logs(
        self,
        runtime_file: str,
        task_id: str,
        log_type: str,
        log_lines: Optional[int] = 500,
        attempt: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """Read logs for a snippet run from filesystem.

        Internal method called by get_snippet_logs() API handler.

        Args:
            runtime_file: Path to pipeline_runtime.yaml
            task_id: ID of the snippet run to get logs for
            log_lines: Optional limit on number of lines to return
            attempt: Which run of the job to read, counting from 1. Omitted
                     means the current one, which is what an older UI sends.

        Returns:
            Dict with stdout and stderr content, or None if not found
        """
        try:
            runtime_data = self.runtime.read()

            if task_id not in runtime_data:
                return None

            job_data = runtime_data[task_id]

            # from_command rather than a third hand-rolled split-and-index of
            # the same '--log' argument. logs.py owns the hierarchy; this only
            # consumes it.
            qlog = QueueLogDir.from_command(job_data.get("command", "") or "")
            if qlog is None:
                return {
                    "logs": "",
                    "status": "not_found",
                    "lines": 0,
                    "file_size": 0,
                    "message": "No --log path in command",
                }
            log_dir = qlog.path

            if not Path(log_dir).exists():
                return None

            if log_type not in ["stdout", "stderr"]:
                return None
            if attempt is not None and attempt != self.current_attempt(
                job_data
            ):
                # An earlier attempt, kept by _archive_job_attempt when the job
                # was resubmitted. Absent for a run from before rotation
                # existed, or one that produced no output on that attempt.
                std_log_file = Path(qlog.attempt_stream(log_type, attempt))
                if not std_log_file.is_file():
                    return {
                        "logs": "",
                        "status": "not_found",
                        "lines": 0,
                        "file_size": 0,
                        "message": (
                            f"No {log_type} kept for attempt {attempt}"
                        ),
                    }
            else:
                std_log_file = Path(
                    qlog.stdout if log_type == "stdout" else qlog.stderr
                )
            std_log_content = ""

            if std_log_file.exists():
                with open(std_log_file, "r") as f:
                    lines = f.readlines()
                    if log_lines:
                        lines = lines[-log_lines:]
                    std_log_content = "".join(lines)
            else:
                # Nothing locally.  On a queue whose jobs run on a machine of
                # their own, the file exists only there until the job ends and
                # its logs are collected, so a running job would otherwise be
                # uninspectable for its whole life. Fetching on demand beats
                # streaming continuously: this runs on the command thread, not
                # the main loop, and only when somebody actually asks.
                remote = self._fetch_remote_logs(
                    task_id, job_data, str(std_log_file), log_lines
                )
                if remote is not None:
                    std_log_content = remote

            if std_log_content == "":
                std_log_content = "<no content>"

            return {
                "content": std_log_content,
                "timestamp": str(Path(log_dir).stat().st_mtime),
            }

        except Exception as e:
            # Log error but don't raise - fail gracefully
            return None

    @api_command
    def push_progress(self, data: dict[str, Any]) -> dict[str, Any]:
        """Trigger an immediate progress push to the API - API command handler.

        Method name matches API command_type "push_progress".

        The actual push is performed by ProgressWatcher (not this handler).
        Returning success signals CommandWatcher to set force_push_event on the
        ProgressWatcher, which fires the push within 1 second.

        Older pype versions without this method return "Unknown command" via the
        standard execute_command dispatch — no special handling needed.

        API call:
            {"type": "push_progress", "message": "{}"}

        Returns:
            {"success": True} always — signalling is best-effort
        """
        return {"success": True}

    @api_command
    def stop_following_logs(self, data: dict[str, Any]) -> dict[str, Any]:
        """Stop following logs for a snippet - API command handler.

        Method name matches API command_type "stop_following_logs".

        Args:
            data: Should contain:
                - task_id: ID of the snippet run to stop following

        Returns:
            Dict with success status
        """
        # Default: no active log following to stop - always succeeds
        return {"success": True}

    # ===== API Command Handlers =====
    # Method names match API command_type exactly, and every one of them must
    # carry @api_command to be reachable from the API at all.

    @api_command
    def get_snippet_logs(self, data: dict[str, Any]) -> dict[str, Any]:
        """Get logs for a snippet/task - API command handler.

        Method name matches API command_type "get_snippet_logs".

        Args:
            data: Should contain (from API message):
                - runtime_file: Path to pipeline_runtime.yaml (added by parse_command_data)
                - task_id: Job identifier
                - log_type: "stdout" or "stderr" (default: "stderr")
                - log_lines or tail_lines (optional): Number of lines to return
                - attempt (optional): Which run of the job to read, counting
                  from 1. Omitted means the current one. Unlike the
                  state-changing commands, an attempt that is not the current
                  one is the *point* here rather than a stale request, so this
                  does not go through _validated_attempt.

        Returns:
            Dict with log content or error
        """
        runtime_file = data.get("runtime_file")
        task_id = data.get("task_id")
        log_type = data.get("log_type", "stderr")
        log_lines = data.get("log_lines") or data.get("tail_lines")
        attempt = data.get("attempt")
        if attempt is not None and (
            isinstance(attempt, bool) or not isinstance(attempt, int)
        ):
            return {"success": False, "error": f"Invalid attempt: {attempt!r}"}

        if not runtime_file or not task_id:
            return {
                "success": False,
                "error": "Missing runtime_file or task_id",
            }

        try:
            task_id = self._validated_run_id(task_id, self.runtime.read())
        except ValueError as e:
            return {"success": False, "error": str(e)}

        if log_type not in ("stdout", "stderr"):
            return {
                "success": False,
                "error": f"Invalid log_type: {log_type!r}",
            }

        result = self._read_snippet_logs(
            runtime_file, task_id, log_type, log_lines, attempt=attempt
        )
        if result:
            payload = {
                "success": True,
                "logs": result.get("content", ""),
                "log_type": log_type,
                "timestamp": result.get("timestamp"),
            }
            # _read_snippet_logs explains an empty answer here (no --log in the
            # command, nothing kept for that attempt). The caller used to drop
            # it, leaving the UI unable to tell "empty" from "not there".
            if result.get("message"):
                payload["message"] = result["message"]
            return payload
        else:
            return {"success": False, "error": "Logs not found"}

    @api_command(needs_run_lock=True)
    def cancel(self, data: dict[str, Any]) -> dict[str, Any]:
        """Cancel a running job - API command handler.

        Method name matches API command_type "cancel".

        Args:
            data: Should contain:
                - queue_id: Queue-specific job identifier
                OR
                - runtime_file: Path to pipeline_runtime.yaml (to cancel all jobs)

        Returns:
            Dict with cancellation success status
        """
        queue_id = data.get("queue_id")
        runtime_file = data.get("runtime_file")
        runtime_data = self.runtime.read()

        # If queue_id provided, cancel single job
        if queue_id:
            try:
                queue_id = self._validated_queue_id(queue_id, runtime_data)
                # run_id is optional; without it fall back to the job claiming
                # this queue_id, which _validated_queue_id just confirmed exists.
                target = runtime_data.get(data.get("run_id")) or next(
                    job
                    for key, job in runtime_data.items()
                    if not Runtime.is_metadata_key(key)
                    and isinstance(job, dict)
                    and job.get("queue_id") == queue_id
                )
                self._validated_attempt(data.get("attempt"), target)
                success = self._cancel_job_impl(queue_id)
                return {
                    "success": success,
                    "queue_id": queue_id,
                    "message": (
                        "Job cancelled" if success else "Cancellation failed"
                    ),
                }
            except Exception as e:
                return {"success": False, "queue_id": queue_id, "error": str(e)}

        # No specific queue_id — cancel all running/submitted jobs in pipeline
        try:
            queue_ids_to_cancel = []
            cancelled_jobs = []

            for run_id, job_data in runtime_data.items():
                if Runtime.is_metadata_key(run_id) or not isinstance(
                    job_data, dict
                ):
                    continue
                status = job_data.get("status", "")
                job_queue_id = job_data.get("queue_id")
                if status in ("running", "submitted") and job_queue_id:
                    queue_ids_to_cancel.append(job_queue_id)
                    cancelled_jobs.append(
                        {
                            "run_id": run_id,
                            "queue_id": job_queue_id,
                            "name": job_data.get("name", run_id[:12]),
                        }
                    )

            if not queue_ids_to_cancel:
                return {
                    "success": True,
                    "message": "No running jobs to cancel",
                    "cancelled_count": 0,
                }

            success = self.cancel_jobs(queue_ids_to_cancel)
            return {
                "success": success,
                "message": f"Cancelled {len(queue_ids_to_cancel)} job(s)",
                "cancelled_count": len(queue_ids_to_cancel),
                "cancelled_jobs": cancelled_jobs,
            }

        except Exception as e:
            return {
                "success": False,
                "error": f"Failed to cancel pipeline: {e}",
            }

    @api_command(needs_run_lock=True)
    def resubmit_job(self, data: dict[str, Any]) -> dict[str, Any]:
        """Resubmit a failed/cancelled job, optionally with new resource requirements.

        Method name matches API command_type "resubmit_job".

        Atomically: validates, optionally edits requirements, cancels any
        submitted/running transitive dependents in the queue system, then
        resets the target job and all cancelled/failed dependents to 'pending'.
        The running pipeline loop picks them up on the next poll.

        API call (message field is a JSON string):

            # resubmit only
            {"type": "resubmit_job", "message": '{"run_id": "9QAPF5ACGM"}'}

            # resubmit with bumped memory and time
            {"type": "resubmit_job", "message": '{"run_id": "9QAPF5ACGM", "resources": {"mem": "32G", "time": "4h"}}'}

        runtime_file is injected by CommandWatcher and must not be included in
        the message. run_id is the top-level key in pipeline_runtime.yaml — the
        10-character alphanumeric UID (e.g. "9QAPF5ACGM"), not the step name.

        Args:
            data: Should contain:
                - runtime_file: Path to pipeline_runtime.yaml (injected by CommandWatcher)
                - run_id: top-level key of the job in pipeline_runtime.yaml
                - resources: optional dict of requirement overrides,
                  e.g. {"mem": "32G", "time": "4h", "ncpu": 8}

        Bulk form, resubmitting every failed/cancelled job of the run:

            {"type": "resubmit_job", "message": '{"all_failed": true}'}

        Returns:
            Dict with success status and reset_dependents count
        """
        if data.get("all_failed") is True:
            return self._resubmit_all_failed()

        run_id = data.get("run_id")
        resources = data.get("resources")

        # Phase 1: validate and map dependents (shared-lock read)
        runtime_data = self.runtime.read()

        try:
            run_id = self._validated_run_id(run_id, runtime_data)
            self._validated_attempt(data.get("attempt"), runtime_data[run_id])
            if resources is not None:
                resources = self._validated_resources(resources)
        except ValueError as e:
            return {"success": False, "error": str(e)}

        job = runtime_data[run_id]
        status = job.get("status", "")
        if status not in ("failed", "cancelled"):
            return {
                "success": False,
                "error": f"Job '{run_id}' has status '{status}'; expected failed or cancelled",
            }

        for dep_id in job.get("dependencies", []):
            dep_status = runtime_data.get(dep_id, {}).get("status", "unknown")
            if dep_status not in _WILL_COMPLETE:
                return {
                    "success": False,
                    "error": (
                        f"Dependency '{dep_id}' is {dep_status}; "
                        "resubmit it first"
                    ),
                }

        # Build reverse dependency graph, BFS to find resettable transitive dependents.
        # A dependent is only eligible for reset if ALL its direct deps are either
        # completed or already in the reset set — prevents resetting jobs whose other
        # upstream dependencies are still cancelled/failed.
        reverse_deps: dict[str, list[str]] = {}
        for rid, jdata in runtime_data.items():
            if Runtime.is_metadata_key(rid) or not isinstance(jdata, dict):
                continue
            for dep_id in jdata.get("dependencies", []):
                reverse_deps.setdefault(dep_id, []).append(rid)

        reset_set: set = {run_id}
        frontier = [run_id]
        processed: set = set()
        dependent_ids: list[str] = []
        while frontier:
            current = frontier.pop(0)
            if current in processed:
                continue
            processed.add(current)
            for dep_run_id in reverse_deps.get(current, []):
                if dep_run_id in reset_set:
                    continue
                dep_job = runtime_data.get(dep_run_id, {})
                all_deps_ok = all(
                    runtime_data.get(d, {}).get("status") in _WILL_COMPLETE
                    or d in reset_set
                    for d in dep_job.get("dependencies", [])
                )
                if all_deps_ok:
                    dependent_ids.append(dep_run_id)
                    reset_set.add(dep_run_id)
                    frontier.append(dep_run_id)

        # Phase 2: cancel submitted/running dependents in queue system (outside lock)
        to_cancel_in_queue = [
            runtime_data[d]["queue_id"]
            for d in dependent_ids
            if runtime_data.get(d, {}).get("status") in ("submitted", "running")
            and runtime_data.get(d, {}).get("queue_id")
        ]
        if to_cancel_in_queue:
            self.cancel_jobs(to_cancel_in_queue)

        # Phase 3: hand the whole mutation over as one unit. Everything above ran
        # against a snapshot on the CommandWatcher thread, so the target's status
        # is re-checked here, under the lock, against live state.
        def _do_reset(data: dict) -> dict[str, Any]:
            target = data.get(run_id)
            if not isinstance(target, dict):
                return {
                    "success": False,
                    "error": f"Job '{run_id}' no longer exists",
                }
            if target.get("status") not in ("failed", "cancelled"):
                return {
                    "success": False,
                    "error": (
                        f"Job '{run_id}' changed to '{target.get('status')}' while the "
                        "resubmission was being applied; nothing was reset"
                    ),
                }
            if resources:
                target.setdefault("requirements", {}).update(resources)
                if "command" in target:
                    target["command"] = _update_command_requirements(
                        target["command"], resources
                    )
            _archive_job_attempt(target)
            target["status"] = "pending"
            data[run_id] = target

            reset_deps: list[str] = []
            for dep_run_id in dependent_ids:
                dep = data.get(dep_run_id, {})
                if dep.get("status") in (
                    "cancelled",
                    "failed",
                    "submitted",
                    "running",
                ):
                    _archive_job_attempt(dep)
                    dep["status"] = "pending"
                    data[dep_run_id] = dep
                    reset_deps.append(dep_run_id)

            msg = f"Job '{run_id}' reset to pending"
            if reset_deps:
                msg += f"; {len(reset_deps)} dependent(s) also reset"
            return {
                "success": True,
                "message": msg,
                "reset_dependents": len(reset_deps),
                # Every job now pending, so the UI can show it without waiting
                # for the next progress push.
                "reset": [run_id, *reset_deps],
            }

        return self.apply_runtime_change(_do_reset)

    def _resubmit_all_failed(self) -> dict[str, Any]:
        """Resubmit every failed/cancelled job, one at a time, parents first.

        Each job goes through the ordinary single-job resubmit_job, so the
        validation, the dependent reset and the single-writer hand-off are the
        same code. Live state is re-read before every job: an earlier job's
        reset has usually already taken its descendants back to pending, and
        those are skipped rather than reported as errors.
        """
        snapshot = self.runtime.read()
        jobs = {
            rid: job
            for rid, job in snapshot.items()
            if not Runtime.is_metadata_key(rid) and isinstance(job, dict)
        }
        order = TopologicalSorter(
            {rid: job.get("dependencies", []) for rid, job in jobs.items()}
        ).static_order()

        resubmitted: list[str] = []
        reset: list[str] = []
        errors: dict[str, str] = {}
        for rid in order:
            if self.runtime.read().get(rid, {}).get("status") not in (
                "failed",
                "cancelled",
            ):
                continue
            result = self.resubmit_job({"run_id": rid})
            if result.get("success"):
                resubmitted.append(rid)
                reset.extend(result.get("reset", [rid]))
            else:
                errors[rid] = result.get("error", "unknown error")

        if not resubmitted and not errors:
            message = "Nothing to resubmit"
        else:
            message = f"Resubmitted {len(resubmitted)} job(s)"
            if len(reset) > len(resubmitted):
                message += f", {len(reset) - len(resubmitted)} downstream also reset"
            if errors:
                message += f"; {len(errors)} could not be resubmitted"
        result = {
            "success": not errors,
            "message": message,
            "resubmitted": resubmitted,
            "reset": reset,
            "errors": errors,
        }
        if errors:
            # compute.bio shows "error" when a command fails.
            result["error"] = message + ": " + "; ".join(
                f"{rid}: {msg}" for rid, msg in errors.items()
            )
        return result

    @api_command(needs_run_lock=True)
    def edit_job_resources(self, data: dict[str, Any]) -> dict[str, Any]:
        """Update resource requirements for a job without resubmitting.

        Method name matches API command_type "edit_job_resources".

        Safe to call on a currently-running job to pre-stage resource changes
        for the next attempt. Does not affect job status. Use resubmit_job
        (with resources) for an atomic edit+resubmit.

        API call (message field is a JSON string):

            {"type": "edit_job_resources", "message": '{"run_id": "9QAPF5ACGM", "resources": {"mem": "64G", "ncpu": 16}}'}

        runtime_file is injected by CommandWatcher and must not be included in
        the message. run_id is the top-level key in pipeline_runtime.yaml — the
        10-character alphanumeric UID, not the step name.

        Args:
            data: Should contain:
                - runtime_file: Path to pipeline_runtime.yaml (injected by CommandWatcher)
                - run_id: top-level key of the job in pipeline_runtime.yaml
                - resources: dict of requirement overrides,
                  e.g. {"mem": "32G", "time": "4h", "ncpu": 8}

        Returns:
            Dict with success status
        """
        run_id = data.get("run_id")
        resources = data.get("resources")

        runtime_data = self.runtime.read()
        try:
            run_id = self._validated_run_id(run_id, runtime_data)
            self._validated_attempt(data.get("attempt"), runtime_data[run_id])
            resources = self._validated_resources(resources)
        except ValueError as e:
            return {"success": False, "error": str(e)}

        def _do_edit(data: dict) -> dict[str, Any]:
            job = data.get(run_id)
            if not isinstance(job, dict):
                return {
                    "success": False,
                    "error": f"Job '{run_id}' no longer exists",
                }
            job.setdefault("requirements", {}).update(resources)
            if "command" in job:
                job["command"] = _update_command_requirements(
                    job["command"], resources
                )
            return {
                "success": True,
                "message": f"Resources updated for job '{run_id}'",
                "resources": resources,
            }

        return self.apply_runtime_change(_do_edit)
