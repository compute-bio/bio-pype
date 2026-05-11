"""Provider-agnostic overlayfs utilities for bio-pype snippet execution.

Two execution modes:
  unprivileged  — uses unshare --map-root-user; no root needed (HPC)
  privileged    — uses plain mount/umount; caller must have root (cloud worker)
"""

import os
import shutil
import subprocess
from pathlib import Path
from typing import List, Optional


def check_unprivileged_overlay() -> tuple:
    """Return (available: bool, reason: str) for unprivileged overlayfs support."""
    max_ns = Path("/proc/sys/user/max_user_namespaces")
    if max_ns.exists():
        try:
            if int(max_ns.read_text().strip()) == 0:
                return False, "user namespaces disabled (max_user_namespaces=0)"
        except ValueError:
            pass
    result = subprocess.run(
        ["unshare", "--map-root-user", "--mount", "true"],
        capture_output=True,
    )
    if result.returncode != 0:
        return False, f"unshare failed: {result.stderr.decode().strip()}"
    return True, "ok"


def spawn_in_overlay(
    lower_dirs: List[Path],
    upper: Path,
    work: Path,
    merged: Path,
    command: List[str],
    env: Optional[dict] = None,
    stdout=None,
    stderr=None,
) -> subprocess.Popen:
    """Like run_in_overlay (unprivileged) but returns Popen immediately.

    Caller is responsible for calling .wait() and checking .returncode.
    The unshare PID is valid for cancellation — killing it tears down the
    entire namespace and the snippet process inside it.
    """
    if not lower_dirs:
        raise ValueError("at least one lower_dir is required for overlayfs")
    lower_str = ":".join(str(d) for d in lower_dirs)
    opts = f"lowerdir={lower_str},upperdir={upper},workdir={work}"
    inner = (
        f"mount -t overlay overlay -o '{opts}' '{merged}' && "
        f"exec {subprocess.list2cmdline(command)}"
    )
    return subprocess.Popen(
        ["unshare", "--mount", "--map-root-user", "sh", "-c", inner],
        env=env if env is not None else os.environ.copy(),
        stdout=stdout,
        stderr=stderr,
    )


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
            subprocess.run(["umount", str(merged)], check=False)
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


def harvest(upper: Path, output: Path, exclude: Optional[List[str]] = None) -> None:
    """Copy the overlay diff (upper/) to output path.

    Only files written by the snippet are in upper/ — reads never trigger copy-up.
    tmp/ is excluded by default to avoid harvesting tool-generated temporaries.
    """
    ignore = shutil.ignore_patterns(*(exclude or ["tmp", "tmp/*"]))
    shutil.copytree(str(upper), str(output), ignore=ignore, dirs_exist_ok=True)


def cleanup(job_scratch: Path) -> None:
    """Remove the job scratch directory after successful harvest."""
    shutil.rmtree(job_scratch, ignore_errors=True)


def make_job_scratch(base: Path, job_id: str) -> tuple:
    """Create and return (upper, work, merged) under base/job_id/.

    The caller is responsible for passing these to run_in_overlay().
    """
    root = base / job_id
    upper = root / "upper"
    work = root / "work"
    merged = root / "merged"
    for d in (upper, work, merged):
        d.mkdir(parents=True, exist_ok=True)
    return upper, work, merged
