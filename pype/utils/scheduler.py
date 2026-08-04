"""DAG-aware job scheduler.

Scheduler is initialised from a runtime snapshot (plain dict) and evaluates
job readiness purely from that in-memory data. No YAML I/O — the caller
reads the snapshot via Runtime.read() and constructs a new Scheduler each
poll cycle, so decisions are always based on current state.
"""

from typing import Any, Dict, List, Optional, Tuple

from pype.misc import bases_format
from pype.utils.runtime import JobStatus, Runtime

_TERMINAL = frozenset(
    (
        JobStatus.COMPLETED.value,
        JobStatus.FAILED.value,
        JobStatus.CANCELLED.value,
    )
)
_ACTIVE = frozenset((JobStatus.SUBMITTED.value, JobStatus.RUNNING.value))


class Scheduler:
    """Stateless DAG evaluator. Construct a fresh instance each poll cycle."""

    def __init__(self, snap: Dict[str, Any]):
        # Exclude metadata keys (__pipeline_metadata__, etc.)
        self.snap = {
            k: v for k, v in snap.items() if not Runtime.is_metadata_key(k)
        }

    # ----- DAG queries -----

    def get_pending_jobs(self) -> List[Tuple[str, Dict[str, Any]]]:
        return [
            (k, v)
            for k, v in self.snap.items()
            if v.get("status", "pending") == "pending"
        ]

    def get_ready_jobs(self) -> List[Tuple[str, Dict[str, Any]]]:
        result = []
        for run_id, job in self.snap.items():
            if job.get("status", "pending") != "pending":
                continue
            if all(
                self.snap.get(dep, {}).get("status")
                == JobStatus.COMPLETED.value
                for dep in job.get("dependencies", [])
            ):
                result.append((run_id, job))
        return result

    def get_submitted_jobs(self) -> List[Tuple[str, Dict[str, Any]]]:
        return [
            (k, v) for k, v in self.snap.items() if v.get("status") in _ACTIVE
        ]

    def is_complete(self) -> bool:
        if not self.snap:
            return True
        return all(v.get("status") in _TERMINAL for v in self.snap.values())

    def has_active_work(self) -> bool:
        return any(v.get("status") in _ACTIVE for v in self.snap.values())

    def get_job_entries(self) -> List[Tuple[str, Dict[str, Any]]]:
        return list(self.snap.items())

    def get_stats(self) -> Dict[str, int]:
        counts: Dict[str, int] = {s.value: 0 for s in JobStatus}
        for job in self.snap.values():
            s = job.get("status", "pending")
            if s in counts:
                counts[s] += 1
        counts["total"] = len(self.snap)
        return counts

    def get_blocked_by_failed_deps(
        self,
    ) -> List[Tuple[str, Dict[str, Any], List[str]]]:
        result = []
        for run_id, job in self.get_pending_jobs():
            failed = [
                dep
                for dep in job.get("dependencies", [])
                if dep not in self.snap
                or self.snap[dep].get("status")
                in (JobStatus.FAILED.value, JobStatus.CANCELLED.value)
            ]
            if failed:
                result.append((run_id, job, failed))
        return result

    def get_blocked_by_resources(
        self, resource_manager: Any
    ) -> List[Tuple[str, Dict[str, Any], int, int]]:
        """Jobs whose resource requirements exceed the system maximum.

        Only meaningful for local queues (LocalResourceManager with max_cpus/max_mem).
        Returns empty list for other resource managers.
        """
        if not hasattr(resource_manager, "max_cpus") or not hasattr(
            resource_manager, "max_mem"
        ):
            return []
        blocked = []
        for run_id, job in self.get_ready_jobs():
            req = job.get("requirements", {})
            try:
                cpus = int(req.get("ncpu", 1))
            except ValueError, TypeError:
                cpus = 1
            try:
                mem_str = req.get("mem", "1gb")
                mem = (
                    bases_format(mem_str, 1024)
                    if isinstance(mem_str, str)
                    else int(mem_str)
                )
            except ValueError, TypeError:
                mem = 1024**3
            if (
                cpus > resource_manager.max_cpus
                or mem > resource_manager.max_mem
            ):
                blocked.append((run_id, job, cpus, mem))
        return blocked
