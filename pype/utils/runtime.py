"""Thread- and process-safe runtime state for pipeline execution.

Single source of truth: pipeline_runtime.yaml.
Locking strategy:
  - threading.Lock  — in-process safety (main loop vs CommandWatcher thread)
  - blocking fcntl.LOCK_EX — cross-process safety (e.g. accidental double-runner)
  - atomic os.replace via temp file — crash safety
"""

import fcntl
import json
import os
import sys
import threading
import time
from datetime import datetime
from enum import Enum
from typing import Any, Callable, Dict, List, Optional

import yaml

from pype.utils.logs import QueueLogDir


class JobStatus(str, Enum):
    PENDING = "pending"
    SUBMITTED = "submitted"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


EXECUTION_FIELDS = [
    "submitted_at",
    "started_at",
    "completed_at",
    "error_msg",
    "queue_id",
    "resource_consumption",
    "data_sizes",
    "pid",
    "resource_timeline",
    "snapshot_registry",
]


def read_json_from_log_subdirs(log_base_dir: str, filename: str) -> Optional[Dict[str, Any]]:
    """Read a JSON file from subdirectories of a log directory."""
    if not os.path.isdir(log_base_dir):
        return None
    try:
        for item in os.listdir(log_base_dir):
            candidate = os.path.join(log_base_dir, item, filename)
            if os.path.isfile(candidate):
                with open(candidate) as f:
                    return json.load(f)
    except (IOError, json.JSONDecodeError, OSError):
        pass
    return None


def _archive_job_attempt(job: dict) -> None:
    """Archive current execution fields to previous_attempts before resetting."""
    if "submitted_at" not in job and "queue_id" not in job:
        return
    attempt: Dict[str, Any] = {
        "status": job.get("status"),
        "attempt": len(job.get("previous_attempts", [])) + 1,
    }
    for field in EXECUTION_FIELDS:
        if field in job:
            attempt[field] = job[field]
    job.setdefault("previous_attempts", []).append(attempt)
    for field in EXECUTION_FIELDS:
        job.pop(field, None)


class Runtime:
    """Thread- and process-safe accessor for pipeline_runtime.yaml."""

    def __init__(self, path):
        self._path = str(path)
        self._lock = threading.Lock()
        self._lock_file = self._path + ".lock"

    @staticmethod
    def _flock(lf, lock_type: int, retries: int = 5, delay: float = 0.1) -> None:
        """Acquire an fcntl lock with retry for ENOLCK (NFS lock quota exceeded)."""
        for attempt in range(retries):
            try:
                fcntl.flock(lf, lock_type)
                return
            except OSError as e:
                if e.errno == 37 and attempt < retries - 1:  # ENOLCK
                    time.sleep(delay * (attempt + 1))
                    continue
                raise

    def read(self) -> Dict[str, Any]:
        """Read current runtime state (shared lock)."""
        if not os.path.isfile(self._path):
            return {}
        with open(self._lock_file, "a+") as lf:
            self._flock(lf, fcntl.LOCK_SH)
            try:
                with open(self._path, "rt") as f:
                    return yaml.safe_load(f) or {}
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)

    def _locked_update(self, fn: Callable) -> Any:
        """Atomic read-modify-write with thread + process locking."""
        with self._lock:
            os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
            with open(self._lock_file, "a+") as lf:
                self._flock(lf, fcntl.LOCK_EX)
                try:
                    print("[IO-READ] pipeline_runtime.yaml", file=sys.stderr)
                    data: Dict[str, Any] = {}
                    if os.path.isfile(self._path):
                        with open(self._path, "rt") as f:
                            data = yaml.safe_load(f) or {}
                    result = fn(data)
                    print("[IO-WRITE] pipeline_runtime.yaml", file=sys.stderr)
                    tmp = self._path + ".tmp"
                    with open(tmp, "wt") as f:
                        yaml.dump(data, f, default_flow_style=False)
                    os.replace(tmp, self._path)
                    return result
                finally:
                    fcntl.flock(lf, fcntl.LOCK_UN)

    def update(
        self,
        run_id: str,
        status: Optional[str] = None,
        queue_id_guard: Optional[str] = None,
        **kwargs: Any,
    ) -> bool:
        """Update a job entry atomically.

        Returns False if aborted by queue_id_guard (job was resubmitted since last read).
        """
        def _do(data: dict) -> bool:
            if run_id not in data:
                data[run_id] = {}
            job = data[run_id]

            if queue_id_guard is not None and job.get("queue_id") != queue_id_guard:
                return False

            # Don't regress a later-stage status back to submitted
            if status == JobStatus.SUBMITTED.value:
                current = job.get("status", "")
                if current in (
                    JobStatus.RUNNING.value,
                    JobStatus.COMPLETED.value,
                    JobStatus.FAILED.value,
                    JobStatus.CANCELLED.value,
                ):
                    for k, v in kwargs.items():
                        job[k] = v
                    return True

            if status is not None:
                job["status"] = status
                now = datetime.now().isoformat()
                if status == JobStatus.SUBMITTED.value and "submitted_at" not in job:
                    job["submitted_at"] = now
                if status == JobStatus.RUNNING.value and "started_at" not in job:
                    job["started_at"] = now
                if status in (JobStatus.COMPLETED.value, JobStatus.FAILED.value):
                    if "completed_at" not in job:
                        job["completed_at"] = now
                    if "started_at" not in job:
                        job["started_at"] = now
                    self._attach_resource_data(job)

            for k, v in kwargs.items():
                job[k] = v

            return True

        return self._locked_update(_do)

    def update_resources(self, run_id: str, point: dict) -> None:
        """Append a resource sample point to the job's timeline."""
        def _do(data: dict) -> None:
            if run_id in data:
                data[run_id].setdefault("resource_timeline", []).append(point)
        self._locked_update(_do)

    def batch_update_resources(self, points: Dict[str, dict]) -> None:
        """Append resource timeline points for multiple jobs in a single write.

        Replaces calling update_resources() in a per-job loop — reduces N
        read-modify-write cycles to one regardless of pipeline size.
        """
        if not points:
            return
        def _do(data: dict) -> None:
            for run_id, point in points.items():
                if run_id in data:
                    data[run_id].setdefault("resource_timeline", []).append(point)
        self._locked_update(_do)

    def cancel_many(self, run_ids: List[str], error_msg: str = "Cancelled") -> None:
        """Mark multiple jobs as cancelled in one write."""
        def _do(data: dict) -> None:
            for run_id in run_ids:
                if run_id in data:
                    data[run_id]["status"] = JobStatus.CANCELLED.value
                    data[run_id]["error_msg"] = error_msg
        self._locked_update(_do)

    def reset_to_pending(
        self,
        run_ids: List[str],
        target_run_id: Optional[str] = None,
        resources_override: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Reset jobs to pending, archiving their previous execution data."""
        def _do(data: dict) -> None:
            for run_id in run_ids:
                if run_id in data:
                    _archive_job_attempt(data[run_id])
                    data[run_id]["status"] = JobStatus.PENDING.value
            if resources_override and target_run_id and target_run_id in data:
                data[target_run_id].setdefault("requirements", {}).update(resources_override)
        self._locked_update(_do)

    def job_entries(self, snap: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Return only job entries (excluding __ metadata keys)."""
        data = snap if snap is not None else self.read()
        return {k: v for k, v in data.items() if not k.startswith("__")}

    @staticmethod
    def is_metadata_key(key: str) -> bool:
        return key.startswith("__")

    def _attach_resource_data(self, job: dict) -> None:
        """Read resource JSON files from the job's snippet log dir."""
        command = job.get("command", "")
        if "--log" not in command:
            return
        try:
            parts = command.split()
            log_dir = parts[parts.index("--log") + 1]
            snippet_log = QueueLogDir(log_dir).find_snippet_log()
            if not snippet_log:
                return
            for field, reader in [
                ("data_sizes", snippet_log.read_data_sizes),
                ("resource_consumption", snippet_log.read_resource_consumption),
                ("snapshot_registry", snippet_log.read_snapshot_registry),
            ]:
                val = reader()
                if val:
                    job[field] = val
        except (ValueError, IndexError) as e:
            import logging
            logging.getLogger(__name__).warning(f"_attach_resource_data failed for job: {e}")
