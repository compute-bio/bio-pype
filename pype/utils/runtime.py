"""In-memory runtime state for pipeline execution with deferred disk writes.

State is loaded once at init and mutated in memory throughout execution.
A single flush() call at the end of each poll cycle writes the current state
to disk atomically — eliminating the O(N) read-modify-write churn that was
happening once per job per loop iteration.

Thread safety: threading.Lock protects _data against concurrent writes from
the CommandWatcher thread. fcntl file locking is not needed since this process
is the sole writer during execution.
"""

import copy
import json
import os
import sys
import threading
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional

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


def read_json_from_log_subdirs(
    log_base_dir: str, filename: str
) -> Optional[Dict[str, Any]]:
    """Read a JSON file from subdirectories of a log directory."""
    if not os.path.isdir(log_base_dir):
        return None
    for item in os.listdir(log_base_dir):
        candidate = os.path.join(log_base_dir, item, filename)
        if os.path.isfile(candidate):
            with open(candidate) as f:
                return json.load(f)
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
    """In-memory runtime state with deferred disk writes.

    All mutations update _data in place under a threading.Lock. Call flush()
    once per poll cycle to persist the current state to disk atomically.
    """

    def __init__(self, path):
        self._path = str(path)
        self._lock = threading.Lock()
        self._data: Dict[str, Any] = {}
        if os.path.isfile(self._path):
            with open(self._path, "rt") as f:
                print("READ YAML INIT", file=sys.stderr)
                self._data = yaml.safe_load(f) or {}

    def read(self) -> Dict[str, Any]:
        """Return a deep copy of current in-memory state.

        Used to build a Scheduler snapshot or pass to functions that need an
        independent copy (e.g. cascade_cancel_dependents). No file I/O.
        """
        with self._lock:
            return copy.deepcopy(self._data)

    def flush(self) -> None:
        """Write current state to disk atomically.

        Call once per poll cycle. Uses a temp file + os.replace for crash safety.
        Raises on I/O errors — callers should not swallow these silently.
        """
        with self._lock:
            os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
            tmp = self._path + ".tmp"
            with open(tmp, "wt") as f:
                print("WRITE YAML FLUSH", file=sys.stderr)
                yaml.dump(self._data, f, default_flow_style=False)
            os.replace(tmp, self._path)

    def update_metadata(self, **fields) -> None:
        """Merge fields into __pipeline_metadata__ if the section exists."""
        with self._lock:
            if "__pipeline_metadata__" in self._data:
                self._data["__pipeline_metadata__"].update(fields)

    def read_metadata(self) -> Dict[str, Any]:
        """Return a copy of __pipeline_metadata__."""
        with self._lock:
            return dict(self._data.get("__pipeline_metadata__", {}))

    def update(
        self,
        run_id: str,
        status: Optional[str] = None,
        queue_id_guard: Optional[str] = None,
        **kwargs: Any,
    ) -> bool:
        """Update a job entry in memory.

        Returns False if aborted by queue_id_guard (job was resubmitted since last read).
        """
        with self._lock:
            if run_id not in self._data:
                self._data[run_id] = {}
            job = self._data[run_id]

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

    def update_resources(self, run_id: str, point: dict) -> None:
        """Append a resource sample point to the job's timeline."""
        with self._lock:
            if run_id in self._data:
                self._data[run_id].setdefault("resource_timeline", []).append(point)

    def batch_update_resources(self, points: Dict[str, dict]) -> None:
        """Append resource timeline points for multiple jobs in a single lock acquisition."""
        if not points:
            return
        with self._lock:
            for run_id, point in points.items():
                if run_id in self._data:
                    self._data[run_id].setdefault("resource_timeline", []).append(point)

    def cancel_many(self, run_ids: List[str], error_msg: str = "Cancelled") -> None:
        """Mark multiple jobs as cancelled in one lock acquisition."""
        with self._lock:
            for run_id in run_ids:
                if run_id in self._data:
                    self._data[run_id]["status"] = JobStatus.CANCELLED.value
                    self._data[run_id]["error_msg"] = error_msg

    def reset_to_pending(
        self,
        run_ids: List[str],
        target_run_id: Optional[str] = None,
        resources_override: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Reset jobs to pending, archiving their previous execution data."""
        with self._lock:
            for run_id in run_ids:
                if run_id in self._data:
                    _archive_job_attempt(self._data[run_id])
                    self._data[run_id]["status"] = JobStatus.PENDING.value
            if resources_override and target_run_id and target_run_id in self._data:
                self._data[target_run_id].setdefault("requirements", {}).update(
                    resources_override
                )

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
        parts = command.split()
        log_dir = parts[parts.index("--log") + 1]
        snippet_log = QueueLogDir(log_dir).find_snippet_log()
        for field, reader in [
            ("data_sizes", snippet_log.read_data_sizes),
            ("resource_consumption", snippet_log.read_resource_consumption),
            ("snapshot_registry", snippet_log.read_snapshot_registry),
        ]:
            val = reader()
            if val:
                job[field] = val
