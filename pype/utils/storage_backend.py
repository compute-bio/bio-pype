"""Storage backend abstraction for cloud COW (copy-on-write) execution.

PYPE_OVERLAY_MODE controls which backend is active:
  "direct"  — no wrapping (default)
  "overlay" — Command-level overlayfs at output dirs (HPC, handled in process.py)
  "cow"     — Queue-level whole-job overlayfs for cloud snapshot chaining

PYPE_OVERLAY_SCRATCH sets the local scratch base path.
Both can be set as environment variables or in ~/.bio_pype/config.
"""

import shlex
from abc import ABC, abstractmethod
from pathlib import Path
from typing import List, Optional

from pype.__config__ import PYPE_OVERLAY_MODE, PYPE_OVERLAY_SCRATCH


def get_backend() -> "StorageBackend":
    """Return the active backend based on PYPE_OVERLAY_MODE."""
    if PYPE_OVERLAY_MODE == "cow":
        return HPCOverlayBackend(Path(PYPE_OVERLAY_SCRATCH))
    return HPCDirectBackend()


class StorageBackend(ABC):

    @abstractmethod
    def wrap_command(self, run_id: str, command: str, lower_dirs: List[Path]) -> str:
        """Return the command to submit, optionally wrapped for overlay execution.

        Called by BaseQueue._submit_job before the command reaches any handler.
        lower_dirs are the resolved overlay_upper paths of completed dependencies.
        """
        ...

    @abstractmethod
    def record_completion(self, run_id: str) -> Optional[str]:
        """Check for overlay output after a job completes.

        Returns the overlay_upper path string if it exists, otherwise None.
        BaseQueue writes the returned value to the runtime YAML and in-memory
        scheduler so downstream steps can use it as a lower layer.
        """
        ...


class HPCDirectBackend(StorageBackend):
    """Standard execution — command passes through unchanged."""

    def wrap_command(self, run_id, command, lower_dirs):
        return command

    def record_completion(self, run_id):
        return None


class HPCOverlayBackend(StorageBackend):
    """Wraps every snippet in an unprivileged overlayfs mount on local scratch.

    Lower layers come from completed upstream steps' overlay_upper paths.
    When a step has no upstream overlay outputs (e.g. the first step), an empty
    stub lower dir is used — the namespace still runs, validating the mechanism,
    and NFS writes proceed normally through the inherited mounts.
    """

    def __init__(self, scratch_base: Path = None):
        if scratch_base is None:
            scratch_base = Path(PYPE_OVERLAY_SCRATCH)
        self.scratch_base = scratch_base

    def wrap_command(self, run_id, command, lower_dirs):
        scratch = self.scratch_base / run_id
        upper = scratch / "upper"
        work = scratch / "work"
        merged = scratch / "merged"

        if lower_dirs:
            dirs_to_create = [upper, work, merged]
            lower_str = ":".join(str(d) for d in lower_dirs)
        else:
            stub = scratch / "lower_stub"
            dirs_to_create = [upper, work, merged, stub]
            lower_str = str(stub)

        mkdir = "mkdir -p " + " ".join(f"'{d}'" for d in dirs_to_create)
        opts = f"lowerdir={lower_str},upperdir={upper},workdir={work}"
        inner = f"{mkdir} && mount -t overlay overlay -o '{opts}' '{merged}' && exec {command}"
        return f"unshare --mount --map-root-user sh -c {shlex.quote(inner)}"

    def record_completion(self, run_id):
        upper = self.scratch_base / run_id / "upper"
        if upper.exists():
            return str(upper)
        return None
