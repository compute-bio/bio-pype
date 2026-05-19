"""Provider-agnostic overlayfs primitives for bio-pype cloud execution.

HPC overlay mode uses path substitution (process.py / OverlayVolume) and does
not require kernel overlayfs.  run_in_overlay is reserved for cloud backends
that run as root and compose input snapshot volumes as overlayfs lower layers.
"""

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import List, Optional

_log = logging.getLogger(__name__)


def run_in_overlay(
    lower_dirs: List[Path],
    upper: Path,
    work: Path,
    merged: Path,
    command: List[str],
    env: Optional[dict] = None,
    privileged: bool = False,
) -> subprocess.CompletedProcess:
    """Run a command inside an overlayfs mount.

    lower_dirs: ordered list, leftmost = highest priority (Docker-style)
    upper:      writable scratch — the diff, harvest source
    work:       overlayfs bookkeeping dir (same filesystem as upper)
    merged:     unified view the snippet sees as its working directory
    privileged: False uses unshare --map-root-user (HPC, no root needed)
                True  uses plain mount/umount (cloud instance running as root)
    """
    if not lower_dirs:
        raise ValueError("at least one lower_dir is required for overlayfs")

    lower_str = ":".join(str(d) for d in lower_dirs)
    opts = f"lowerdir={lower_str},upperdir={upper},workdir={work}"
    run_env = env if env is not None else os.environ.copy()

    if privileged:
        subprocess.run(
            ["mount", "-t", "overlay", "overlay", "-o", opts, str(merged)],
            check=True,
        )
        try:
            return subprocess.run(command, env=run_env, check=True)
        finally:
            r = subprocess.run(["umount", str(merged)], capture_output=True)
            if r.returncode != 0:
                _log.warning("umount %s failed (rc=%d): %s", merged, r.returncode, r.stderr.decode().strip())
    else:
        # exec replaces the shell so the namespace tears down cleanly on exit
        inner = (
            f"mount -t overlay overlay -o '{opts}' '{merged}' && "
            f"exec {subprocess.list2cmdline(command)}"
        )
        return subprocess.run(
            ["unshare", "--mount", "--map-root-user", "sh", "-c", inner],
            env=run_env,
            check=True,
        )


def harvest(upper: Path, output: Path) -> None:
    """Rsync the overlay diff (upper/) back to the output path."""
    subprocess.run(["rsync", "-a", "-O", f"{upper}/", f"{output}/"], check=True)


def cleanup(job_scratch: Path) -> None:
    """Remove the job scratch directory after successful harvest."""
    try:
        shutil.rmtree(job_scratch)
    except OSError as e:
        _log.warning("Could not clean overlay scratch %s: %s", job_scratch, e)
