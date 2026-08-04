"""Single-writer lock for a pipeline run.

Only one coordinator may drive a ``pipeline_runtime.yaml``. Two coordinators do
not interleave their writes: each ``Runtime`` loads the file once at start and
flushes its entire in-memory dict through ``os.replace`` every poll cycle, so
the second coordinator overwrites the first wholesale, and vice versa, until
the run's state is gone.

The lock records *who* holds it so a stale lock can be told from a live one:

1. A scheduler job id, when the coordinator itself was submitted as a batch job.
   This is the authoritative answer and the only one that works when the resume
   is attempted from a different host than the original coordinator.
2. Otherwise hostname and pid, which only answers on the original host.
3. Otherwise unknown, which refuses and points at the override flag.

Coordinator job ids are read from the scheduler's own environment variables,
declared per queue by ``QueueCommandHandler.JOB_ID_ENV_VARS``. They are set by
the scheduler daemon rather than by site configuration, but nothing here
depends on their presence: an absent job id degrades to case 2 or 3.

One process may take the same lock more than once. ``pype resume`` holds it
across its reconciliation and then hands off to the queue's ``execute()``,
which takes it again through ``BaseQueue._acquire_run_lock``. The second
acquisition is recognised as our own through an in-process registry of held
paths, never by comparing the pid recorded in the file: a recycled pid would
otherwise let an unrelated run look like a re-entrant one.
"""

import json
import os
import socket
from datetime import datetime
from typing import Any, Optional

from pype.exceptions import PipelineRunLockError

# Queue states that mean the holding coordinator is still around.
_LIVE_QUEUE_STATES = ("pending", "submitted", "running")

# The queue modules' execute(log) entry points take no arguments beyond the
# logger, and `pype resume` reaches them through get_module_method(), so the
# override travels the same way every other cross-module pype setting does.
FORCE_TAKEOVER_ENV = "PYPE_FORCE_TAKEOVER"

# Lock files this process holds. Consulted so a nested acquire() recognises
# itself instead of resolving its own lock as a live foreign holder.
_HELD_PATHS: set = set()


def force_takeover_requested() -> bool:
    """True when the caller asked to drive a run that already looks locked."""
    return os.environ.get(FORCE_TAKEOVER_ENV, "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def coordinator_job_id(handler: Any) -> Optional[str]:
    """Return this coordinator's own scheduler job id, or None.

    Returns None when the coordinator is not running as a batch job (login node
    or interactive run), or when the queue declares no job id variable.
    """
    for var in getattr(handler, "JOB_ID_ENV_VARS", ()) or ():
        value = os.environ.get(var)
        if value:
            return value.strip()
    return None


class CoordinatorLock:
    """Advisory lock proving a single coordinator drives one run directory."""

    def __init__(
        self,
        lock_file: str,
        handler: Any = None,
        log: Any = None,
        override_flag: str = "--force-takeover",
    ):
        self.lock_file = os.path.abspath(lock_file)
        self.handler = handler
        self.log = log
        self.override_flag = override_flag
        self.held = False
        # True when this instance is a nested acquire of a lock the process
        # already holds. Such an instance must not unlink the file on release.
        self.reentrant = False

    # ----- introspection -----

    def _log(self, level: str, message: str) -> None:
        """Log through the pype logger if one was given."""
        if self.log is not None:
            getattr(self.log.log, level)(message)

    def _read(self) -> Optional[dict[str, Any]]:
        try:
            with open(self.lock_file, "rt") as f:
                return json.load(f)
        except (OSError, ValueError) as e:
            self._log(
                "warning",
                f"Coordinator lock {self.lock_file} is unreadable ({e}); "
                "treating it as stale",
            )
            return None

    def _payload(self) -> dict[str, Any]:
        return {
            "hostname": socket.gethostname(),
            "pid": os.getpid(),
            "job_id": coordinator_job_id(self.handler),
            "acquired_at": datetime.now().isoformat(),
        }

    def _holder_state(self, info: dict[str, Any]) -> tuple[str, str]:
        """Resolve a lock holder to ('alive'|'dead'|'unknown', description)."""
        job_id = info.get("job_id")
        host = info.get("hostname", "unknown host")
        pid = info.get("pid")
        described = f"job {job_id}" if job_id else f"pid {pid} on {host}"

        # 1. Scheduler is authoritative and host-independent.
        if job_id and self.handler is not None:
            try:
                status = self.handler.check_job_status(str(job_id))[0]
            except Exception as e:
                self._log(
                    "warning",
                    f"Could not ask the queue about coordinator job {job_id} ({e}); "
                    "falling back to the hostname/pid check",
                )
                status = "unknown"
            if status in _LIVE_QUEUE_STATES:
                return "alive", described
            if status != "unknown":
                return "dead", described

        # 2. Same host: ask the OS. Note a recycled pid reads as alive, which
        #    refuses a legitimate takeover rather than allowing a harmful one.
        if host == socket.gethostname() and isinstance(pid, int):
            try:
                os.kill(pid, 0)
                return "alive", described
            except ProcessLookupError:
                return "dead", described
            except PermissionError:
                return "alive", described
            except OSError:
                return "unknown", described

        return "unknown", described

    # ----- lifecycle -----

    def acquire(self, force: bool = False) -> None:
        """Take the lock, or raise PipelineRunLockError.

        Args:
            force: Take the lock even when the current holder looks alive.

        Raises:
            PipelineRunLockError: another coordinator holds this run.
        """
        if self.lock_file in _HELD_PATHS:
            # We are already the single writer; a nested acquire is a no-op.
            self.held = True
            self.reentrant = True
            return

        if self._create():
            self.held = True
            return

        info = self._read()
        if info is None:
            # Unreadable or truncated lock: treat as stale, it carries no claim.
            state, described = "dead", "an unreadable lock"
        else:
            state, described = self._holder_state(info)

        if state == "alive" and not force:
            raise PipelineRunLockError(
                described, self.lock_file, self.override_flag, state="alive"
            )

        if state == "unknown" and not force:
            raise PipelineRunLockError(
                f"{described} (liveness could not be determined from this host)",
                self.lock_file,
                self.override_flag,
                state="unknown",
            )

        verb = "Overriding" if state == "alive" else "Clearing stale"
        self._log("warning", f"{verb} coordinator lock held by {described}")

        # Re-create rather than overwrite, so a coordinator that acquired the
        # lock in the gap since our failed create keeps it and we back off.
        try:
            os.unlink(self.lock_file)
        except OSError as e:
            self._log(
                "info",
                f"Could not remove the old coordinator lock ({e}); "
                "trying to take it anyway",
            )
        if not self._create():
            raise PipelineRunLockError(
                "another coordinator acquired this run concurrently",
                self.lock_file,
                self.override_flag,
                state="alive",
            )
        self.held = True

    def _create(self) -> bool:
        """Atomically create the lock file. False if it already exists."""
        try:
            fd = os.open(
                self.lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644
            )
        except FileExistsError:
            return False
        except OSError:
            # A run directory we cannot write to is not a run we can drive, but
            # that failure belongs to the caller, not to the lock.
            raise
        with os.fdopen(fd, "wt") as f:
            json.dump(self._payload(), f, indent=2)
        _HELD_PATHS.add(self.lock_file)
        return True

    def release(self) -> None:
        """Drop the lock if we hold it. Safe to call more than once."""
        if not self.held:
            return
        self.held = False
        if self.reentrant:
            # The outer holder is still driving this run; leave its file alone.
            self.reentrant = False
            return
        _HELD_PATHS.discard(self.lock_file)
        try:
            os.unlink(self.lock_file)
        except OSError as e:
            self._log("warning", f"Failed to remove coordinator lock: {e}")

    def __enter__(self) -> "CoordinatorLock":
        return self

    def __exit__(self, *exc_info) -> None:
        self.release()
