"""Storage backends and overlay infrastructure for bio-pype execution modes.

Three backends implement the same interface:
  DirectStorageBackend  — files written directly to disk (PYPE_OVERLAY_MODE=direct or unset)
  OverlayStorageBackend — local overlayfs scratch (PYPE_OVERLAY_MODE=overlay)
  queue-specific        — e.g. scaleway.StorageBackend (PYPE_OVERLAY_MODE=<queue-name>)

_resolve_backend(log) is the single dispatch point; call sites never inspect PYPE_OVERLAY_MODE.
"""

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from pype.__config__ import PYPE_OVERLAY_MODE, PYPE_OVERLAY_SCRATCH, PYPE_QUEUES
from pype.misc import generate_uid, get_module_method


@dataclass
class OverlayVolume:
    """Overlay path mapping for an output registered via add_output().

    Mirrors the role of Volume for docker (path → bind_file substitution and
    harvest tracking), but lives in Command.overlay_volumes rather than
    Command.volumes so it never interferes with container-specific logic.

    Attributes:
        path:         original declared output path
        original_dir: parent dir of path (same root-level logic as Volume.to_bind)
        scratch_dir:  scratch dir that maps to original_dir (harvest source)
        bind_file:    scratch equivalent of path (substitution target in scripts/cmd)
        harvest:      whether to harvest this output after execution
    """

    path: str
    original_dir: str
    scratch_dir: str
    bind_file: str
    harvest: bool = True


def _remove_local_paths(paths: list[str], logger) -> dict[str, bool]:
    """Delete files or directories on the local filesystem.

    A path that is already gone counts as removed. A failure is logged and
    reported as False; it never raises, so cleanup cannot fail a run.
    """
    removed = {}
    for path in paths:
        try:
            if not os.path.lexists(path):
                logger.info(
                    "clean_after: %s already missing, nothing to do" % path
                )
            else:
                logger.info("clean_after: removing %s" % path)
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)
            removed[path] = True
        except OSError as e:
            logger.warning("Could not remove %s: %s" % (path, e))
            removed[path] = False
    return removed


class DirectStorageBackend:
    """No-op backend: files are read and written directly on the local filesystem."""

    def __init__(self, log):
        self._log = log.log

    def prepare_inputs(
        self, inputs: list[str], overlay_volumes: list[OverlayVolume]
    ) -> None:
        pass

    def restore_program(
        self,
        profile_name: str,
        program_key: str,
        namespace_type: Optional[str] = None,
    ) -> None:
        pass

    def prepare_outputs(
        self,
        outputs: list[str],
        output_harvest: dict[str, bool],
        overlay_volumes: list[OverlayVolume],
    ) -> None:
        pass

    def harvest(self, upper: Path, original_dir: Path) -> None:
        pass

    def cleanup(self) -> None:
        pass

    def check_outputs(self, paths: list[str]) -> dict[str, Optional[int]]:
        return {
            p: os.path.getsize(p) if os.path.exists(p) else None for p in paths
        }

    def remove(self, paths: list[str]) -> dict[str, bool]:
        """Delete finished intermediates; {path: removed}."""
        return _remove_local_paths(paths, self._log)

    def recorded_sizes(self, paths: list[str]) -> dict[str, int]:
        """Sizes known without touching storage. Empty here, by definition.

        These backends leave files at their real paths, so a plain stat is
        both available and authoritative; there is nothing to record. A
        backend that moves data elsewhere overrides this so a caller can size
        a path that is no longer on the filesystem. See
        StorageBackend.recorded_sizes in the scaleway queue.
        """
        return {}

    def prepare_build(
        self, paths: list[str], program_keys: Optional[list[str]] = None
    ) -> None:
        pass

    def stage_program(
        self, profile_name: str, program_key: str, artifact_path: Path
    ) -> None:
        pass


class OverlayStorageBackend:
    """Local overlayfs scratch backend (PYPE_OVERLAY_MODE=overlay).

    Redirects declared output directories to a scratch tree under
    PYPE_OVERLAY_SCRATCH, then rsyncs the diff back on successful harvest.
    Input/output overlap detection mirrors Volume.to_bind semantics.
    """

    def __init__(self, log):
        self._log = log.log
        self._inputs: list[str] = []
        self._scratch_base: Optional[Path] = None

    def prepare_inputs(
        self, inputs: list[str], overlay_volumes: list[OverlayVolume]
    ) -> None:
        self._inputs = [
            item
            for inp in inputs
            for item in (inp if isinstance(inp, list) else [inp])
        ]

    def restore_program(
        self,
        profile_name: str,
        program_key: str,
        namespace_type: Optional[str] = None,
    ) -> None:
        pass

    def prepare_outputs(
        self,
        outputs: list[str],
        output_harvest: dict[str, bool],
        overlay_volumes: list[OverlayVolume],
    ) -> None:
        if not outputs:
            return

        input_dirs: set = set()
        for inp in self._inputs:
            p = Path(inp)
            parent = str(p.parent)
            input_dirs.add(str(p) if parent in ("/", "") else parent)

        dir_to_scratch: dict[str, Optional[str]] = {}
        for out in outputs:
            p = Path(out)
            parent = str(p.parent)
            odir = str(p) if parent in ("/", "") else parent
            odir_path = Path(odir)
            if any(
                Path(idir) == odir_path
                or Path(idir).is_relative_to(odir_path)
                or odir_path.is_relative_to(idir)
                for idir in input_dirs
            ):
                continue
            if odir not in dir_to_scratch:
                dir_to_scratch[odir] = None

        if not dir_to_scratch:
            return

        scratch_base = Path(
            os.path.expandvars(PYPE_OVERLAY_SCRATCH)
        ) / generate_uid(12, False)
        for i, odir in enumerate(dir_to_scratch):
            scratch = scratch_base / f"upper_{i}"
            scratch.mkdir(parents=True, exist_ok=True)
            dir_to_scratch[odir] = str(scratch)

        for out in outputs:
            p = Path(out)
            parent = str(p.parent)
            odir = str(p) if parent in ("/", "") else parent
            if odir not in dir_to_scratch:
                continue
            scratch_dir = dir_to_scratch[odir]
            rel = out[len(odir) :]
            bind_file = scratch_dir + rel if rel else scratch_dir
            if rel:
                out_path = Path(out)
                if out_path.is_dir() or not out_path.suffix:
                    Path(bind_file).mkdir(parents=True, exist_ok=True)
            overlay_volumes.append(
                OverlayVolume(
                    path=out,
                    original_dir=odir,
                    scratch_dir=scratch_dir,
                    bind_file=bind_file,
                    harvest=output_harvest.get(out, True),
                )
            )

        self._scratch_base = scratch_base
        self._log.info(
            f"Overlay: {len(dir_to_scratch)} output dir(s) redirected to scratch"
        )

    def harvest(self, upper: Path, original_dir: Path) -> None:
        # The scratch tree is ours, but a file or folder can land in it
        # without owner bits (mv from an ACL-managed fs carries mode 0000
        # over). rsync must read every file, and folders need u+w so their
        # contents can be removed later. Additive: no bit is removed, files
        # gain only u+r.
        subprocess.run(["chmod", "-R", "u+rX", str(upper)], check=True)
        subprocess.run(
            ["find", str(upper), "-type", "d", "-exec", "chmod", "u+w", "{}", "+"],
            check=True,
        )
        subprocess.run(
            ["rsync", "-a", "-O", f"{upper}/", f"{original_dir}/"], check=True
        )

    def cleanup(self) -> None:
        if self._scratch_base and self._scratch_base.exists():
            shutil.rmtree(self._scratch_base, ignore_errors=True)
            self._scratch_base = None

    def check_outputs(self, paths: list[str]) -> dict[str, Optional[int]]:
        return {
            p: os.path.getsize(p) if os.path.exists(p) else None for p in paths
        }

    def remove(self, paths: list[str]) -> dict[str, bool]:
        """Delete finished intermediates; {path: removed}."""
        return _remove_local_paths(paths, self._log)

    def recorded_sizes(self, paths: list[str]) -> dict[str, int]:
        """Sizes known without touching storage. Empty here, by definition.

        These backends leave files at their real paths, so a plain stat is
        both available and authoritative; there is nothing to record. A
        backend that moves data elsewhere overrides this so a caller can size
        a path that is no longer on the filesystem. See
        StorageBackend.recorded_sizes in the scaleway queue.
        """
        return {}

    def prepare_build(
        self, paths: list[str], program_keys: Optional[list[str]] = None
    ) -> None:
        pass

    def stage_program(
        self, profile_name: str, program_key: str, artifact_path: Path
    ) -> None:
        pass


# Process-wide labelling context for whatever the current run is doing.
# A backend that names durable artifacts (a cloud snapshot, say) has no other
# way to know it is building profile X, step Y: the snippet constructs its own
# backend deep inside Command.run(), so a setter on the caller's instance would
# never reach it.  Keys are advisory — a backend uses what it recognises and
# ignores the rest, and every backend must work with the context empty.
_BUILD_CONTEXT: dict = {}


def set_build_context(**context) -> None:
    """Record what the process is currently working on, for artifact naming.

    Values of None are dropped rather than stored, so a caller that knows only
    some of the fields does not erase the others.
    """
    _BUILD_CONTEXT.update(
        {k: v for k, v in context.items() if v is not None}
    )


def get_build_context() -> dict:
    """The current labelling context; empty unless a caller set one."""
    return dict(_BUILD_CONTEXT)


def _resolve_backend(log):
    """Return the storage backend for the current PYPE_OVERLAY_MODE."""
    if PYPE_OVERLAY_MODE == "overlay":
        return OverlayStorageBackend(log)
    if PYPE_OVERLAY_MODE not in (None, "direct"):
        BackendCls = get_module_method(
            PYPE_QUEUES, PYPE_OVERLAY_MODE, "StorageBackend"
        )
        return BackendCls(log)
    return DirectStorageBackend(log)
