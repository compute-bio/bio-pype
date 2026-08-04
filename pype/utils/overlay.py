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
from typing import Dict, List, Optional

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


class DirectStorageBackend:
    """No-op backend: files are read and written directly on the local filesystem."""

    def __init__(self, log):
        self._log = log.log

    def prepare_inputs(
        self, inputs: List[str], overlay_volumes: List[OverlayVolume]
    ) -> None:
        pass

    def restore_program(self, profile_name: str, program_key: str) -> None:
        pass

    def prepare_outputs(
        self,
        outputs: List[str],
        output_harvest: Dict[str, bool],
        overlay_volumes: List[OverlayVolume],
    ) -> None:
        pass

    def harvest(self, upper: Path, original_dir: Path) -> None:
        pass

    def cleanup(self) -> None:
        pass

    def check_outputs(self, paths: List[str]) -> Dict[str, Optional[int]]:
        return {
            p: os.path.getsize(p) if os.path.exists(p) else None for p in paths
        }

    def prepare_build(
        self, paths: List[str], program_keys: Optional[List[str]] = None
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
        self._inputs: List[str] = []
        self._scratch_base: Optional[Path] = None

    def prepare_inputs(
        self, inputs: List[str], overlay_volumes: List[OverlayVolume]
    ) -> None:
        self._inputs = [
            item
            for inp in inputs
            for item in (inp if isinstance(inp, list) else [inp])
        ]

    def restore_program(self, profile_name: str, program_key: str) -> None:
        pass

    def prepare_outputs(
        self,
        outputs: List[str],
        output_harvest: Dict[str, bool],
        overlay_volumes: List[OverlayVolume],
    ) -> None:
        if not outputs:
            return

        input_dirs: set = set()
        for inp in self._inputs:
            p = Path(inp)
            parent = str(p.parent)
            input_dirs.add(str(p) if parent in ("/", "") else parent)

        dir_to_scratch: Dict[str, Optional[str]] = {}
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
        subprocess.run(
            ["rsync", "-a", "-O", f"{upper}/", f"{original_dir}/"], check=True
        )

    def cleanup(self) -> None:
        if self._scratch_base and self._scratch_base.exists():
            shutil.rmtree(self._scratch_base, ignore_errors=True)
            self._scratch_base = None

    def check_outputs(self, paths: List[str]) -> Dict[str, Optional[int]]:
        return {
            p: os.path.getsize(p) if os.path.exists(p) else None for p in paths
        }

    def prepare_build(
        self, paths: List[str], program_keys: Optional[List[str]] = None
    ) -> None:
        pass

    def stage_program(
        self, profile_name: str, program_key: str, artifact_path: Path
    ) -> None:
        pass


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
