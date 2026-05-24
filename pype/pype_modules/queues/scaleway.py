"""Scaleway cloud queue implementation.

All Scaleway-specific logic is self-contained here.
All orchestration logic is in BaseQueue (queue_base.py).

Credentials are read from standard Scaleway CLI env vars:
  SCW_SECRET_KEY, SCW_DEFAULT_PROJECT_ID, SCW_DEFAULT_ZONE

Additional env vars (instance-side):
  PYPE_SNAPSHOT_REGISTRY — path to the snapshot registry JSON (default /var/lib/pype/snapshot_registry.json)

Queue sizing:
  SCW_SERVER_TYPE   — Scaleway instance type (default DEV1-S)
  SCW_IMAGE_LABEL   — base OS image label (default ubuntu_jammy)
"""

import collections
import contextlib
import fcntl
import json
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from pype.__config__ import PYPE_MAX_JOBS_IN_QUEUE, PYPE_QUEUE_POLL_INTERVAL, PYPE_SNAPSHOT_REGISTRY
from pype.utils.overlay import OverlayVolume
from pype.utils.queue_base import BaseQueue
from pype.utils.queue_commands import QueueCommandHandler
from pype.utils.queues import ResourceManager, yaml_dump
from pype.utils.runtime import JobStatus, read_json_from_log_subdirs
from pype.utils.snippets import snippets_modules_list

SCW_INSTANCE_BASE = "https://api.scaleway.com/instance/v1/zones"
SCW_BLOCK_BASE = "https://api.scaleway.com/block/v1/zones"
SCW_MARKETPLACE_BASE = "https://api.scaleway.com/marketplace/v2"
SCW_METADATA_URL = "http://169.254.42.42/conf?format=json"

# Default scratch volume size (GB).  Override with SCW_SCRATCH_SIZE_GB env var.
# All snippet writes land on this block volume — never on the 20 GB root disk.
# Kept at 100 GB by default to leave headroom within a typical 500 GB SBS quota;
# raise SCW_SCRATCH_SIZE_GB for snippets that produce very large outputs.
_DEFAULT_SCRATCH_SIZE_GB: int = int(os.environ.get("SCW_SCRATCH_SIZE_GB", "100"))

PYPE_SNIPPETS_MODULES = snippets_modules_list({})

MAX_JOBS_IN_QUEUE: int = PYPE_MAX_JOBS_IN_QUEUE if PYPE_MAX_JOBS_IN_QUEUE is not None else 10
POLL_INTERVAL: int = PYPE_QUEUE_POLL_INTERVAL if PYPE_QUEUE_POLL_INTERVAL is not None else 15


# ===========================================================================
# Snapshot registry
# ===========================================================================

class SnapshotRegistry:
    """Local JSON registry mapping paths and program keys to Scaleway snapshot IDs.

    Two key spaces:
      data entries    keyed by file path: "/data/sample.bam"
      program entries keyed by "{profile_name}/programs/{program_key}"
    """

    def __init__(self, path: Path):
        self.path = path
        self._data: Dict[str, Dict] = self._load()

    def _load(self) -> Dict:
        if self.path.exists():
            try:
                return json.loads(self.path.read_text())
            except (json.JSONDecodeError, OSError):
                return {}
        return {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._data, indent=2))

    def get(self, key: str) -> Optional[Dict]:
        return self._data.get(key)

    def put(
        self,
        key: str,
        snapshot_id: str,
        in_snapshot_path: str,
        bind_path: Optional[str] = None,
    ) -> None:
        entry: Dict = {"snapshot_id": snapshot_id, "in_snapshot_path": in_snapshot_path}
        if bind_path:
            entry["bind_path"] = bind_path
        self._data[key] = entry
        self.save()

    def merge(self, other: Dict) -> None:
        self._data.update(other)
        self.save()

    def data(self) -> Dict:
        return dict(self._data)


# ===========================================================================
# Scaleway API clients  (ported from POC, sudo removed — instance runs as root)
# ===========================================================================

class ScalewayStorageAPI:
    """Volumes and snapshots via the SBS block API (block/v1alpha1)."""

    def __init__(self, secret_key: str, zone: str, project_id: Optional[str] = None):
        self.secret_key = secret_key
        self.zone = zone
        self.project_id = project_id

    def _headers(self) -> Dict:
        return {"X-Auth-Token": self.secret_key, "Content-Type": "application/json"}

    def _block_request(self, method: str, path: str, body: Optional[Dict] = None) -> Dict:
        url = f"{SCW_BLOCK_BASE}/{self.zone}/{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, headers=self._headers(), method=method)
        try:
            with urllib.request.urlopen(req) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raise RuntimeError(
                f"Scaleway Block API {method} {url}: HTTP {exc.code}: "
                f"{exc.read().decode(errors='replace')}"
            ) from exc

    def _instance_request(self, method: str, path: str, body: Optional[Dict] = None) -> Dict:
        url = f"{SCW_INSTANCE_BASE}/{self.zone}/{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, headers=self._headers(), method=method)
        try:
            with urllib.request.urlopen(req) as resp:
                return {} if resp.status == 204 else json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            raise RuntimeError(
                f"Scaleway Instance API {method} {url}: HTTP {exc.code}: "
                f"{exc.read().decode(errors='replace')}"
            ) from exc

    def create_volume_from_snapshot(
        self, name: str, snapshot_id: str, retries: int = 5, retry_delay: float = 10.0
    ) -> Dict:
        body: Dict = {
            "name": name,
            "perf_iops": 5000,
            "from_snapshot": {"snapshot_id": snapshot_id},
        }
        if self.project_id:
            body["project_id"] = self.project_id
        for attempt in range(retries):
            try:
                return self._block_request("POST", "volumes", body)
            except RuntimeError as exc:
                if "precondition_failed" in str(exc) and attempt < retries - 1:
                    time.sleep(min(retry_delay * (1.5 ** attempt), 60.0))
                else:
                    raise

    def create_empty_volume(self, name: str, size_bytes: int) -> Dict:
        body: Dict = {"name": name, "perf_iops": 5000, "from_empty": {"size": size_bytes}}
        if self.project_id:
            body["project_id"] = self.project_id
        return self._block_request("POST", "volumes", body)

    def get_volume(self, volume_id: str) -> Dict:
        return self._block_request("GET", f"volumes/{volume_id}")

    def delete_volume(self, volume_id: str) -> None:
        self._block_request("DELETE", f"volumes/{volume_id}")

    def _get_server_volumes(self, server_id: str) -> Dict:
        server = self._instance_request("GET", f"servers/{server_id}")["server"]
        return server.get("volumes", {})

    def attach_volume(self, server_id: str, volume_id: str) -> None:
        current = self._get_server_volumes(server_id)
        next_idx = str(max((int(k) for k in current), default=-1) + 1)
        updated = {k: {"id": v["id"]} for k, v in current.items()}
        updated[next_idx] = {"id": volume_id, "volume_type": "sbs_volume"}
        self._instance_request("PATCH", f"servers/{server_id}", {"volumes": updated})

    def detach_volume(self, server_id: str, volume_id: str) -> None:
        current = self._get_server_volumes(server_id)
        updated = {k: {"id": v["id"]} for k, v in current.items() if v["id"] != volume_id}
        self._instance_request("PATCH", f"servers/{server_id}", {"volumes": updated})

    def wait_volume(self, volume_id: str, target: str = "available", timeout: int = 300) -> Dict:
        deadline = time.time() + timeout
        vol: Dict = {}
        while time.time() < deadline:
            vol = self.get_volume(volume_id)
            status = vol.get("status", "")
            if status == target:
                return vol
            if status == "error":
                raise RuntimeError(f"Volume {volume_id} entered error state")
            time.sleep(2)
        raise TimeoutError(
            f"Volume {volume_id}: status={vol.get('status')!r}, waited {timeout}s for {target!r}"
        )

    def create_snapshot(self, volume_id: str, name: str) -> Dict:
        body: Dict = {"name": name, "volume_id": volume_id}
        if self.project_id:
            body["project_id"] = self.project_id
        return self._block_request("POST", "snapshots", body)

    def get_snapshot(self, snapshot_id: str) -> Dict:
        return self._block_request("GET", f"snapshots/{snapshot_id}")

    def delete_snapshot(self, snapshot_id: str) -> None:
        self._block_request("DELETE", f"snapshots/{snapshot_id}")

    def wait_snapshot(self, snapshot_id: str, timeout: int = 600) -> Dict:
        deadline = time.time() + timeout
        snap: Dict = {}
        while time.time() < deadline:
            snap = self.get_snapshot(snapshot_id)
            status = snap.get("status", "")
            if status == "available":
                return snap
            if status == "error":
                raise RuntimeError(f"Snapshot {snapshot_id} entered error state")
            time.sleep(5)
        raise TimeoutError(
            f"Snapshot {snapshot_id}: status={snap.get('status')!r}, waited {timeout}s"
        )


class ScalewayComputeAPI:
    """Scaleway instance lifecycle operations."""

    def __init__(self, secret_key: str, zone: str, project_id: Optional[str] = None):
        self.secret_key = secret_key
        self.zone = zone
        self.project_id = project_id

    def _request(self, method: str, path: str, body: Optional[Dict] = None) -> Dict:
        url = f"{SCW_INSTANCE_BASE}/{self.zone}/{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            url, data=data,
            headers={"X-Auth-Token": self.secret_key, "Content-Type": "application/json"},
            method=method,
        )
        try:
            with urllib.request.urlopen(req) as resp:
                return {} if resp.status == 204 else json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            raise RuntimeError(
                f"Scaleway API {method} {url}: HTTP {exc.code}: "
                f"{exc.read().decode(errors='replace')}"
            ) from exc

    def _marketplace_request(self, path: str, params: Optional[Dict] = None) -> Dict:
        from urllib.parse import urlencode
        qs = ("?" + urlencode(params)) if params else ""
        url = f"{SCW_MARKETPLACE_BASE}/{path}{qs}"
        req = urllib.request.Request(
            url, headers={"X-Auth-Token": self.secret_key}, method="GET"
        )
        try:
            with urllib.request.urlopen(req) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            raise RuntimeError(
                f"Scaleway Marketplace GET {url}: HTTP {exc.code}: "
                f"{exc.read().decode(errors='replace')}"
            ) from exc

    def find_image(self, label: str, arch: str = "x86_64") -> Dict:
        data = self._marketplace_request(
            "local-images",
            params={"image_label": label, "zone": self.zone, "arch": arch, "page_size": 100},
        )
        images = data.get("local_images", [])
        if images:
            return images[0]
        raise LookupError(f"No marketplace image matching {label!r} in zone {self.zone}.")

    def create_server(
        self,
        name: str,
        server_type: str,
        image_id: str,
        user_data: Optional[str] = None,
    ) -> Dict:
        body: Dict = {"name": name, "commercial_type": server_type, "image": image_id}
        if self.project_id:
            body["project"] = self.project_id
        server = self._request("POST", "servers", body)["server"]
        if user_data:
            ud_url = (
                f"{SCW_INSTANCE_BASE}/{self.zone}/servers/{server['id']}/user_data/cloud-init"
            )
            req = urllib.request.Request(
                ud_url,
                data=user_data.encode(),
                headers={"X-Auth-Token": self.secret_key, "Content-Type": "text/plain"},
                method="PATCH",
            )
            with urllib.request.urlopen(req):
                pass
        return server

    def server_action(self, server_id: str, action: str) -> None:
        self._request("POST", f"servers/{server_id}/action", {"action": action})

    def get_server(self, server_id: str) -> Dict:
        return self._request("GET", f"servers/{server_id}")["server"]

    def delete_server(self, server_id: str) -> None:
        self._request("DELETE", f"servers/{server_id}")

    def wait_server(self, server_id: str, target: str = "running", timeout: int = 300) -> Dict:
        deadline = time.time() + timeout
        server: Dict = {}
        while time.time() < deadline:
            server = self.get_server(server_id)
            if server["state"] == target:
                return server
            if server["state"] == "error":
                raise RuntimeError(f"Server {server_id} entered error state")
            time.sleep(5)
        raise TimeoutError(
            f"Server {server_id}: state={server.get('state')!r}, waited {timeout}s for {target!r}"
        )


# ===========================================================================
# Volume staging helpers
# ===========================================================================

def _sudo(cmd: List[str]) -> List[str]:
    """Prepend sudo when not running as root."""
    return cmd if os.getuid() == 0 else ["sudo"] + cmd


def _volume_size(data_bytes: int, buffer: float = 0.15) -> int:
    """Volume size: data + buffer%, rounded up to nearest 100 MB, min 1 GB (Scaleway floor)."""
    _100mb = 100 * 1024 * 1024
    _scw_min = 1_000_000_000
    return max(_scw_min, math.ceil(data_bytes * (1 + buffer) / _100mb) * _100mb)


def _get_disk_devices() -> Set[str]:
    result = subprocess.run(
        ["lsblk", "-J", "-d", "-o", "NAME,TYPE"], capture_output=True, text=True, check=True
    )
    return {
        bd["name"]
        for bd in json.loads(result.stdout).get("blockdevices", [])
        if bd["type"] == "disk"
    }


def _wait_new_device(before: Set[str], timeout: int = 60) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        new = _get_disk_devices() - before
        if new:
            return f"/dev/{new.pop()}"
        time.sleep(1)
    raise TimeoutError(f"No new block device appeared after {timeout}s")


_BLOCK_DEVICE_LOCK_FILE = Path("/tmp/pype-block-device.lock")


@contextlib.contextmanager
def _block_device_lock():
    """Exclusive file lock so concurrent snippet processes don't race for new block devices."""
    _BLOCK_DEVICE_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(_BLOCK_DEVICE_LOCK_FILE, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _restore_and_mount(
    api: ScalewayStorageAPI,
    server_id: str,
    snapshot_id: str,
    vol_name: str,
    mountpoint: Path,
) -> Tuple[str, str]:
    """CoW-restore snapshot → volume → attach → mount read-only. Returns (volume_id, device)."""
    vol = api.create_volume_from_snapshot(vol_name, snapshot_id)
    vol_id = vol["id"]
    api.wait_volume(vol_id)
    with _block_device_lock():
        before = _get_disk_devices()
        api.attach_volume(server_id, vol_id)
        device = _wait_new_device(before)
    mountpoint.mkdir(parents=True, exist_ok=True)
    subprocess.run(_sudo(["mount", "-o", "ro", device, str(mountpoint)]), check=True)
    return vol_id, device


def _provision_and_mount(
    api: ScalewayStorageAPI,
    server_id: str,
    vol_name: str,
    size_bytes: int,
    mountpoint: Path,
) -> Tuple[str, str]:
    """Create empty volume → attach → format ext4 → mount rw. Returns (volume_id, device)."""
    vol = api.create_empty_volume(vol_name, size_bytes)
    vol_id = vol["id"]
    api.wait_volume(vol_id)
    with _block_device_lock():
        before = _get_disk_devices()
        api.attach_volume(server_id, vol_id)
        device = _wait_new_device(before)
    # Set the ext4 root dir owner to the calling user so writes work without sudo.
    uid, gid = os.getuid(), os.getgid()
    subprocess.run(_sudo(["mkfs.ext4", "-F", device]), check=True, capture_output=True)
    mountpoint.mkdir(parents=True, exist_ok=True)
    subprocess.run(_sudo(["mount", device, str(mountpoint)]), check=True)
    subprocess.run(_sudo(["chown", f"{uid}:{gid}", str(mountpoint)]), check=True)
    return vol_id, device


def _snapshot_and_detach(
    api: ScalewayStorageAPI, server_id: str, vol_id: str, snap_name: str
) -> str:
    """Detach volume, snapshot it, delete volume. Returns snapshot_id."""
    api.detach_volume(server_id, vol_id)
    api.wait_volume(vol_id)
    snap = api.create_snapshot(vol_id, snap_name)
    api.wait_snapshot(snap["id"])
    api.delete_volume(vol_id)
    return snap["id"]


def _get_instance_id() -> str:
    try:
        with urllib.request.urlopen(SCW_METADATA_URL, timeout=5) as resp:
            return json.loads(resp.read())["id"]
    except Exception as exc:
        raise RuntimeError(f"Cannot reach Scaleway metadata endpoint: {exc}") from exc


# ===========================================================================
# StorageBackend  (runs on the worker instance)
# ===========================================================================

class StorageBackend:
    """Cloud storage backend for Scaleway block volume snapshots.

    Instantiated by Command.run() on the worker instance when
    PYPE_OVERLAY_MODE is a cloud backend name.  The log parameter is the
    ExtLog provider (has .__path__ attribute) passed from Command.

    Call sequence:
        prepare_inputs(inputs, overlay_volumes)
            — restore data snapshots as read-only lower dirs; register inputs
        restore_program(profile_name, key)
            — restore program snapshot as lower dir; record bind_path
        prepare_outputs(outputs, output_harvest, overlay_volumes)
            — provision scratch block volume; mount overlayfs on it; bind-mount
              programs at their original paths; build output OverlayVolumes;
              backfill bind_file on input OverlayVolumes

    Then after execution:
        harvest(upper, original_dir)
            — copy upper layer to a new block volume; snapshot it; write registry
        cleanup()
            — umount all mounts in reverse order; detach+delete all volumes
    """

    def __init__(self, log: Any) -> None:
        self.log = log  # ExtLog provider with .__path__

        self._secret_key = os.environ["SCW_SECRET_KEY"]
        self._project_id = os.environ.get("SCW_DEFAULT_PROJECT_ID")
        self._zone = os.environ["SCW_DEFAULT_ZONE"]

        self._storage_api = ScalewayStorageAPI(self._secret_key, self._zone, self._project_id)
        self._server_id = _get_instance_id()

        registry_path = Path(
            PYPE_SNAPSHOT_REGISTRY or "/var/lib/pype/snapshot_registry.json"
        )
        self._registry = SnapshotRegistry(registry_path)

        self._lower_dirs: List[str] = []   # accumulated across prepare_inputs + restore_program
        self._mounts: List[str] = []       # dirs to umount in cleanup (reverse order)
        self._vol_ids: List[str] = []      # CoW volumes to detach+delete in cleanup
        self._upper_dir: Optional[str] = None
        self._work_dir: Optional[str] = None
        # Original paths of snapshotted programs.  The merged-side path is computed
        # in prepare_outputs once we know where the overlayfs is mounted.
        self._bind_paths: List[str] = []
        # Scratch block volume — holds upper/, work/, merged/ for the overlayfs.
        self._scratch_vol_id: Optional[str] = None
        self._scratch_mount: Optional[Path] = None
        self._merged_dir: Optional[Path] = None
        self._cleaned_up: bool = False

        import atexit
        atexit.register(self._atexit_cleanup)

    def _atexit_cleanup(self) -> None:
        """Ensure volumes are released on process exit (handles Ctrl+C and crashes)."""
        if not self._cleaned_up:
            try:
                self.cleanup()
            except Exception:
                pass

    def prepare_inputs(self, inputs: List[str], overlay_volumes: List[OverlayVolume]) -> None:
        """Restore input snapshots as read-only lower dirs; add input OverlayVolumes."""
        snap_to_inputs: Dict[str, List[str]] = {}
        for inp in inputs:
            entry = self._registry.get(inp)
            if entry is None:
                self.log.log.warning(f"Input not in registry, using real path: {inp}")
                continue
            snap_to_inputs.setdefault(entry["snapshot_id"], []).append(inp)

        for snap_id, paths in snap_to_inputs.items():
            lower = Path(tempfile.mkdtemp(prefix="cow-lower-"))
            vol_id, _ = _restore_and_mount(
                self._storage_api, self._server_id, snap_id,
                f"input-{snap_id[:8]}-{int(time.time())}", lower,
            )
            self._vol_ids.append(vol_id)
            self._mounts.append(str(lower))
            self._lower_dirs.append(str(lower))

            for inp in paths:
                p = Path(inp)
                parent = str(p.parent)
                odir = str(p) if parent in ("/", "") else parent
                overlay_volumes.append(OverlayVolume(
                    path=inp,
                    original_dir=odir,
                    scratch_dir="",  # backfilled by prepare_outputs
                    bind_file="",    # backfilled by prepare_outputs once merged_dir is known
                    harvest=False,
                ))

    def restore_program(self, profile_name: str, program_key: str) -> None:
        """Restore program snapshot as an additional lower dir for the overlayfs."""
        reg_key = f"{profile_name}/programs/{program_key}"
        entry = self._registry.get(reg_key)
        if entry is None:
            self.log.log.warning(f"No registry entry for {reg_key}, skipping restore")
            return

        lower = Path(tempfile.mkdtemp(prefix="cow-prog-lower-"))
        vol_id, _ = _restore_and_mount(
            self._storage_api, self._server_id, entry["snapshot_id"],
            f"prog-{program_key[:16]}-{int(time.time())}", lower,
        )
        self._vol_ids.append(vol_id)
        self._mounts.append(str(lower))
        self._lower_dirs.insert(0, str(lower))  # highest priority

        # Record original bind path; merged-side path is resolved in prepare_outputs
        # once we know where the overlayfs is mounted (dedup via list membership).
        bind_path = entry.get("bind_path")
        if bind_path and bind_path not in self._bind_paths:
            self._bind_paths.append(bind_path)

        self.log.log.info(f"Restored program {reg_key} as lower dir")

    def prepare_outputs(
        self,
        outputs: List[str],
        output_harvest: Dict[str, bool],
        overlay_volumes: List[OverlayVolume],
    ) -> None:
        """Provision scratch volume; mount overlayfs; build OverlayVolumes.

        All snippet writes land on a dedicated scratch block volume (sized by
        SCW_SCRATCH_SIZE_GB, default 500 GB) — never on the 20 GB root disk.
        The overlayfs is mounted at {scratch_mount}/merged/, which is NOT a
        descendant of /tmp, so /tmp can be overlaid without string-replacement
        conflicts (large tool temp files go to scratch too).
        """
        dir_to_outputs: Dict[str, List[str]] = {}
        for out in outputs:
            if not output_harvest.get(out, True):
                continue
            p = Path(out)
            parent = str(p.parent)
            odir = str(p) if parent in ("/", "") else parent
            dir_to_outputs.setdefault(odir, []).append(out)

        needs_mount = bool(self._lower_dirs or dir_to_outputs)
        if not needs_mount:
            return

        # Provision scratch block volume.  Upper, work, and merged dirs all live
        # here so no snippet write ever touches the instance root volume.
        # Use SI units (10^9) to match Scaleway's quota accounting.
        scratch_size_bytes = _DEFAULT_SCRATCH_SIZE_GB * 1_000_000_000
        scratch_mount = Path(tempfile.mkdtemp(prefix="pype-scratch-"))
        scratch_vol_id, _ = _provision_and_mount(
            self._storage_api, self._server_id,
            f"scratch-{int(time.time())}", scratch_size_bytes, scratch_mount,
        )
        self._scratch_vol_id = scratch_vol_id
        self._scratch_mount = scratch_mount
        self._mounts.append(str(scratch_mount))
        self._vol_ids.append(scratch_vol_id)
        self.log.log.info(
            f"Scratch volume {scratch_vol_id} mounted at {scratch_mount} "
            f"({_DEFAULT_SCRATCH_SIZE_GB} GB)"
        )

        upper_dir = scratch_mount / "upper"
        work_dir = scratch_mount / "work"
        merged_dir = scratch_mount / "merged"
        for d in (upper_dir, work_dir, merged_dir):
            d.mkdir()

        self._upper_dir = str(upper_dir)
        self._work_dir = str(work_dir)
        self._merged_dir = merged_dir

        if not self._lower_dirs:
            empty = Path(tempfile.mkdtemp(prefix="cow-empty-lower-"))
            self._lower_dirs.append(str(empty))

        lower_str = ":".join(self._lower_dirs)
        subprocess.run(
            _sudo([
                "mount", "-t", "overlay", "overlay",
                "-o", (
                    f"lowerdir={lower_str},"
                    f"upperdir={self._upper_dir},"
                    f"workdir={self._work_dir}"
                ),
                str(merged_dir),
            ]),
            check=True,
        )
        self._mounts.append(str(merged_dir))

        # Bind-mount snapshotted programs at their original paths.
        # merged_dir is now known, so we can resolve the source path.
        for bind_path in self._bind_paths:
            merged_path = merged_dir / bind_path.lstrip("/")
            if merged_path.exists():
                Path(bind_path).mkdir(parents=True, exist_ok=True)
                subprocess.run(_sudo(["mount", "--bind", str(merged_path), bind_path]), check=True)
                self._mounts.append(bind_path)
                self.log.log.info(f"Bind-mounted {merged_path} → {bind_path}")

        # Create per-odir scratch subdirs so add_volume can derive the correct
        # container bind path as /var/lib/pype/RANDOM/odir_{i}/{output_name}.
        odir_to_scratch: Dict[str, str] = {}
        for odir in dir_to_outputs:
            idx = len(odir_to_scratch)
            scratch_subdir = upper_dir / f"odir_{idx}"
            scratch_subdir.mkdir()
            odir_to_scratch[odir] = str(scratch_subdir)

        for odir, outs in dir_to_outputs.items():
            scratch_dir = odir_to_scratch[odir]
            scratch_dir_path = Path(scratch_dir)
            for out in outs:
                out_path = Path(out)
                # Directory output: create the named subdir within the per-odir scratch
                # so the container can write to RANDOM/odir_i/<dirname>/.
                # File output: the per-odir scratch itself is the bind root.
                if not out_path.suffix or out_path.is_dir():
                    (scratch_dir_path / out_path.name).mkdir(parents=True, exist_ok=True)
                # bind_file mirrors what add_volume derives for container runs:
                # scratch_dir/out_name — valid for both local_run and docker_run.
                overlay_volumes.append(OverlayVolume(
                    path=out,
                    original_dir=odir,
                    scratch_dir=scratch_dir,
                    bind_file=str(scratch_dir_path / out_path.name),
                    harvest=True,
                ))

        # Backfill input OverlayVolumes: scratch_dir and bind_file were left empty
        # by prepare_inputs since merged_dir wasn't known at that point.
        for ov in overlay_volumes:
            if not ov.harvest:
                if not ov.scratch_dir:
                    ov.scratch_dir = self._upper_dir
                if not ov.bind_file:
                    ov.bind_file = str(merged_dir / ov.path.lstrip("/"))

        # Bind-mount input directories from the overlayfs merged view onto their
        # original paths.  Binding at directory granularity (not per-file) exposes
        # all companion files built in the same snippet (e.g. .fa + .fa.fai) without
        # the backend needing to know which companion paths exist in the snapshot.
        seen_input_dirs: set = set()
        for ov in overlay_volumes:
            if ov.harvest:
                continue
            odir = ov.original_dir
            if odir in seen_input_dirs:
                continue
            seen_input_dirs.add(odir)
            merged_p = merged_dir / odir.lstrip("/")
            if not merged_p.is_dir():
                continue
            original_p = Path(odir)
            original_p.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                _sudo(["mount", "--bind", str(merged_p), str(original_p)]),
                check=True,
            )
            self._mounts.append(str(odir))
            self.log.log.info(f"Bind-mounted input dir {merged_p} → {original_p}")

    def harvest(self, upper: Path, original_dir: Path) -> None:
        """Snapshot the overlayfs upper layer; write snapshot_registry.json to log subdir.

        On coordinator instances (running as non-root, e.g. during profile build)
        the files are also copied back to their original paths on the filesystem so
        that the result checker and subsequent build steps can find them.
        On worker instances (running as root via cloud-init) this copy is skipped —
        subsequent pipeline steps restore their inputs from snapshots.
        """
        output_files = [f for f in upper.rglob("*") if f.is_file()]
        if not output_files:
            self.log.log.info("Nothing in upper layer to harvest")
            return

        total_bytes = sum(f.stat().st_size for f in output_files)
        job_id = str(int(time.time()))

        mount = Path(tempfile.mkdtemp(prefix="cow-harvest-"))
        vol_id, _ = _provision_and_mount(
            self._storage_api, self._server_id,
            f"harvest-{job_id}", _volume_size(total_bytes), mount,
        )

        # Store each file at its full original path within the snapshot volume so that
        # when the snapshot is later restored as a lower dir the merged view exposes
        # the file at merged_dir/home/ubuntu/data/ref/.../filename — exactly where
        # the input bind-mount code looks for it.
        path_map: Dict[str, str] = {}  # original_path → in_snap_path
        for f in output_files:
            rel = f.relative_to(upper)
            original_path = str(original_dir / rel)
            in_snap = original_path.lstrip("/")
            dest = mount / in_snap
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(f), str(dest))
            path_map[original_path] = in_snap

        subprocess.run(_sudo(["umount", str(mount)]), check=True)
        snap_id = _snapshot_and_detach(
            self._storage_api, self._server_id, vol_id, f"output-{job_id}"
        )

        entries: Dict[str, Dict] = {
            original_path: {"snapshot_id": snap_id, "in_snapshot_path": in_snap}
            for original_path, in_snap in path_map.items()
        }

        # Write directly to the local registry (coordinator and worker both need this).
        for original_path, entry in entries.items():
            self._registry.put(original_path, entry["snapshot_id"], entry["in_snapshot_path"])

        # Write snapshot_registry.json to the log subdir so the coordinator can rsync it
        # (worker instances: ScalewayQueue._monitor_job_completion merges this in).
        if hasattr(self.log, "__path__"):
            snap_reg_path = Path(self.log.__path__) / "snapshot_registry.json"
            existing: Dict = {}
            if snap_reg_path.exists():
                try:
                    existing = json.loads(snap_reg_path.read_text())
                except json.JSONDecodeError:
                    pass
            existing.update(entries)
            snap_reg_path.write_text(json.dumps(existing, indent=2))

        self.log.log.info(f"Harvested {len(entries)} output file(s) → snapshot {snap_id}")

    def check_outputs(self, paths: List[str]) -> Dict[str, Optional[int]]:
        """Return {path: size_in_bytes} for files found in snapshots, {path: None} for missing.

        Groups paths by snapshot_id so each snapshot is mounted at most once.
        """
        from collections import defaultdict
        snap_to_paths: Dict[str, List[str]] = defaultdict(list)
        result: Dict[str, Optional[int]] = {}
        for path in paths:
            entry = self._registry.get(path)
            if entry is None:
                result[path] = None
            else:
                snap_to_paths[entry["snapshot_id"]].append(path)

        for snap_id, snap_paths in snap_to_paths.items():
            mount = Path(tempfile.mkdtemp(prefix="cow-check-"))
            vol_id = None
            try:
                vol_id, _ = _restore_and_mount(
                    self._storage_api, self._server_id, snap_id,
                    f"check-{snap_id[:8]}-{int(time.time())}", mount,
                )
                for path in snap_paths:
                    entry = self._registry.get(path)
                    in_snap = entry["in_snapshot_path"].lstrip("/") if entry else path.lstrip("/")
                    local = mount / in_snap
                    result[path] = local.stat().st_size if local.is_file() else None
            finally:
                umount_r = subprocess.run(_sudo(["umount", str(mount)]), capture_output=True, text=True)
                if umount_r.returncode != 0:
                    self.log.log.warning(f"umount {mount} failed: {umount_r.stderr.strip()}")
                if vol_id:
                    try:
                        self._storage_api.detach_volume(self._server_id, vol_id)
                    except Exception as e:
                        self.log.log.warning(f"check_outputs: detach {vol_id} failed: {e}")
                    try:
                        self._storage_api.wait_volume(vol_id, target="available", timeout=60)
                    except Exception as e:
                        self.log.log.warning(f"check_outputs: wait {vol_id} failed: {e}")
                    try:
                        self._storage_api.delete_volume(vol_id)
                    except Exception as e:
                        self.log.log.warning(f"check_outputs: delete {vol_id} failed: {e}")
                shutil.rmtree(str(mount), ignore_errors=True)

        return result

    def cleanup(self) -> None:
        """Umount all mounts in reverse order; detach and delete all block volumes.

        Resets per-execution state so the instance can be reused across snippets.
        """
        self._cleaned_up = True
        for mnt in reversed(self._mounts):
            result = subprocess.run(_sudo(["umount", mnt]), capture_output=True, text=True)
            if result.returncode != 0:
                self.log.log.warning(f"umount {mnt} failed: {result.stderr.strip()}")
        for vol_id in self._vol_ids:
            try:
                self._storage_api.detach_volume(self._server_id, vol_id)
            except Exception as e:
                self.log.log.warning(f"detach volume {vol_id} failed: {e}")
            try:
                self._storage_api.wait_volume(vol_id, target="available", timeout=60)
            except Exception as e:
                self.log.log.warning(f"wait volume {vol_id} available failed: {e}")
            try:
                self._storage_api.delete_volume(vol_id)
            except Exception as e:
                self.log.log.warning(f"delete volume {vol_id} failed: {e}")
        self._mounts.clear()
        self._vol_ids.clear()
        self._lower_dirs.clear()
        self._bind_paths.clear()
        self._upper_dir = None
        self._work_dir = None
        self._merged_dir = None
        self._scratch_vol_id = None
        self._scratch_mount = None

    def prepare_build(self, paths: List[str], program_keys: Optional[List[str]] = None) -> None:
        """Provision scratch volume; restore known program snapshots as lower dirs.

        For each program key found in the registry a CoW read-only volume is
        restored and mounted.  The overlayfs over each path in `paths` is then
        mounted with those lower dirs stacked above the original directory, making
        already-staged SIFs visible at their original paths.  pull_profile_images
        therefore sees sif_path.exists() == True and skips re-pulling them.

        All volumes and mounts are tracked and torn down by cleanup().
        """
        if not paths:
            return

        # Restore already-staged program snapshots as read-only lower dirs.
        # These are accumulated locally; they must not mix into self._lower_dirs
        # which is reserved for snippet-execution input lower dirs.
        prog_lower_dirs: List[str] = []
        for prog_key in (program_keys or []):
            entry = self._registry.get(prog_key)
            if entry is None:
                continue
            in_snap_path = entry["in_snapshot_path"]
            # Find which overlay path owns this program artifact.
            matched_path = next(
                (p for p in paths if in_snap_path.lstrip("/").startswith(p.lstrip("/"))),
                None,
            )
            if matched_path is None:
                self.log.log.debug(f"Program {prog_key} not under any build path, skipping")
                continue
            lower = Path(tempfile.mkdtemp(prefix="cow-prog-build-lower-"))
            try:
                vol_id, _ = _restore_and_mount(
                    self._storage_api, self._server_id, entry["snapshot_id"],
                    f"prog-build-{int(time.time())}", lower,
                )
            except Exception as e:
                self.log.log.warning(f"Failed to restore {prog_key} for build: {e}")
                shutil.rmtree(lower, ignore_errors=True)
                continue
            self._vol_ids.append(vol_id)
            self._mounts.append(str(lower))
            # The snapshot stores artifacts at their full path relative to root
            # (e.g. opt/sif/docker/.../htslib.sif).  The overlayfs lowerdir for
            # /opt/sif must point to lower/opt/sif so the SIF appears at the right path.
            lower_sub = lower / matched_path.lstrip("/")
            if lower_sub.exists():
                prog_lower_dirs.append(str(lower_sub))
                self.log.log.info(f"Restored {prog_key} as build lower dir")
            else:
                self.log.log.warning(f"Expected {lower_sub} missing in snapshot for {prog_key}")

        # Provision scratch volume for upper/work dirs.
        scratch_size_bytes = _DEFAULT_SCRATCH_SIZE_GB * 1_000_000_000
        scratch_mount = Path(tempfile.mkdtemp(prefix="pype-profile-scratch-"))
        scratch_vol_id, _ = _provision_and_mount(
            self._storage_api, self._server_id,
            f"profile-scratch-{int(time.time())}", scratch_size_bytes, scratch_mount,
        )
        self._scratch_vol_id = scratch_vol_id
        self._scratch_mount = scratch_mount
        self._mounts.append(str(scratch_mount))
        self._vol_ids.append(scratch_vol_id)

        for i, path in enumerate(paths):
            path_obj = Path(path)
            path_obj.mkdir(parents=True, exist_ok=True)
            upper = scratch_mount / f"upper_{i}"
            work = scratch_mount / f"work_{i}"
            upper.mkdir()
            work.mkdir()
            # Lower dir stack: program snapshots (highest priority) + original path.
            lower_str = ":".join(prog_lower_dirs + [path])
            subprocess.run(
                _sudo([
                    "mount", "-t", "overlay", "overlay",
                    "-o", f"lowerdir={lower_str},upperdir={upper},workdir={work}",
                    str(path_obj),
                ]),
                check=True,
            )
            self._mounts.append(str(path_obj))

        self.log.log.info(
            f"Profile scratch {scratch_vol_id} ({_DEFAULT_SCRATCH_SIZE_GB} GB) mounted; "
            f"overlayfs over {len(paths)} path(s) with {len(prog_lower_dirs)} program lower dir(s)"
        )

    def stage_program(self, profile_name: str, program_key: str, artifact_path: Path) -> None:
        """Bootstrap: snapshot a SIF file or conda env prefix; record in registry.

        Called from pull_profile_images() after each successful singularity pull
        or conda env create when storage_backend is provided.

        bind_path is computed automatically:
          - file  → artifact_path.parent  (directory containing the file)
          - dir   → artifact_path         (the directory itself)
        restore_program later bind-mounts merged_path(bind_path) → bind_path so
        the tool finds its artifact at the original path without any substitution.
        """
        reg_key = f"{profile_name}/programs/{program_key}"
        if self._registry.get(reg_key) is not None:
            self.log.log.info(f"Already in registry, skipping stage: {reg_key}")
            return

        if not artifact_path.exists():
            self.log.log.warning(f"Artifact not found, skipping stage: {artifact_path}")
            return

        if artifact_path.is_file():
            size_bytes = artifact_path.stat().st_size
            bind_path = str(artifact_path.parent)
        else:
            size_bytes = sum(f.stat().st_size for f in artifact_path.rglob("*") if f.is_file())
            bind_path = str(artifact_path)

        # Preserve full path relative to root so overlayfs exposes it at the
        # original absolute path through /mnt/merged (e.g. opt/sif/docker/...).
        rel = artifact_path.relative_to("/")
        in_snap_path = str(artifact_path)
        job_id = str(int(time.time()))

        mount = Path(tempfile.mkdtemp(prefix="cow-prog-"))
        vol_id, _ = _provision_and_mount(
            self._storage_api, self._server_id,
            f"prog-{program_key[:16]}-{job_id}", _volume_size(size_bytes), mount,
        )

        dest = mount / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if artifact_path.is_file():
            shutil.copy2(str(artifact_path), str(dest))
        else:
            shutil.copytree(str(artifact_path), str(dest))

        subprocess.run(_sudo(["umount", str(mount)]), check=True)
        snap_id = _snapshot_and_detach(
            self._storage_api, self._server_id, vol_id,
            f"prog-{profile_name}-{program_key[:16]}",
        )

        self._registry.put(reg_key, snap_id, in_snap_path, bind_path)
        self.log.log.info(f"Staged {reg_key} → snapshot {snap_id} (bind: {bind_path})")


# ===========================================================================
# Live log streaming via SSH
# ===========================================================================

class InstanceLogStream:
    """Tail a log file on a remote instance via SSH; buffer recent lines in memory."""

    def __init__(self, ip: str, log_path: str, ssh_key: str):
        self._ip = ip
        self._log_path = log_path
        self._ssh_key = ssh_key
        self._lines: collections.deque = collections.deque(maxlen=2000)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._tail, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def recent(self, n: int = 200) -> List[str]:
        return list(self._lines)[-n:]

    def _tail(self) -> None:
        cmd = [
            "ssh", "-i", self._ssh_key,
            "-o", "StrictHostKeyChecking=no",
            "-o", "ConnectTimeout=10",
            f"root@{self._ip}",
            f"tail -F {self._log_path}",
        ]
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
            )
            for line in proc.stdout:
                if self._stop.is_set():
                    break
                self._lines.append(line.rstrip())
            proc.terminate()
        except Exception:
            pass


# ===========================================================================
# Quota management
# ===========================================================================

class ScalewayQuotaManager(ResourceManager):
    """Limit concurrent Scaleway instances to PYPE_MAX_JOBS_IN_QUEUE."""

    def __init__(self, max_jobs: int):
        self._max_jobs = max_jobs
        self._current: int = 0
        self._lock = threading.Lock()

    def get_current_queue_count(self) -> int:
        with self._lock:
            return self._current

    def can_allocate(self, job_count: int = 1) -> bool:
        with self._lock:
            return (self._max_jobs - self._current) >= job_count

    def allocate(self, *args, **kwargs) -> None:
        with self._lock:
            self._current += 1

    def release(self, *args, **kwargs) -> None:
        with self._lock:
            self._current = max(0, self._current - 1)

    def get_stats(self) -> Dict[str, Any]:
        current = self.get_current_queue_count()
        return {
            "current_jobs": current,
            "max_jobs": self._max_jobs,
            "available_slots": self._max_jobs - current,
            "pct_full": 100.0 * current / self._max_jobs if self._max_jobs > 0 else 0,
        }


# ===========================================================================
# Command handler  (cancel-only; submission is handled directly by ScalewayQueue)
# ===========================================================================

class ScalewayCommandHandler(QueueCommandHandler):
    """Scaleway-specific handler: cancel via server terminate action."""

    def __init__(self, compute_api: ScalewayComputeAPI, max_jobs: int):
        self._compute_api = compute_api
        self.quota_mgr = ScalewayQuotaManager(max_jobs)

    def submit_job(
        self,
        command: str,
        requirements: Dict[str, Any],
        run_id: Optional[str] = None,
        queue_deps: Optional[List[str]] = None,
    ) -> Optional[str]:
        raise NotImplementedError("Use ScalewayQueue._submit_job directly")

    def check_job_status(self, queue_id: str) -> Tuple[str, Optional[str]]:
        return ("unknown", None)

    def get_all_job_states(
        self, queue_ids: List[str]
    ) -> Dict[str, Tuple[str, Optional[str]]]:
        return {qid: ("unknown", None) for qid in queue_ids}

    def _cancel_job_impl(self, queue_id: str) -> bool:
        try:
            self._compute_api.server_action(queue_id, "terminate")
            return True
        except Exception:
            return False

    def cancel_jobs(self, queue_ids: List[str]) -> bool:
        return all(self._cancel_job_impl(qid) for qid in queue_ids)

    def get_queue_load(self) -> int:
        return self.quota_mgr.get_current_queue_count()


# ===========================================================================
# Queue orchestrator
# ===========================================================================

class ScalewayQueue(BaseQueue):
    """Scaleway cloud queue: launches ephemeral instances, polls via SSH, harvests logs."""

    def __init__(self, log: Any):
        root_dir = os.path.dirname(log.__path__)
        runtime_file = os.path.join(root_dir, "pipeline_runtime.yaml")

        self._secret_key = os.environ["SCW_SECRET_KEY"]
        self._project_id = os.environ.get("SCW_DEFAULT_PROJECT_ID")
        self._zone = os.environ["SCW_DEFAULT_ZONE"]
        self._server_type = os.environ.get("SCW_SERVER_TYPE", "DEV1-S")
        self._image_label = os.environ.get("SCW_IMAGE_LABEL", "ubuntu_jammy")

        self._compute_api = ScalewayComputeAPI(self._secret_key, self._zone, self._project_id)
        handler = ScalewayCommandHandler(self._compute_api, MAX_JOBS_IN_QUEUE)
        super().__init__(log, runtime_file, handler=handler, poll_interval=POLL_INTERVAL)

        # run_id → {server_id, ip, log_path, local_log_dir}
        self._instance_info: Dict[str, Dict] = {}
        self._log_streams: Dict[str, InstanceLogStream] = {}
        # Working registry: snapshot IDs accumulated from completed steps; persisted
        # alongside pipeline_runtime.yaml so resume picks up where it left off.
        self._working_registry_path = os.path.join(root_dir, "snapshot_registry.json")
        self._working_registry: Dict = self._load_working_registry()
        self._ssh_key_path: Optional[str] = None
        self._ssh_pub_key: Optional[str] = None
        self._image_id: Optional[str] = None

    def _load_working_registry(self) -> Dict:
        if os.path.exists(self._working_registry_path):
            try:
                return json.loads(Path(self._working_registry_path).read_text())
            except (json.JSONDecodeError, OSError):
                pass
        return {}

    def _save_working_registry(self) -> None:
        try:
            Path(self._working_registry_path).write_text(
                json.dumps(self._working_registry, indent=2)
            )
        except OSError as e:
            self.log.log.warning(f"Failed to save working registry: {e}")

    def _initialize_queue(self) -> None:
        # Generate ephemeral SSH keypair for this run
        key_dir = tempfile.mkdtemp(prefix="scw-ssh-")
        self._ssh_key_path = os.path.join(key_dir, "id_rsa")
        subprocess.run(
            ["ssh-keygen", "-t", "rsa", "-b", "4096", "-f", self._ssh_key_path, "-N", ""],
            check=True, capture_output=True,
        )
        with open(self._ssh_key_path + ".pub") as f:
            self._ssh_pub_key = f.read().strip()

        self._image_id = self._compute_api.find_image(self._image_label)["id"]

        self.log.log.info(
            f"Scaleway Queue: zone={self._zone}, type={self._server_type}, "
            f"max_instances={MAX_JOBS_IN_QUEUE}"
        )
        self._save_queue_config_to_metadata({
            "zone": self._zone,
            "server_type": self._server_type,
            "max_jobs": MAX_JOBS_IN_QUEUE,
        })
        self._initialize_api_watchers()

    def _cleanup_queue(self) -> None:
        for run_id, info in list(self._instance_info.items()):
            stream = self._log_streams.pop(run_id, None)
            if stream:
                stream.stop()
            try:
                self._compute_api.server_action(info["server_id"], "terminate")
            except Exception as e:
                self.log.log.warning(f"Failed to terminate {info['server_id']} during cleanup: {e}")
        if self._ssh_key_path:
            shutil.rmtree(os.path.dirname(self._ssh_key_path), ignore_errors=True)
        self._cleanup_api_watchers()

    def _submit_job(self, run_id: str, job_data: Dict[str, Any]) -> Optional[str]:
        command = job_data.get("command", "")
        local_log_dir = self.handler.extract_log_path(command)

        user_data = self._build_cloud_init(command, local_log_dir)
        server_name = f"pype-{run_id[:20]}-{int(time.time())}"

        try:
            server = self._compute_api.create_server(
                server_name, self._server_type, self._image_id, user_data
            )
            server_id = server["id"]
            self._compute_api.server_action(server_id, "poweron")
            server = self._compute_api.wait_server(server_id, target="running", timeout=180)
            ip = server.get("public_ip", {}).get("address")
        except Exception as e:
            self.log.log.error(f"Failed to launch instance for {run_id}: {e}")
            return None

        self._instance_info[run_id] = {
            "server_id": server_id,
            "ip": ip,
            "log_path": local_log_dir,
            "local_log_dir": local_log_dir,
        }

        if ip and local_log_dir and self._ssh_key_path:
            log_file = os.path.join(local_log_dir, "stdout")
            stream = InstanceLogStream(ip, log_file, self._ssh_key_path)
            stream.start()
            self._log_streams[run_id] = stream

        self.handler.quota_mgr.allocate()
        self.log.log.info(f"Launched instance {server_id} ({ip}) for {run_id}")
        return server_id

    _WORKER_SNAPSHOT_REGISTRY = "/var/lib/pype/snapshot_registry.json"
    # SIF cache path used during pype profiles build on the worker instance.
    # restore_program bind-mounts it from /mnt/merged back to this real path,
    # so singularity finds SIFs here without any path substitution.
    _WORKER_SIF_CACHE = "/opt/sif"

    def _build_cloud_init(self, command: str, log_dir: Optional[str]) -> str:
        registry_json = json.dumps(self._working_registry, indent=2)

        env_vars: Dict[str, str] = {
            "PYPE_OVERLAY_MODE": "scaleway",
            "SCW_SECRET_KEY": self._secret_key,
            "SCW_DEFAULT_ZONE": self._zone,
            "PYPE_SNAPSHOT_REGISTRY": self._WORKER_SNAPSHOT_REGISTRY,
            "PYPE_SINGULARITY_CACHE": self._WORKER_SIF_CACHE,
        }
        if self._project_id:
            env_vars["SCW_DEFAULT_PROJECT_ID"] = self._project_id

        env_block = "\n".join(f"export {k}='{v}'" for k, v in env_vars.items())
        log_mkdir = f"mkdir -p {log_dir}" if log_dir else "mkdir -p /var/log/pype-jobs"

        job_script_lines = [
            "#!/bin/bash",
            "set -o pipefail",
            env_block,
            log_mkdir,
            command,
            "echo $? > /tmp/pype_exit_code",
            "while true; do sleep 60; done",
        ]
        job_script = "\n".join(job_script_lines)

        def _indent(text: str, spaces: int = 6) -> str:
            pad = " " * spaces
            return "\n".join(pad + line for line in text.splitlines())

        return "\n".join([
            "#cloud-config",
            "ssh_authorized_keys:",
            f"  - {self._ssh_pub_key}",
            "",
            "write_files:",
            f"  - path: {self._WORKER_SNAPSHOT_REGISTRY}",
            "    content: |",
            _indent(registry_json),
            "    owner: root:root",
            "    permissions: '0644'",
            "  - path: /var/lib/pype/run_job.sh",
            "    content: |",
            _indent(job_script),
            "    owner: root:root",
            "    permissions: '0755'",
            "",
            "runcmd:",
            "  - sh -c '/var/lib/pype/run_job.sh > /var/log/pype-job.log 2>&1 &'",
            "",
        ])

    def _monitor_job_completion(self) -> None:
        """SSH-poll each instance for /tmp/pype_exit_code; rsync logs before marking terminal."""
        jobs = self._get_jobs_to_monitor()
        if not jobs:
            return

        for run_id, job_data in jobs:
            queue_id = job_data.get("queue_id")
            if not queue_id:
                continue

            terminal_key = (run_id, queue_id)
            if terminal_key in self._terminal_jobs_handled:
                continue

            info = self._instance_info.get(run_id)
            if not info:
                continue

            status, reason = self._poll_instance_status(info)
            yaml_status = self.scheduler.snap.get(run_id, {}).get("status")

            if status == "running":
                if yaml_status == JobStatus.SUBMITTED.value:
                    self.runtime.update(run_id, JobStatus.RUNNING.value, queue_id_guard=queue_id)
                    self.log.log.debug(f"[RUNNING] {run_id}")
                self._poll_running_job_resources(run_id, job_data)
                continue

            if status not in ("completed", "failed"):
                continue

            # Rsync logs BEFORE runtime.update so _attach_resource_data can read them locally
            self._rsync_logs(info)

            # Merge snapshot registry from the rsynced log copy
            snap_reg = read_json_from_log_subdirs(
                info["local_log_dir"], "snapshot_registry.json"
            )
            if snap_reg:
                self._working_registry.update(snap_reg)
                self._save_working_registry()

            if status == "completed":
                if self.runtime.update(
                    run_id, JobStatus.COMPLETED.value, queue_id_guard=queue_id
                ):
                    self._terminal_jobs_handled.add(terminal_key)
                    self.log.log.info(f"[COMPLETED] {run_id}")
                    self._finalize_instance(run_id, info)
                    self._on_job_terminal(run_id, "completed")
            else:
                error_msg = f"Job failed: {reason}" if reason else "Job failed"
                if self.runtime.update(
                    run_id, JobStatus.FAILED.value,
                    queue_id_guard=queue_id, error_msg=error_msg,
                ):
                    self._terminal_jobs_handled.add(terminal_key)
                    self.log.log.error(f"[FAILED] {run_id}: {reason or 'unknown'}")
                    self._finalize_instance(run_id, info)
                    self._on_job_terminal(run_id, "failed")
                    self._cascade_cancel_on_failure(run_id)

    def _poll_instance_status(self, info: Dict) -> Tuple[str, Optional[str]]:
        """SSH-poll /tmp/pype_exit_code; fall back to Scaleway state for error/stop detection."""
        ip = info.get("ip")
        server_id = info["server_id"]

        if ip and self._ssh_key_path:
            try:
                result = subprocess.run(
                    [
                        "ssh", "-i", self._ssh_key_path,
                        "-o", "StrictHostKeyChecking=no",
                        "-o", "ConnectTimeout=5",
                        f"root@{ip}",
                        "cat /tmp/pype_exit_code 2>/dev/null",
                    ],
                    capture_output=True, text=True, timeout=10,
                )
                if result.returncode == 0 and result.stdout.strip():
                    code = result.stdout.strip()
                    return (
                        "completed" if code == "0" else "failed",
                        None if code == "0" else f"Exit code: {code}",
                    )
            except (subprocess.TimeoutExpired, subprocess.SubprocessError):
                pass

        # Scaleway state fallback
        try:
            server = self._compute_api.get_server(server_id)
            state = server.get("state", "")
            if state == "error":
                return "failed", "Instance error state"
            if state == "stopped":
                return "failed", "Instance stopped unexpectedly"
            if state == "running":
                return "running", None
        except Exception as e:
            self.log.log.warning(f"Scaleway state fallback failed for {server_id}: {e}")

        return "pending", None

    def _rsync_logs(self, info: Dict) -> None:
        ip = info.get("ip")
        log_path = info.get("log_path")
        local_log_dir = info.get("local_log_dir")
        if not all([ip, log_path, local_log_dir, self._ssh_key_path]):
            return
        try:
            os.makedirs(local_log_dir, exist_ok=True)
            subprocess.run(
                [
                    "rsync", "-a",
                    "-e", f"ssh -i {self._ssh_key_path} -o StrictHostKeyChecking=no",
                    f"root@{ip}:{log_path}/",
                    f"{local_log_dir}/",
                ],
                timeout=120, capture_output=True,
            )
        except Exception as e:
            self.log.log.warning(f"Log rsync failed for {ip}: {e}")

    def _finalize_instance(self, run_id: str, info: Dict) -> None:
        stream = self._log_streams.pop(run_id, None)
        if stream:
            stream.stop()
        try:
            self._compute_api.server_action(info["server_id"], "terminate")
            self.log.log.info(f"Terminated instance {info['server_id']}")
        except Exception as e:
            self.log.log.warning(f"Failed to terminate {info['server_id']}: {e}")
        self.handler.quota_mgr.release()
        self._instance_info.pop(run_id, None)

    def _get_all_job_statuses(self, jobs):
        # Not used — _monitor_job_completion is fully overridden
        return {}

    def _get_resource_manager(self):
        return self.handler.quota_mgr


# ===========================================================================
# Module entry points  (register / get_handler / execute)
# ===========================================================================

def register(
    command: str,
    snippet_name: str,
    requirements: Dict[str, Any],
    dependencies: list,
    log: Any,
    profile: str,
    batch_id: Optional[str] = None,
) -> str:
    """Register a job in the execution plan (pipeline_runtime.yaml)."""
    return yaml_dump(
        command,
        snippet_name,
        requirements,
        dependencies,
        log,
        profile,
        batch_id,
        PYPE_SNIPPETS_MODULES,
    )


def get_handler(runtime_data: Optional[Dict[str, Any]] = None) -> ScalewayCommandHandler:
    """Return a configured ScalewayCommandHandler for cancel/resubmit operations."""
    secret_key = os.environ["SCW_SECRET_KEY"]
    project_id = os.environ.get("SCW_DEFAULT_PROJECT_ID")
    zone = os.environ["SCW_DEFAULT_ZONE"]
    compute_api = ScalewayComputeAPI(secret_key, zone, project_id)
    return ScalewayCommandHandler(compute_api, MAX_JOBS_IN_QUEUE)


def execute(log: Any) -> None:
    """Execute all registered jobs via Scaleway cloud instances."""
    log.add_log("scaleway_queue")
    queuelog = log.programs_logs["scaleway_queue"]
    queuelog.log.info("=" * 80)
    queuelog.log.info("Scaleway Cloud Queue")
    queuelog.log.info("=" * 80)
    ScalewayQueue(queuelog).execute()
