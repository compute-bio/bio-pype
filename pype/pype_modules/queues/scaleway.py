"""Scaleway cloud queue implementation.

All Scaleway-specific logic is self-contained here.
All orchestration logic is in BaseQueue (queue_base.py).

Credentials are read from standard Scaleway CLI env vars:
  SCW_SECRET_KEY, SCW_DEFAULT_PROJECT_ID, SCW_DEFAULT_ZONE

Additional env vars (instance-side):
  PYPE_SNAPSHOT_REGISTRY — path to the snapshot registry JSON (default /var/lib/pype/snapshot_registry.json)

Queue sizing:
  SCW_SERVER_TYPE   — Scaleway instance type (default DEV1-S)
  SCW_IMAGE_LABEL   — base OS image label (default ubuntu_noble)

Bootstrap helpers (creating the coordinator instance and the pre-built worker
image) are exposed through the QueueAdmin class at the end of this file:
  pype queues scaleway {spawn,save-image,terminate}
"""

import atexit
import datetime as _dt
import hashlib
import json
import math
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml
from pathlib import Path
from typing import Any, Optional

from pype.__config__ import (
    PYPE_CARBON_CACHE,
    PYPE_LOGDIR,
    PYPE_CARBON_COUNTRY,
    PYPE_CO2EQ_SRC,
    PYPE_MAX_JOBS_IN_QUEUE,
    PYPE_QUEUE_POLL_INTERVAL,
    PYPE_SNAPSHOT_REGISTRY,
)
from pype.exceptions import PypeError
from pype.utils.runlock import CoordinatorLock
from pype.utils.logs import PipelineLogDir, QueueLogDir, SnippetLogDir
from pype.utils.overlay import OverlayVolume, get_build_context
from pype.utils.queue_base import BaseQueue
from pype.utils.queue_commands import QueueCommandHandler
from pype.utils.queues import register  # noqa: F401 — queue module entry point
from pype.utils.queues import ResourceManager, yaml_dump
from pype.utils.runtime import JobStatus, read_json_from_log_subdirs

SCW_INSTANCE_BASE = "https://api.scaleway.com/instance/v1/zones"
SCW_BLOCK_BASE = "https://api.scaleway.com/block/v1/zones"
SCW_MARKETPLACE_BASE = "https://api.scaleway.com/marketplace/v2"
SCW_METADATA_URL = "http://169.254.42.42/conf?format=json"

# Default scratch volume size (GB).  Override with SCW_SCRATCH_SIZE_GB env var.
# All snippet writes land on this block volume — never on the 20 GB root disk.
# Kept at 100 GB by default to leave headroom within a typical 500 GB SBS quota;
# raise SCW_SCRATCH_SIZE_GB for snippets that produce very large outputs.
_DEFAULT_SCRATCH_SIZE_GB: int = int(
    os.environ.get("SCW_SCRATCH_SIZE_GB", "100")
)

# Base OS image label.  One constant for both the queue and the `pype queues
# scaleway` helpers on purpose: the label is part of the worker image name, so
# if the two disagree the queue silently fails to find the image the helper
# saved and re-provisions every worker from the base OS instead.
DEFAULT_IMAGE_LABEL: str = os.environ.get("SCW_IMAGE_LABEL", "ubuntu_noble")


MAX_JOBS_IN_QUEUE: int = (
    PYPE_MAX_JOBS_IN_QUEUE if PYPE_MAX_JOBS_IN_QUEUE is not None else 10
)
POLL_INTERVAL: int = (
    PYPE_QUEUE_POLL_INTERVAL if PYPE_QUEUE_POLL_INTERVAL is not None else 15
)
# Mark a running instance as failed if SSH has been unreachable for this long.
# Override with SCW_UNRESPONSIVE_TIMEOUT_MINUTES env var.
_UNRESPONSIVE_TIMEOUT_S: int = (
    int(os.environ.get("SCW_UNRESPONSIVE_TIMEOUT_MINUTES", "30")) * 60
)
# Give up on an instance that never finishes provisioning (boot, SSH, seeding).
# Generous by default: a base-OS image installs singularity and a venv before
# it touches its ready marker.  Override with SCW_PROVISION_TIMEOUT_MINUTES.
_PROVISION_TIMEOUT_S: int = (
    int(os.environ.get("SCW_PROVISION_TIMEOUT_MINUTES", "20")) * 60
)
# How long after seeding a job may take to reach its first line before we call
# it stuck.  Measured from seeding, not submission: everything it waits on has
# happened by then.  Override with SCW_JOB_START_GRACE_MINUTES.
_JOB_START_GRACE_S: int = (
    int(os.environ.get("SCW_JOB_START_GRACE_MINUTES", "10")) * 60
)
# Leave a failed job's instance running so it can be inspected.  Off by
# default: an instance kept is an instance billed, and nothing reclaims it.
_KEEP_FAILED_INSTANCES: bool = os.environ.get(
    "SCW_KEEP_FAILED_INSTANCES", ""
).lower() in ("1", "true", "yes")

# ===========================================================================
# Worker image versioning and provisioning
#
# Bump PYPE_SCW_WORKER_VERSION whenever the init script changes so that stale
# pre-built images are not reused: images are looked up by name only, so an
# image built from an older script keeps being used forever otherwise.
# ===========================================================================

PYPE_SCW_WORKER_VERSION: str = "1.0.0"

# Path the init script touches when provisioning is complete.
# The job script polls for this file before running any pype command.
WORKER_READY_MARKER: str = "/var/lib/cloud/pype-worker-ready"

# Where cloud-init stages the init script.  Not /tmp: write_files runs in the
# init stage and runcmd minutes later in the final stage, and a file left in
# /tmp did not survive between them — runcmd reported "No such file or
# directory", so the instance never installed singularity, never created
# /var/lib/pype, and ran no job at all while reporting itself healthy.
_WORKER_INIT_SCRIPT_PATH: str = "/var/lib/cloud/pype-init.sh"

# Fallback when PYPE_SNAPSHOT_REGISTRY is unset.  The same path on a worker,
# where cloud-init writes the registry the coordinator seeded.
_DEFAULT_SNAPSHOT_REGISTRY: str = "/var/lib/pype/snapshot_registry.json"

# `_volume_size`'s default 15% margin covers a destination whose allocation may
# differ from the source. Compaction has measured exactly what it will copy, so
# it needs only enough slack for filesystem variance; at 15% a nominally 1 GB
# bin held about 0.6 GB of data and nothing ever merged.
_COMPACT_BUFFER: float = 0.02


class _NothingToDo(Exception):
    """Internal signal: unwind compaction's setup without reporting a failure."""

# Worker-side state.  Not /tmp: cloud-init's write_files stage and its runcmd
# stage are minutes apart, and a file staged in /tmp did not survive between
# them — which is how a worker ended up running no init script at all.  These
# also have to outlive the job, since the coordinator reads the exit code after
# the fact.  /var/lib/pype is created and chowned to ubuntu by the init script.
_WORKER_STATE_DIR: str = "/var/lib/pype"
_MARKER_MODULES_READY: str = f"{_WORKER_STATE_DIR}/modules_ready"
_MARKER_JOB_STARTED: str = f"{_WORKER_STATE_DIR}/job_started"
_MARKER_EXIT_CODE: str = f"{_WORKER_STATE_DIR}/exit_code"

# One place for the SSH options every call here needs.  UserKnownHostsFile is
# not laziness about host keys: Scaleway recycles public IPs, so a stale entry
# makes ssh refuse the connection outright (StrictHostKeyChecking=no permits a
# *new* key, never a changed one), and the coordinator then cannot reach its
# own worker.  These instances live minutes and authenticate with a keypair
# this run generated for itself.
_SSH_OPTS: tuple[str, ...] = (
    "-o",
    "StrictHostKeyChecking=no",
    "-o",
    "UserKnownHostsFile=/dev/null",
    "-o",
    "LogLevel=ERROR",
)


def _ssh_argv(key_path: str, extra: tuple[str, ...] = ()) -> list[str]:
    """`ssh -i <key>` with the standard options, plus any extras."""
    return ["ssh", "-i", key_path, *_SSH_OPTS, *extra]


def _ssh_rsh(key_path: str) -> str:
    """The same options as one string, for rsync's -e."""
    return " ".join(["ssh", "-i", key_path, *_SSH_OPTS])


def worker_image_name(base_image_label: str) -> str:
    """Canonical name for a pre-built worker snapshot.

    Example: pype-worker-1.0.0-ubuntu_noble
    """
    return f"pype-worker-{PYPE_SCW_WORKER_VERSION}-{base_image_label}"


# Plain bash — no Python format placeholders; keep ${VAR} as-is.
# Bump PYPE_SCW_WORKER_VERSION above whenever this script changes.
WORKER_INIT_SCRIPT: str = """\
#!/bin/bash
set -euo pipefail
exec > /var/log/pype-init.log 2>&1
echo "[pype-init] started $(date -u)"

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y --no-install-recommends \
    python3 python3-venv python3-pip \
    wget curl ca-certificates \
    util-linux e2fsprogs rsync git bzip2

# SingularityCE
SINGULARITY_VERSION="4.2.1"
UBUNTU_CODENAME=$(lsb_release -cs)
DEB="singularity-ce_${SINGULARITY_VERSION}-${UBUNTU_CODENAME}_amd64.deb"
URL="https://github.com/sylabs/singularity/releases/download/v${SINGULARITY_VERSION}/${DEB}"
echo "[pype-init] installing SingularityCE ${SINGULARITY_VERSION} ..."
wget -q "${URL}" -O /tmp/singularity.deb
apt-get install -y /tmp/singularity.deb
rm /tmp/singularity.deb
echo "[pype-init] singularity: $(singularity --version)"

# Python venv with bio-pype
python3 -m venv /opt/pype-venv
/opt/pype-venv/bin/pip install --upgrade pip --quiet
/opt/pype-venv/bin/pip install git+https://codeberg.org/bio-pype/bio-pype.git

# Runtime dirs (writable by ubuntu)
mkdir -p /opt/sif /var/lib/pype
chown ubuntu:ubuntu /opt/sif /var/lib/pype

# sudoers: allow ubuntu to run mount/umount/mkfs without password
cat > /etc/sudoers.d/pype-worker <<'EOF'
ubuntu ALL=(ALL) NOPASSWD: /bin/mount, /bin/umount, /sbin/mkfs.ext4
EOF
chmod 440 /etc/sudoers.d/pype-worker

# micromamba
curl -Ls https://micro.mamba.pm/api/micromamba/linux-64/latest | tar -xvj bin/micromamba
echo "[pype-init] micromamba: $(micromamba --version)"

echo "[pype-init] done $(date -u)"
touch /var/lib/cloud/pype-worker-ready
"""

SSH_KEY_CANDIDATES: tuple[str, ...] = (
    "~/.ssh/id_ed25519.pub",
    "~/.ssh/id_rsa.pub",
)


def _indent(text: str, spaces: int = 6) -> str:
    """Indent every line, to embed a file body in a cloud-config block."""
    pad = " " * spaces
    return "\n".join(pad + line for line in text.splitlines())


def read_ssh_pubkey() -> str:
    """Return the first SSH public key found, for injection into cloud-init.

    Only used by the `pype queues scaleway` helpers, which hand an instance
    over to a person.  The queue itself generates a throwaway keypair per run
    and never injects the user's key into a worker.
    """
    for candidate in SSH_KEY_CANDIDATES:
        path = Path(candidate).expanduser()
        if path.exists():
            return path.read_text().strip()
    raise PypeError(
        "No SSH public key found (looked for %s). Generate one with "
        "`ssh-keygen -t ed25519`." % ", ".join(SSH_KEY_CANDIDATES)
    )


def bootstrap_cloud_init(ssh_key: str, include_init: bool) -> str:
    """Cloud-config for an instance driven by hand rather than by the queue.

    With include_init the instance provisions itself from the base OS with
    WORKER_INIT_SCRIPT; on a pre-built worker image everything is already
    there and only the key is needed.
    """
    lines = ["#cloud-config", "ssh_authorized_keys:", f"  - {ssh_key}"]
    if include_init:
        lines += [
            "write_files:",
            f"  - path: {_WORKER_INIT_SCRIPT_PATH}",
            "    permissions: '0755'",
            "    content: |",
            _indent(WORKER_INIT_SCRIPT),
            "runcmd:",
            f"  - bash {_WORKER_INIT_SCRIPT_PATH}",
        ]
    return "\n".join(lines) + "\n"


def wait_ssh(
    ip: str,
    key_path: Optional[str] = None,
    timeout: int = 180,
    log: Any = None,
) -> bool:
    """Poll until SSH accepts connections on *ip*.  True if reachable in time.

    key_path is the queue's per-run key; without it the caller's own agent or
    default key is used, which is the `pype queues scaleway spawn` case.
    """
    cmd = ["ssh"]
    if key_path:
        cmd += ["-i", key_path]
    cmd += [
        *_SSH_OPTS,
        "-o",
        "ConnectTimeout=5",
        f"ubuntu@{ip}",
        "true",
    ]
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if (
                subprocess.run(cmd, capture_output=True, timeout=10).returncode
                == 0
            ):
                return True
        except (subprocess.TimeoutExpired, subprocess.SubprocessError) as e:
            if log:
                log.warning(f"SSH readiness check failed for {ip}: {e}")
        time.sleep(5)
    return False


def wait_worker_ready(ip: str, log: Any, timeout: int = 600) -> bool:
    """Poll an instance for WORKER_READY_MARKER, i.e. provisioning finished.

    The queue does this from inside the job script; a hand-driven instance has
    no job script, so the caller waits here instead.
    """
    log.info(
        f"Waiting for provisioning (follow: ssh ubuntu@{ip} tail -f /var/log/pype-init.log)"
    )
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            result = subprocess.run(
                [
                    "ssh",
                    *_SSH_OPTS,
                    "-o",
                    "ConnectTimeout=10",
                    f"ubuntu@{ip}",
                    f"test -f {WORKER_READY_MARKER}",
                ],
                capture_output=True,
                timeout=20,
            )
            if result.returncode == 0:
                return True
        except (subprocess.TimeoutExpired, subprocess.SubprocessError) as e:
            log.warning(f"Ready-marker check failed for {ip}: {e}")
        time.sleep(15)
    return False


# ===========================================================================
# Snapshot registry
# ===========================================================================


class SnapshotRegistry:
    """Local JSON registry mapping paths and program keys to Scaleway snapshot IDs.

    Two key spaces:
      data entries    keyed by file path: "/data/sample.bam"
      program entries keyed by "{profile_name}/programs/{program_key}"

    One process routinely holds more than one of these.  A profile build keeps
    a StorageBackend for its whole run while each snippet it executes builds
    its own inside Command.run(), and the snippet's harvest is what registers
    the built file.  So the file on disk, not any instance's dict, is the
    authority: reads re-read it and writes merge into it.

    Caching the dict at construction instead is what made `pype profiles build`
    fail on the first build of any reference file — the build-level instance
    was still holding the registry as it looked before the harvest, reported
    the result missing, and only a second run (which loaded a file that by then
    contained the entry) appeared to work.
    """

    def __init__(self, path: Path, log: Any = None):
        self.path = path
        self.log = log
        self._mtime_ns: Optional[int] = None
        self._data: dict[str, dict] = {}
        self._refresh()

    def _load(self) -> dict:
        if self.path.exists():
            try:
                return json.loads(self.path.read_text())
            except (json.JSONDecodeError, OSError) as e:
                # Reading as empty is the safe behaviour, but it is never
                # harmless: every program and reference this run needs is in
                # here, and losing them surfaces much later as a missing conda
                # prefix or a re-pulled image.
                if self.log:
                    self.log.log.warning(
                        f"Snapshot registry unreadable at {self.path}: {e}"
                    )
                return {}
        return {}

    def _refresh(self) -> None:
        """Reload if the file changed since this instance last looked at it."""
        try:
            mtime_ns = self.path.stat().st_mtime_ns
        except OSError:
            # Not written yet, or gone.  Keep what we have; a write recreates it.
            return
        if mtime_ns != self._mtime_ns:
            self._data = self._load()
            self._mtime_ns = mtime_ns

    def save(self) -> None:
        """Merge this instance's entries into the file and replace it atomically.

        Merging rather than overwriting is what keeps two instances from
        undoing each other: whole-dict writes meant the last writer to hold a
        stale dict silently dropped everything registered since it loaded.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        merged = self._load()
        merged.update(self._data)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(merged, indent=2))
        os.replace(str(tmp), str(self.path))
        self._data = merged
        try:
            self._mtime_ns = self.path.stat().st_mtime_ns
        except OSError:
            self._mtime_ns = None

    def get(self, key: str) -> Optional[dict]:
        self._refresh()
        return self._data.get(key)

    def put(
        self,
        key: str,
        snapshot_id: str,
        in_snapshot_path: str,
        bind_path: Optional[str] = None,
    ) -> None:
        entry: dict = {
            "snapshot_id": snapshot_id,
            "in_snapshot_path": in_snapshot_path,
        }
        if bind_path:
            entry["bind_path"] = bind_path
        self._refresh()
        self._data[key] = entry
        self.save()

    def merge(self, other: dict) -> None:
        self._refresh()
        self._data.update(other)
        self.save()

    def data(self) -> dict:
        self._refresh()
        return dict(self._data)


# ===========================================================================
# Scaleway API clients  (ported from POC, sudo removed — instance runs as root)
# ===========================================================================


class ScalewayStorageAPI:
    """Volumes and snapshots via the SBS block API (block/v1alpha1)."""

    def __init__(
        self, secret_key: str, zone: str, project_id: Optional[str] = None
    ):
        self.secret_key = secret_key
        self.zone = zone
        self.project_id = project_id

    def _headers(self) -> dict:
        return {
            "X-Auth-Token": self.secret_key,
            "Content-Type": "application/json",
        }

    def _block_request(
        self, method: str, path: str, body: Optional[dict] = None
    ) -> dict:
        url = f"{SCW_BLOCK_BASE}/{self.zone}/{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            url, data=data, headers=self._headers(), method=method
        )
        try:
            with urllib.request.urlopen(req) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raise RuntimeError(
                f"Scaleway Block API {method} {url}: HTTP {exc.code}: "
                f"{exc.read().decode(errors='replace')}"
            ) from exc

    def _instance_request(
        self, method: str, path: str, body: Optional[dict] = None
    ) -> dict:
        url = f"{SCW_INSTANCE_BASE}/{self.zone}/{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            url, data=data, headers=self._headers(), method=method
        )
        try:
            with urllib.request.urlopen(req) as resp:
                return {} if resp.status == 204 else json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            raise RuntimeError(
                f"Scaleway Instance API {method} {url}: HTTP {exc.code}: "
                f"{exc.read().decode(errors='replace')}"
            ) from exc

    def create_volume_from_snapshot(
        self,
        name: str,
        snapshot_id: str,
        retries: int = 5,
        retry_delay: float = 10.0,
    ) -> dict:
        body: dict = {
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
                    time.sleep(min(retry_delay * (1.5**attempt), 60.0))
                else:
                    raise

    def create_empty_volume(self, name: str, size_bytes: int) -> dict:
        body: dict = {
            "name": name,
            "perf_iops": 5000,
            "from_empty": {"size": size_bytes},
        }
        if self.project_id:
            body["project_id"] = self.project_id
        return self._block_request("POST", "volumes", body)

    def get_volume(self, volume_id: str) -> dict:
        return self._block_request("GET", f"volumes/{volume_id}")

    def list_volumes(self, name_prefix: Optional[str] = None) -> list[dict]:
        """Block volumes in the zone, optionally filtered by name prefix.

        Transient volumes are named pype-tmp-*. Terminating an instance from
        the console does not necessarily take its volumes with it.
        """
        return _by_name_prefix(
            _paged(self._block_request, "volumes", "volumes"), name_prefix
        )

    def _get_server_volumes(self, server_id: str) -> dict:
        server = self._instance_request("GET", f"servers/{server_id}")["server"]
        return server.get("volumes", {})

    def attach_volume(self, server_id: str, volume_id: str) -> None:
        current = self._get_server_volumes(server_id)
        next_idx = str(max((int(k) for k in current), default=-1) + 1)
        updated = {k: {"id": v["id"]} for k, v in current.items()}
        updated[next_idx] = {"id": volume_id, "volume_type": "sbs_volume"}
        self._instance_request(
            "PATCH", f"servers/{server_id}", {"volumes": updated}
        )

    def detach_volume(self, server_id: str, volume_id: str) -> None:
        current = self._get_server_volumes(server_id)
        updated = {
            k: {"id": v["id"]}
            for k, v in current.items()
            if v["id"] != volume_id
        }
        self._instance_request(
            "PATCH", f"servers/{server_id}", {"volumes": updated}
        )

    def wait_volume(
        self, volume_id: str, target: str = "available", timeout: int = 300
    ) -> dict:
        deadline = time.time() + timeout
        vol: dict = {}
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

    def create_snapshot(
        self,
        volume_id: str,
        name: str,
        tags: Optional[list[str]] = None,
    ) -> dict:
        body: dict = {"name": name, "volume_id": volume_id}
        if self.project_id:
            body["project_id"] = self.project_id
        if tags:
            # Scaleway tags are a flat list of strings, so key=value pairs are
            # a convention of ours rather than a structure the API knows about.
            body["tags"] = tags
        return self._block_request("POST", "snapshots", body)

    def get_snapshot(self, snapshot_id: str) -> dict:
        return self._block_request("GET", f"snapshots/{snapshot_id}")

    def list_snapshots(
        self,
        name_prefix: Optional[str] = None,
        tags: Optional[list[str]] = None,
    ) -> list[dict]:
        """Snapshots in the zone, optionally filtered by name prefix or tags.

        Tag filtering is server side; the name prefix is applied here because
        the API filters on the whole name.
        """
        extra = "".join(
            f"&tags={urllib.parse.quote(t)}" for t in tags or []
        )
        return _by_name_prefix(
            _paged(self._block_request, "snapshots", "snapshots", extra=extra),
            name_prefix,
        )

    def delete_snapshot(self, snapshot_id: str) -> None:
        self._block_request("DELETE", f"snapshots/{snapshot_id}")

    def wait_snapshot(self, snapshot_id: str, timeout: int = 600) -> dict:
        deadline = time.time() + timeout
        snap: dict = {}
        while time.time() < deadline:
            snap = self.get_snapshot(snapshot_id)
            status = snap.get("status", "")
            if status == "available":
                return snap
            if status == "error":
                raise RuntimeError(
                    f"Snapshot {snapshot_id} entered error state"
                )
            time.sleep(5)
        raise TimeoutError(
            f"Snapshot {snapshot_id}: status={snap.get('status')!r}, waited {timeout}s"
        )


class ScalewayComputeAPI:
    """Scaleway instance lifecycle operations."""

    def __init__(
        self, secret_key: str, zone: str, project_id: Optional[str] = None
    ):
        self.secret_key = secret_key
        self.zone = zone
        self.project_id = project_id

    def _request(
        self, method: str, path: str, body: Optional[dict] = None
    ) -> dict:
        url = f"{SCW_INSTANCE_BASE}/{self.zone}/{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "X-Auth-Token": self.secret_key,
                "Content-Type": "application/json",
            },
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

    def _marketplace_request(
        self, path: str, params: Optional[dict] = None
    ) -> dict:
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

    def list_server_types(self) -> dict[str, dict]:
        """Return dict of instance-type-name → specs (ncpus, ram, gpu, hourly_price, ...)."""
        return self._request("GET", "products/servers").get("servers", {})

    def get_server_availability(self) -> dict[str, str]:
        """Return dict of instance-type-name → availability string.

        Possible values: 'available', 'scarce', 'shortage', 'unknown'.
        """
        data = self._request("GET", "products/servers/availability")
        return {
            name: info.get("availability", "unknown")
            for name, info in data.get("servers", {}).items()
        }

    def find_worker_image(self, name: str) -> Optional[dict]:
        """Return the first private image with exactly this name, or None."""
        from urllib.parse import quote

        data = self._request("GET", f"images?name={quote(name)}&public=false")
        images = [
            img for img in data.get("images", []) if img.get("name") == name
        ]
        return images[0] if images else None

    def find_image(self, label: str, arch: str = "x86_64") -> dict:
        data = self._marketplace_request(
            "local-images",
            params={
                "image_label": label,
                "zone": self.zone,
                "arch": arch,
                "page_size": 100,
            },
        )
        images = data.get("local_images", [])
        if images:
            return images[0]
        raise LookupError(
            f"No marketplace image matching {label!r} in zone {self.zone}."
        )

    def create_server(
        self,
        name: str,
        server_type: str,
        image_id: str,
        user_data: Optional[str] = None,
    ) -> dict:
        body: dict = {
            "name": name,
            "commercial_type": server_type,
            "image": image_id,
        }
        if self.project_id:
            body["project"] = self.project_id
        server = self._request("POST", "servers", body)["server"]
        if user_data:
            ud_url = f"{SCW_INSTANCE_BASE}/{self.zone}/servers/{server['id']}/user_data/cloud-init"
            req = urllib.request.Request(
                ud_url,
                data=user_data.encode(),
                headers={
                    "X-Auth-Token": self.secret_key,
                    "Content-Type": "text/plain",
                },
                method="PATCH",
            )
            with urllib.request.urlopen(req):
                pass
        return server

    def server_action(self, server_id: str, action: str) -> None:
        self._request("POST", f"servers/{server_id}/action", {"action": action})

    def get_server(self, server_id: str) -> dict:
        return self._request("GET", f"servers/{server_id}")["server"]

    def list_servers(self, name_prefix: Optional[str] = None) -> list[dict]:
        """Servers in the zone, optionally filtered by name prefix.

        Used to find workers a coordinator left behind: they are named
        pype-wkr-*, and once the coordinator is gone nothing else knows they
        exist.
        """
        return _by_name_prefix(
            _paged(self._request, "servers", "servers", "per_page"),
            name_prefix,
        )

    def wait_server(
        self, server_id: str, target: str = "running", timeout: int = 300
    ) -> dict:
        deadline = time.time() + timeout
        server: dict = {}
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

    def _wait_available(
        self, path: str, key: str, what: str, timeout: int
    ) -> dict:
        """Poll an instance-API resource until its state is 'available'."""
        deadline = time.time() + timeout
        state = None
        while time.time() < deadline:
            data = self._request("GET", path)[key]
            state = data.get("state")
            if state == "available":
                return data
            if state == "error":
                raise RuntimeError(f"{what} entered error state")
            time.sleep(5)
        raise TimeoutError(
            f"{what}: state={state!r}, not available after {timeout}s"
        )

    def _detach_extra_volumes(
        self, server_id: str, volumes: dict, log: Any
    ) -> None:
        """Leave only the root volume attached; imaging fails otherwise."""
        extra = {idx: vol for idx, vol in volumes.items() if idx != "0"}
        if not extra:
            return
        log.info(f"Detaching {len(extra)} extra volume(s) before imaging")
        try:
            self._request(
                "PATCH",
                f"servers/{server_id}",
                {"volumes": {"0": {"id": volumes["0"]["id"]}}},
            )
        except RuntimeError as e:
            log.warning(f"Could not detach extra volumes: {e}")

    def create_worker_image(
        self, server_id: str, name: str, log: Any, timeout: int = 600
    ) -> str:
        """Snapshot a prepared instance into a named private image.

        Two paths, picked from the root volume type, because Scaleway does not
        accept the same flow on both:

        - Block storage (``sbs_volume`` / ``b_ssd``): the instance must be
          *stopped*, the root volume is snapshotted explicitly, and the image
          is built from that snapshot.  The instance is powered back on after.
        - Local storage (``l_ssd``, the DEV1-* range): the ``backup`` action
          snapshots live through the hypervisor and requires the instance to be
          *running*.  Stopping it first returns HTTP 500.

        Returns the image id.  Name it with worker_image_name() so that
        _initialize_queue finds it on the next run.
        """
        server = self.get_server(server_id)
        volumes = server.get("volumes", {})
        root_vol = volumes.get("0", {})
        arch = server.get("arch", "x86_64")

        if root_vol.get("volume_type", "") in ("b_ssd", "sbs_volume"):
            if server["state"] != "stopped":
                log.info(f"Stopping {server_id} for a clean snapshot")
                self.server_action(server_id, "poweroff")
                self.wait_server(server_id, target="stopped", timeout=120)
            self._detach_extra_volumes(server_id, volumes, log)

            log.info(f"Snapshotting root volume {root_vol['id']}")
            snap_body: dict = {"name": name, "volume_id": root_vol["id"]}
            if self.project_id:
                snap_body["project"] = self.project_id
            snap_id = self._request("POST", "snapshots", snap_body)["snapshot"][
                "id"
            ]
            self._wait_available(
                f"snapshots/{snap_id}",
                "snapshot",
                f"Snapshot {snap_id}",
                timeout,
            )

            log.info(f"Creating image {name!r} from snapshot {snap_id}")
            img_body: dict = {
                "name": name,
                "arch": arch,
                "root_volume": snap_id,
                "public": False,
            }
            if self.project_id:
                img_body["project"] = self.project_id
            img_id = self._request("POST", "images", img_body)["image"]["id"]
            self._wait_available(
                f"images/{img_id}", "image", f"Image {name!r}", timeout
            )
            log.info(
                f"Worker image ready: {img_id}; powering the instance back on"
            )
            self.server_action(server_id, "poweron")
            return img_id

        # Local storage: back up in place, and poll by name because the backup
        # action does not return the image id.
        if server["state"] != "running":
            log.info("Powering on: the backup action needs a running instance")
            self.server_action(server_id, "poweron")
            self.wait_server(server_id, target="running", timeout=180)
        self._detach_extra_volumes(server_id, volumes, log)

        log.info(f"Creating image {name!r} via the backup action")
        self._request(
            "POST",
            f"servers/{server_id}/action",
            {"action": "backup", "name": name},
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            found = self.find_worker_image(name)
            if found is not None and found.get("state") == "available":
                log.info(f"Worker image ready: {found['id']}")
                return found["id"]
            time.sleep(10)
        raise TimeoutError(f"Image {name!r} not available after {timeout}s")


# ===========================================================================
# Volume staging helpers
# ===========================================================================


def _slug(s: str, maxlen: int = 20) -> str:
    """Lowercase hyphen-separated slug safe for cloud resource names."""
    out: list[str] = []
    prev_sep = True
    for ch in s.lower():
        if ch.isalnum():
            out.append(ch)
            prev_sep = False
        elif not prev_sep:
            out.append("-")
            prev_sep = True
    result = "".join(out).rstrip("-")
    return (result or "x")[:maxlen]


def _pype_ts() -> str:
    """Last 8 digits of unix timestamp — unique suffix for ephemeral resource names."""
    return str(int(time.time()))[-8:]


def _select_instance_type(
    server_types: dict[str, dict],
    requirements: dict[str, Any],
    fallback: str,
) -> str:
    """Return the cheapest Scaleway instance type that satisfies requirements.

    Parses ncpu/mem/gpu from requirements (same keys as SLURM/HPC queues).
    Sorts candidates by hourly_price ascending; falls back to (ncpus, ram).
    Returns fallback unchanged if no types are loaded or nothing fits.
    """
    from pype.utils.resource_matcher import parse_mem_to_gb

    if not server_types:
        return fallback

    ncpu_req = int(requirements.get("ncpu", 1))
    mem_gb_req = parse_mem_to_gb(str(requirements.get("mem", "1G")))
    gpu_req = int(requirements.get("gpu", 0))

    candidates: list[tuple] = []
    for type_name, specs in server_types.items():
        ncpus = int(specs.get("ncpus", 0))
        ram_gib = specs.get("ram", 0) / (1024**3)
        gpu = int(specs.get("gpu", 0))
        hourly = float(specs.get("hourly_price", 0) or 0)
        if ncpus >= ncpu_req and ram_gib >= mem_gb_req and gpu >= gpu_req:
            candidates.append((hourly, ncpus, ram_gib, type_name))

    if not candidates:
        return fallback

    candidates.sort()
    return candidates[0][3]


def _paged(
    request: Any,
    path: str,
    key: str,
    size_param: str = "page_size",
    extra: str = "",
) -> list[dict]:
    """Walk a paginated Scaleway list endpoint. `request` is the API's method.

    The instance API spells the page size `per_page`, the block API
    `page_size`.
    """
    out: list[dict] = []
    page = 1
    while True:
        data = request("GET", f"{path}?{size_param}=100&page={page}{extra}")
        batch = data.get(key, [])
        out.extend(batch)
        if len(batch) < 100:
            return out
        page += 1


def _umount(mount: Any, log: Any, context: str = "") -> None:
    """Umount, reporting failure without raising."""
    result = subprocess.run(
        _sudo(["umount", str(mount)]), capture_output=True, text=True
    )
    if result.returncode != 0 and log is not None:
        prefix = f"{context}: " if context else ""
        log.log.warning(f"{prefix}umount {mount} failed: {result.stderr.strip()}")


def _detach_and_delete(
    api: Any,
    server_id: str,
    vol_id: str,
    log: Any = None,
    context: str = "",
    detach: bool = True,
) -> None:
    """Release one volume, best effort, reporting each step that fails.

    Best effort because callers are tearing down: the error being unwound
    matters more than this one. But nothing is silent, since a volume left
    behind only surfaces on the next bill.
    """
    steps = []
    if detach:
        steps.append(("detach", lambda: api.detach_volume(server_id, vol_id)))
    steps += [
        (
            "wait",
            lambda: api.wait_volume(vol_id, target="available", timeout=60),
        ),
        ("delete", lambda: api.delete_volume(vol_id)),
    ]
    for label, action in steps:
        try:
            action()
        except Exception as e:
            if log is not None:
                prefix = f"{context}: " if context else ""
                log.log.warning(f"{prefix}{label} {vol_id} failed: {e}")


def _discard_mounted_volume(
    api: Any,
    server_id: str,
    vol_id: str,
    mount: Any,
    log: Any = None,
    context: str = "",
) -> None:
    """Umount, release and remove the mountpoint of a transient volume."""
    if mount is not None:
        _umount(mount, log, context)
    _detach_and_delete(api, server_id, vol_id, log, context)
    if mount is not None:
        shutil.rmtree(str(mount), ignore_errors=True)


def _by_name_prefix(items: list[dict], prefix: Optional[str]) -> list[dict]:
    """Filter on a name prefix; the API only filters on a whole name."""
    if not prefix:
        return items
    return [i for i in items if (i.get("name") or "").startswith(prefix)]


def _sudo(cmd: list[str]) -> list[str]:
    """Prepend sudo when not running as root."""
    return cmd if os.getuid() == 0 else ["sudo"] + cmd


def _tree_footprint(root: Path) -> tuple[int, int]:
    """(apparent bytes, entry count) for a file or a directory tree.

    The entry count is what `_volume_size` needs to charge for block rounding,
    so it counts every inode the copy will create: files, directories and
    symlinks alike.  Symlinks inside a tree are counted but not sized, which
    is only correct because `stage_program` copies with `symlinks=True`; under
    `copytree`'s dereferencing default each one would become a full copy of
    its target and this would undercount a conda env prefix badly.  A symlink
    given as the root is sized by its target, since that path uses `copy2`.
    """
    if root.is_file():
        return root.stat().st_size, 1
    data, entries = 0, 1  # the root directory itself
    for path in root.rglob("*"):
        entries += 1
        if path.is_symlink():
            continue
        try:
            if path.is_file():
                data += path.stat().st_size
        except OSError:
            # Broken symlink target or a file that vanished mid-walk; it costs
            # an inode (already counted) but no data blocks.
            continue
    return data, entries


# ext4 charges for more than the bytes it stores, and a conda env prefix pays
# all of it: every file rounds up to a 4 KiB block, and the journal is a fixed
# up-front cost.  Sizing on apparent bytes alone is what made a 1.21 GiB env
# overflow a 1.4 GiB volume.  These volumes are also formatted with `-m 0`
# (see _provision_and_mount) because the 5% root reserve buys nothing on a
# single-purpose data volume that is snapshotted and destroyed.
_EXT4_BLOCK_BYTES = 4096
_EXT4_JOURNAL_BYTES = 128 * 1024 * 1024


def _volume_size(
    data_bytes: int, entries: int = 1, buffer: float = 0.15
) -> int:
    """Volume size: data + buffer% + filesystem overhead, min 1 GB (Scaleway floor).

    `entries` is the number of inodes the volume will hold (see
    `_tree_footprint`); each is charged a full block for rounding.
    """
    _100mb = 100 * 1024 * 1024
    _scw_min = 1_000_000_000
    total = (
        data_bytes * (1 + buffer)
        + entries * _EXT4_BLOCK_BYTES
        + _EXT4_JOURNAL_BYTES
    )
    return max(_scw_min, math.ceil(total / _100mb) * _100mb)


def _volume_inodes(entries: int, size_bytes: int) -> Optional[int]:
    """Inode count to format with, or None to keep the mkfs.ext4 default.

    The default ratio (one inode per 16 KiB) is generous for a SIF volume and
    tight for a tree of small files, where running out of inodes reports the
    same ENOSPC as running out of blocks.  Only ever raises the count: asking
    for fewer than the default would save a little inode table at the cost of
    a hard ceiling if the estimate is low.
    """
    default = size_bytes // 16384
    wanted = int(entries * 1.5) + 1024
    return wanted if wanted > default else None


def _get_disk_devices() -> set[str]:
    result = subprocess.run(
        ["lsblk", "-J", "-d", "-o", "NAME,TYPE"],
        capture_output=True,
        text=True,
        check=True,
    )
    return {
        bd["name"]
        for bd in json.loads(result.stdout).get("blockdevices", [])
        if bd["type"] == "disk"
    }


def _wait_new_device(before: set[str], timeout: int = 60) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        new = _get_disk_devices() - before
        if new:
            return f"/dev/{new.pop()}"
        time.sleep(1)
    raise TimeoutError(f"No new block device appeared after {timeout}s")


def _restore_and_mount(
    api: ScalewayStorageAPI,
    server_id: str,
    snapshot_id: str,
    vol_name: str,
    mountpoint: Path,
) -> tuple[str, str]:
    """CoW-restore snapshot → volume → attach → mount read-only. Returns (volume_id, device)."""
    vol = api.create_volume_from_snapshot(vol_name, snapshot_id)
    vol_id = vol["id"]
    api.wait_volume(vol_id)
    before = _get_disk_devices()
    api.attach_volume(server_id, vol_id)
    device = _wait_new_device(before)
    mountpoint.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        _sudo(["mount", "-o", "ro", device, str(mountpoint)]), check=True
    )
    return vol_id, device


def _provision_and_mount(
    api: ScalewayStorageAPI,
    server_id: str,
    vol_name: str,
    size_bytes: int,
    mountpoint: Path,
    inodes: Optional[int] = None,
) -> tuple[str, str]:
    """Create empty volume → attach → format ext4 → mount rw. Returns (volume_id, device)."""
    vol = api.create_empty_volume(vol_name, size_bytes)
    vol_id = vol["id"]
    api.wait_volume(vol_id)
    before = _get_disk_devices()
    api.attach_volume(server_id, vol_id)
    device = _wait_new_device(before)
    # Set the ext4 root dir owner to the calling user so writes work without sudo.
    uid, gid = os.getuid(), os.getgid()
    # -m 0: the 5% root reserve exists to keep a system disk writable and
    # unfragmented.  These volumes are written once, snapshotted and destroyed,
    # so the reserve is pure loss — and loss the caller cannot see, since it
    # sizes the volume from the data it intends to write.
    mkfs = ["mkfs.ext4", "-F", "-m", "0"]
    if inodes is not None:
        mkfs += ["-N", str(inodes)]
    subprocess.run(_sudo(mkfs + [device]), check=True, capture_output=True)
    mountpoint.mkdir(parents=True, exist_ok=True)
    subprocess.run(_sudo(["mount", device, str(mountpoint)]), check=True)
    subprocess.run(
        _sudo(["chown", f"{uid}:{gid}", str(mountpoint)]), check=True
    )
    return vol_id, device


def _snapshot_and_detach(
    api: ScalewayStorageAPI,
    server_id: str,
    vol_id: str,
    snap_name: str,
    tags: Optional[list[str]] = None,
) -> str:
    """Detach volume, snapshot it, delete volume. Returns snapshot_id.

    Tags are set at creation rather than patched afterwards, so a snapshot is
    never briefly untagged: anything found by tag would otherwise be able to
    miss it.
    """
    api.detach_volume(server_id, vol_id)
    api.wait_volume(vol_id)
    snap = api.create_snapshot(vol_id, snap_name, tags=tags)
    api.wait_snapshot(snap["id"])
    api.delete_volume(vol_id)
    return snap["id"]


def _get_instance_id() -> str:
    try:
        with urllib.request.urlopen(SCW_METADATA_URL, timeout=5) as resp:
            return json.loads(resp.read())["id"]
    except Exception as exc:
        raise RuntimeError(
            f"Cannot reach Scaleway metadata endpoint: {exc}"
        ) from exc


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
        # Naming context.  On a worker the coordinator supplies it through
        # cloud-init env vars; on the coordinator itself nothing sets them, so
        # a profile build used to name every snapshot pype-out-unknown-000000-
        # step-*.  The in-process build context fills that gap and takes
        # precedence, since it describes what this process is doing now.
        ctx = get_build_context()
        self._workflow_slug = _slug(
            ctx.get("workflow")
            or os.environ.get("PYPE_SCW_WORKFLOW_SLUG", "default")
        )
        self._profile_slug = _slug(
            ctx.get("profile")
            or os.environ.get("PYPE_SCW_PROFILE_SLUG", "unknown")
        )
        self._step_label = _slug(
            ctx.get("step") or os.environ.get("PYPE_SCW_STEP_LABEL", "step"),
            16,
        )
        self._run_fingerprint = str(
            ctx.get("run")
            or os.environ.get("PYPE_SCW_RUN_FINGERPRINT", "000000")
        )[:6]

        self._storage_api = ScalewayStorageAPI(
            self._secret_key, self._zone, self._project_id
        )
        self._server_id = _get_instance_id()

        registry_path = Path(
            PYPE_SNAPSHOT_REGISTRY or _DEFAULT_SNAPSHOT_REGISTRY
        )
        self._registry = SnapshotRegistry(registry_path, log=self.log)

        self._lower_dirs: list[str] = (
            []
        )  # accumulated across prepare_inputs + restore_program
        self._mounts: list[str] = (
            []
        )  # dirs to umount in cleanup (reverse order)
        self._vol_ids: list[str] = []  # CoW volumes to detach+delete in cleanup
        self._upper_dir: Optional[str] = None
        self._work_dir: Optional[str] = None
        # Original paths of snapshotted programs.  The merged-side path is computed
        # in prepare_outputs once we know where the overlayfs is mounted.
        self._bind_paths: list[str] = []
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
            except Exception as e:
                self.log.log.warning(f"atexit cleanup failed: {e}")

    # --- Volume manifest: coordinator reads this after rsync to delete stranded volumes ---

    def _manifest_path(self) -> Optional[Path]:
        if hasattr(self.log, "__path__"):
            return Path(self.log.__path__) / "volume_manifest.json"
        return None

    def _manifest_add(self, vol_id: str, purpose: str) -> None:
        path = self._manifest_path()
        if path is None:
            return
        data = self._manifest_read()
        data[vol_id] = {"purpose": purpose, "ts": time.time()}
        try:
            path.write_text(json.dumps(data, indent=2))
        except OSError as e:
            self.log.log.warning(f"Failed to write volume manifest: {e}")

    def _manifest_remove(self, vol_id: str) -> None:
        path = self._manifest_path()
        if path is None:
            return
        data = self._manifest_read()
        data.pop(vol_id, None)
        try:
            path.write_text(json.dumps(data, indent=2))
        except OSError as e:
            self.log.log.warning(f"Failed to write volume manifest: {e}")

    def _discard_volume(self, vol_id: str, mount: Path) -> None:
        """Release a transient volume after a failed write."""
        _discard_mounted_volume(
            self._storage_api, self._server_id, vol_id, mount, self.log, "discard"
        )
        self._manifest_remove(vol_id)

    def _manifest_read(self) -> dict:
        path = self._manifest_path()
        if path is None or not path.exists():
            return {}
        try:
            return json.loads(path.read_text())
        except (json.JSONDecodeError, OSError) as e:
            # This manifest is how the coordinator finds volumes a worker left
            # attached.  Unreadable means they are never reclaimed, and the
            # only symptom is the bill.
            self.log.log.warning(f"Volume manifest unreadable at {path}: {e}")
            return {}

    def prepare_inputs(
        self, inputs: list[str], overlay_volumes: list[OverlayVolume]
    ) -> None:
        """Restore input snapshots as read-only lower dirs; add input OverlayVolumes."""
        snap_to_inputs: dict[str, list[str]] = {}
        for inp in inputs:
            entry = self._registry.get(inp)
            if entry is None:
                self.log.log.warning(
                    f"Input not in registry, using real path: {inp}"
                )
                continue
            snap_to_inputs.setdefault(entry["snapshot_id"], []).append(inp)

        for snap_id, paths in snap_to_inputs.items():
            lower = Path(tempfile.mkdtemp(prefix="cow-lower-"))
            vol_id, _ = _restore_and_mount(
                self._storage_api,
                self._server_id,
                snap_id,
                f"pype-tmp-input-{_pype_ts()}",
                lower,
            )
            self._vol_ids.append(vol_id)
            self._manifest_add(vol_id, "input")
            self._mounts.append(str(lower))
            self._lower_dirs.append(str(lower))

            for inp in paths:
                p = Path(inp)
                parent = str(p.parent)
                odir = str(p) if parent in ("/", "") else parent
                overlay_volumes.append(
                    OverlayVolume(
                        path=inp,
                        original_dir=odir,
                        scratch_dir="",  # backfilled by prepare_outputs
                        bind_file="",  # backfilled by prepare_outputs once merged_dir is known
                        harvest=False,
                    )
                )

    # Namespace types whose artifact is staged into a snapshot by
    # pull_profile_images, and so must be restorable here.  A path@ or
    # env_module@ program has nothing to restore and never will.
    _STAGED_NAMESPACES = ("docker", "conda")

    def restore_program(
        self,
        profile_name: str,
        program_key: str,
        namespace_type: Optional[str] = None,
    ) -> None:
        """Restore program snapshot as an additional lower dir for the overlayfs."""
        reg_key = f"{profile_name}/programs/{program_key}"
        entry = self._registry.get(reg_key)
        if entry is None:
            if namespace_type in self._STAGED_NAMESPACES:
                # Nothing on this instance can supply the artifact: the env or
                # image exists only in a snapshot, and without it the job dies
                # further along as an unrelated-looking error (micromamba
                # reporting a prefix that does not exist).  Fail here, naming
                # the key that is actually missing.
                raise PypeError(
                    f"No snapshot registered for {reg_key} "
                    f"({namespace_type} namespace). The worker cannot restore "
                    f"it, and {program_key} will not be available. Run "
                    f"'pype profiles build' for this profile, and check that "
                    f"the registry it writes is the one the queue seeds."
                )
            self.log.log.debug(
                f"No registry entry for {reg_key} "
                f"(namespace {namespace_type or 'unknown'}), nothing to restore"
            )
            return

        lower = Path(tempfile.mkdtemp(prefix="cow-prog-lower-"))
        vol_id, _ = _restore_and_mount(
            self._storage_api,
            self._server_id,
            entry["snapshot_id"],
            f"pype-tmp-prog-{_pype_ts()}",
            lower,
        )
        self._vol_ids.append(vol_id)
        self._manifest_add(vol_id, f"prog:{_slug(program_key, 16)}")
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
        outputs: list[str],
        output_harvest: dict[str, bool],
        overlay_volumes: list[OverlayVolume],
    ) -> None:
        """Provision scratch volume; mount overlayfs; build OverlayVolumes.

        All snippet writes land on a dedicated scratch block volume (sized by
        SCW_SCRATCH_SIZE_GB, default 500 GB) — never on the 20 GB root disk.
        The overlayfs is mounted at {scratch_mount}/merged/, which is NOT a
        descendant of /tmp, so /tmp can be overlaid without string-replacement
        conflicts (large tool temp files go to scratch too).
        """
        dir_to_outputs: dict[str, list[str]] = {}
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
            self._storage_api,
            self._server_id,
            f"pype-tmp-scratch-{_pype_ts()}",
            scratch_size_bytes,
            scratch_mount,
        )
        self._scratch_vol_id = scratch_vol_id
        self._scratch_mount = scratch_mount
        self._mounts.append(str(scratch_mount))
        self._vol_ids.append(scratch_vol_id)
        self._manifest_add(scratch_vol_id, "scratch")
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
            _sudo(
                [
                    "mount",
                    "-t",
                    "overlay",
                    "overlay",
                    "-o",
                    (
                        f"lowerdir={lower_str},"
                        f"upperdir={self._upper_dir},"
                        f"workdir={self._work_dir}"
                    ),
                    str(merged_dir),
                ]
            ),
            check=True,
        )
        self._mounts.append(str(merged_dir))

        # Bind-mount snapshotted programs at their original paths.
        # merged_dir is now known, so we can resolve the source path.
        for bind_path in self._bind_paths:
            merged_path = merged_dir / bind_path.lstrip("/")
            if merged_path.exists():
                Path(bind_path).mkdir(parents=True, exist_ok=True)
                subprocess.run(
                    _sudo(["mount", "--bind", str(merged_path), bind_path]),
                    check=True,
                )
                self._mounts.append(bind_path)
                self.log.log.info(f"Bind-mounted {merged_path} → {bind_path}")

        # Create per-odir scratch subdirs so add_volume can derive the correct
        # container bind path as /var/lib/pype/RANDOM/odir_{i}/{output_name}.
        odir_to_scratch: dict[str, str] = {}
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
                    (scratch_dir_path / out_path.name).mkdir(
                        parents=True, exist_ok=True
                    )
                # bind_file mirrors what add_volume derives for container runs:
                # scratch_dir/out_name — valid for both local_run and docker_run.
                overlay_volumes.append(
                    OverlayVolume(
                        path=out,
                        original_dir=odir,
                        scratch_dir=scratch_dir,
                        bind_file=str(scratch_dir_path / out_path.name),
                        harvest=True,
                    )
                )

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
            self.log.log.info(
                f"Bind-mounted input dir {merged_p} → {original_p}"
            )

    def harvest(self, upper: Path, original_dir: Path) -> None:
        """Snapshot the overlayfs upper layer; write snapshot_registry.json to log subdir.

        Nothing is copied back to the original paths, on a worker or on the
        coordinator: the snapshot plus its registry entry *is* the record, and
        every consumer reaches it through the backend — `check_outputs` for
        existence, `prepare_inputs` for a bind mount at the original path.  A
        caller that stats the filesystem instead will not find these files.
        """
        output_files = [f for f in upper.rglob("*") if f.is_file()]
        if not output_files:
            self.log.log.info("Nothing in upper layer to harvest")
            return

        total_bytes = sum(f.stat().st_size for f in output_files)
        # Every file lands under its full original path, so the parent
        # directories are inodes too; count the whole upper tree, not just the
        # files being copied.
        _, entry_count = _tree_footprint(upper)
        ts = _pype_ts()

        vol_size = _volume_size(total_bytes, entry_count)
        mount = Path(tempfile.mkdtemp(prefix="cow-harvest-"))
        vol_id, _ = _provision_and_mount(
            self._storage_api,
            self._server_id,
            f"pype-tmp-harvest-{ts}",
            vol_size,
            mount,
            inodes=_volume_inodes(entry_count, vol_size),
        )
        self._manifest_add(vol_id, "harvest")

        # Store each file at its full original path within the snapshot volume so that
        # when the snapshot is later restored as a lower dir the merged view exposes
        # the file at merged_dir/home/ubuntu/data/ref/.../filename — exactly where
        # the input bind-mount code looks for it.
        path_map: dict[str, str] = {}  # original_path → in_snap_path
        try:
            for f in output_files:
                rel = f.relative_to(upper)
                original_path = str(original_dir / rel)
                in_snap = original_path.lstrip("/")
                dest = mount / in_snap
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(f), str(dest))
                path_map[original_path] = in_snap

            subprocess.run(_sudo(["umount", str(mount)]), check=True)
            snap_name = (
                f"pype-out-{self._profile_slug}-{self._run_fingerprint}"
                f"-{self._step_label}-{ts}"
            )
            snap_id = _snapshot_and_detach(
                self._storage_api, self._server_id, vol_id, snap_name
            )
        except Exception:
            self._discard_volume(vol_id, mount)
            raise
        self._manifest_remove(vol_id)

        entries: dict[str, dict] = {
            original_path: {"snapshot_id": snap_id, "in_snapshot_path": in_snap}
            for original_path, in_snap in path_map.items()
        }

        # Write directly to the local registry (coordinator and worker both need this).
        for original_path, entry in entries.items():
            self._registry.put(
                original_path, entry["snapshot_id"], entry["in_snapshot_path"]
            )

        # Write snapshot_registry.json to the log subdir so the coordinator can rsync it
        # (_on_job_terminal merges it into the working registry after each completed step).
        if hasattr(self.log, "__path__"):
            snap_reg_path = Path(
                SnippetLogDir(str(self.log.__path__)).snapshot_registry
            )
            existing: dict = {}
            if snap_reg_path.exists():
                try:
                    existing = json.loads(snap_reg_path.read_text())
                except json.JSONDecodeError as e:
                    self.log.log.warning(
                        f"Failed to read snapshot registry, overwriting: {e}"
                    )
            existing.update(entries)
            snap_reg_path.write_text(json.dumps(existing, indent=2))

        self.log.log.info(
            f"Harvested {len(entries)} output file(s) → snapshot {snap_id}"
        )

    def check_outputs(self, paths: list[str]) -> dict[str, Optional[int]]:
        """Return {path: size_in_bytes} for files found in snapshots, {path: None} for missing.

        Groups paths by snapshot_id so each snapshot is mounted at most once.
        """
        from collections import defaultdict

        snap_to_paths: dict[str, list[str]] = defaultdict(list)
        result: dict[str, Optional[int]] = {}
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
                    self._storage_api,
                    self._server_id,
                    snap_id,
                    f"pype-tmp-check-{_pype_ts()}",
                    mount,
                )
                for path in snap_paths:
                    entry = self._registry.get(path)
                    in_snap = (
                        entry["in_snapshot_path"].lstrip("/")
                        if entry
                        else path.lstrip("/")
                    )
                    local = mount / in_snap
                    result[path] = (
                        local.stat().st_size if local.exists() else None
                    )
            finally:
                _umount(mount, self.log, "check_outputs")
                if vol_id:
                    _detach_and_delete(
                        self._storage_api,
                        self._server_id,
                        vol_id,
                        self.log,
                        "check_outputs",
                    )
                shutil.rmtree(str(mount), ignore_errors=True)

        return result

    def cleanup(self) -> None:
        """Umount all mounts in reverse order; detach and delete all block volumes.

        Resets per-execution state so the instance can be reused across snippets.
        """
        self._cleaned_up = True
        for mnt in reversed(self._mounts):
            result = subprocess.run(
                _sudo(["umount", mnt]), capture_output=True, text=True
            )
            if result.returncode != 0:
                self.log.log.warning(
                    f"umount {mnt} failed: {result.stderr.strip()}"
                )
        for vol_id in self._vol_ids:
            _detach_and_delete(
                self._storage_api, self._server_id, vol_id, self.log, "cleanup"
            )
            self._manifest_remove(vol_id)
        self._mounts.clear()
        self._vol_ids.clear()
        self._lower_dirs.clear()
        self._bind_paths.clear()
        self._upper_dir = None
        self._work_dir = None
        self._merged_dir = None
        self._scratch_vol_id = None
        self._scratch_mount = None

    def prepare_build(
        self, paths: list[str], program_keys: Optional[list[str]] = None
    ) -> None:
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
        # Keyed by the build path each snapshot belongs to: with more than one
        # build path (the singularity cache and the conda env dir) a flat list
        # would stack conda envs under /opt/sif and SIFs under the env dir.
        prog_lower_dirs: dict[str, list[str]] = {p: [] for p in paths}
        for prog_key in program_keys or []:
            entry = self._registry.get(prog_key)
            if entry is None:
                continue
            in_snap_path = entry["in_snapshot_path"]
            # Find which overlay path owns this program artifact.
            matched_path = next(
                (
                    p
                    for p in paths
                    if in_snap_path.lstrip("/").startswith(p.lstrip("/"))
                ),
                None,
            )
            if matched_path is None:
                self.log.log.debug(
                    f"Program {prog_key} not under any build path, skipping"
                )
                continue
            lower = Path(tempfile.mkdtemp(prefix="cow-prog-build-lower-"))
            try:
                vol_id, _ = _restore_and_mount(
                    self._storage_api,
                    self._server_id,
                    entry["snapshot_id"],
                    f"pype-tmp-prog-build-{_pype_ts()}",
                    lower,
                )
            except Exception as e:
                self.log.log.warning(
                    f"Failed to restore {prog_key} for build: {e}"
                )
                shutil.rmtree(lower, ignore_errors=True)
                continue
            self._vol_ids.append(vol_id)
            self._manifest_add(vol_id, f"prog-build:{_slug(prog_key, 16)}")
            self._mounts.append(str(lower))
            # The snapshot stores artifacts at their full path relative to root
            # (e.g. opt/sif/docker/.../htslib.sif).  The overlayfs lowerdir for
            # /opt/sif must point to lower/opt/sif so the SIF appears at the right path.
            lower_sub = lower / matched_path.lstrip("/")
            if lower_sub.exists():
                prog_lower_dirs[matched_path].append(str(lower_sub))
                self.log.log.info(f"Restored {prog_key} as build lower dir")
            else:
                self.log.log.warning(
                    f"Expected {lower_sub} missing in snapshot for {prog_key}"
                )

        # Provision scratch volume for upper/work dirs.
        scratch_size_bytes = _DEFAULT_SCRATCH_SIZE_GB * 1_000_000_000
        scratch_mount = Path(tempfile.mkdtemp(prefix="pype-profile-scratch-"))
        scratch_vol_id, _ = _provision_and_mount(
            self._storage_api,
            self._server_id,
            f"pype-tmp-profile-scratch-{_pype_ts()}",
            scratch_size_bytes,
            scratch_mount,
        )
        self._scratch_vol_id = scratch_vol_id
        self._scratch_mount = scratch_mount
        self._mounts.append(str(scratch_mount))
        self._vol_ids.append(scratch_vol_id)
        self._manifest_add(scratch_vol_id, "profile-scratch")

        for i, path in enumerate(paths):
            path_obj = Path(path)
            path_obj.mkdir(parents=True, exist_ok=True)
            upper = scratch_mount / f"upper_{i}"
            work = scratch_mount / f"work_{i}"
            upper.mkdir()
            work.mkdir()
            # Lower dir stack: this path's program snapshots (highest
            # priority) + the original path.
            lower_str = ":".join(prog_lower_dirs[path] + [path])
            subprocess.run(
                _sudo(
                    [
                        "mount",
                        "-t",
                        "overlay",
                        "overlay",
                        "-o",
                        f"lowerdir={lower_str},upperdir={upper},workdir={work}",
                        str(path_obj),
                    ]
                ),
                check=True,
            )
            self._mounts.append(str(path_obj))

        self.log.log.info(
            f"Profile scratch {scratch_vol_id} ({_DEFAULT_SCRATCH_SIZE_GB} GB) mounted; "
            f"overlayfs over {len(paths)} path(s) with "
            f"{sum(len(v) for v in prog_lower_dirs.values())} program lower dir(s)"
        )

    def stage_program(
        self, profile_name: str, program_key: str, artifact_path: Path
    ) -> None:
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
            self.log.log.warning(
                f"Artifact not found, skipping stage: {artifact_path}"
            )
            return

        size_bytes, entries = _tree_footprint(artifact_path)
        if artifact_path.is_file():
            bind_path = str(artifact_path.parent)
        else:
            bind_path = str(artifact_path)

        # Preserve full path relative to root so overlayfs exposes it at the
        # original absolute path through /mnt/merged (e.g. opt/sif/docker/...).
        rel = artifact_path.relative_to("/")
        in_snap_path = str(artifact_path)
        ts = _pype_ts()

        vol_size = _volume_size(size_bytes, entries)
        mount = Path(tempfile.mkdtemp(prefix="cow-prog-"))
        vol_id, _ = _provision_and_mount(
            self._storage_api,
            self._server_id,
            f"pype-tmp-stage-{ts}",
            vol_size,
            mount,
            inodes=_volume_inodes(entries, vol_size),
        )
        self._manifest_add(vol_id, f"stage:{_slug(program_key, 16)}")

        try:
            dest = mount / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if artifact_path.is_file():
                shutil.copy2(str(artifact_path), str(dest))
            else:
                # symlinks=True: a conda env prefix is dense with links
                # (lib/libfoo.so → libfoo.so.1.2).  Dereferencing them copies
                # every target twice over, and the snapshot is bind-mounted
                # back at its original path, so the links resolve as they did
                # in the source tree.
                shutil.copytree(
                    str(artifact_path), str(dest), symlinks=True
                )

            subprocess.run(_sudo(["umount", str(mount)]), check=True)
            snap_name = f"pype-prof-{self._workflow_slug}-{_slug(profile_name)}-{_slug(program_key)}"
            snap_id = _snapshot_and_detach(
                self._storage_api, self._server_id, vol_id, snap_name
            )
        except Exception:
            # Nothing tracks this volume in self._vol_ids (it is meant to live
            # only until the snapshot exists), so cleanup() would not reclaim
            # it and it would stay attached to the instance.
            self._discard_volume(vol_id, mount)
            raise
        self._manifest_remove(vol_id)

        self._registry.put(reg_key, snap_id, in_snap_path, bind_path)
        self.log.log.info(
            f"Staged {reg_key} → snapshot {snap_id} (bind: {bind_path})"
        )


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

    def get_stats(self) -> dict[str, Any]:
        current = self.get_current_queue_count()
        return {
            "current_jobs": current,
            "max_jobs": self._max_jobs,
            "available_slots": self._max_jobs - current,
            "pct_full": (
                100.0 * current / self._max_jobs if self._max_jobs > 0 else 0
            ),
        }


# ===========================================================================
# Command handler  (cancel-only; submission is handled directly by ScalewayQueue)
# ===========================================================================


class ScalewayCommandHandler(QueueCommandHandler):
    """Scaleway-specific handler: cancel via server terminate action."""

    def __init__(
        self,
        compute_api: ScalewayComputeAPI,
        max_jobs: int,
        log: Any = None,
    ):
        self._compute_api = compute_api
        self.quota_mgr = ScalewayQuotaManager(max_jobs)
        self.log = log
        # Set by ScalewayQueue once it has them: how to reach a job's instance.
        # Absent for the listener daemon, which has no queue and so no live
        # jobs to fetch from.
        self._instance_lookup: Optional[Any] = None
        self._ssh_key_path: Optional[str] = None

    def attach_instances(self, lookup: Any, ssh_key_path_getter: Any) -> None:
        """Let log fetches find a job's instance.  Called by the queue."""
        self._instance_lookup = lookup
        self._ssh_key_path = ssh_key_path_getter

    def _fetch_remote_logs(
        self,
        task_id: str,
        job_data: dict[str, Any],
        log_path: str,
        log_lines: Optional[int] = None,
    ) -> Optional[str]:
        """Read the log off the instance still running the job.

        The worker writes stdout and stderr at the same absolute path the
        coordinator will later rsync them to, so only the address is needed.
        Runs on the command thread, so it never delays the main loop, and only
        when somebody asks — unlike a permanent tail, which cost two SSH
        processes per instance and was read by nothing.
        """
        if self._instance_lookup is None:
            return None
        info = self._instance_lookup(task_id)
        key_path = self._ssh_key_path() if self._ssh_key_path else None
        if not info or not info.get("ip") or not key_path:
            return None
        tail = f"tail -n {int(log_lines)}" if log_lines else "cat"
        try:
            result = subprocess.run(
                _ssh_argv(
                    key_path,
                    (
                        "-o",
                        "ConnectTimeout=5",
                        f"ubuntu@{info['ip']}",
                        f"{tail} {shlex.quote(log_path)} 2>/dev/null",
                    ),
                ),
                capture_output=True,
                text=True,
                timeout=30,
            )
        except Exception as e:
            if self.log:
                self.log.log.warning(
                    f"Could not fetch {log_path} from {info.get('ip')}: {e}"
                )
            return None
        if result.returncode != 0:
            if self.log:
                self.log.log.warning(
                    f"Could not fetch {log_path} from {info.get('ip')}: "
                    f"{result.stderr.strip()}"
                )
            return None
        return result.stdout

    def coordinator_host_info(self) -> dict[str, Any]:
        """Name this instance the way the Scaleway console does.

        There is no scheduler job id here, and a hostname does not locate an
        instance in the console, so without this a cloud coordinator cannot be
        matched to the machine it is billing. Raises when the metadata endpoint
        is unreachable, which the caller treats as "no cloud identity" rather
        than as a failure: the coordinator is provisioned outside pype
        (_build_cloud_init only ever configures job instances) and need not be
        a Scaleway instance at all.

        Hostname and pid come from the caller's defaults, so they are recorded
        either way.
        """
        return {"instance_id": _get_instance_id()}

    def submit_job(
        self,
        command: str,
        requirements: dict[str, Any],
        run_id: Optional[str] = None,
        queue_deps: Optional[list[str]] = None,
    ) -> Optional[str]:
        raise NotImplementedError("Use ScalewayQueue._submit_job directly")

    def check_job_status(self, queue_id: str) -> tuple[str, Optional[str]]:
        return ("unknown", None)

    def get_all_job_states(
        self, queue_ids: list[str]
    ) -> dict[str, tuple[str, Optional[str]]]:
        return {qid: ("unknown", None) for qid in queue_ids}

    def _cancel_job_impl(self, queue_id: str) -> bool:
        try:
            self._compute_api.server_action(queue_id, "terminate")
            return True
        except Exception as e:
            # A cancel that quietly fails leaves an instance running and
            # billing for the rest of the day.
            if self.log:
                self.log.log.warning(
                    f"Failed to terminate instance {queue_id}: {e}"
                )
            return False

    def cancel_jobs(self, queue_ids: list[str]) -> bool:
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
        runtime_file = PipelineLogDir(root_dir).runtime_yaml

        self._secret_key = os.environ["SCW_SECRET_KEY"]
        self._project_id = os.environ.get("SCW_DEFAULT_PROJECT_ID")
        self._zone = os.environ["SCW_DEFAULT_ZONE"]
        self._server_type = os.environ.get("SCW_SERVER_TYPE", "DEV1-S")
        self._image_label = DEFAULT_IMAGE_LABEL

        self._compute_api = ScalewayComputeAPI(
            self._secret_key, self._zone, self._project_id
        )
        self._storage_api = ScalewayStorageAPI(
            self._secret_key, self._zone, self._project_id
        )
        handler = ScalewayCommandHandler(
            self._compute_api, MAX_JOBS_IN_QUEUE, log=log
        )
        super().__init__(
            log, runtime_file, handler=handler, poll_interval=POLL_INTERVAL
        )

        # run_id → {server_id, ip, log_path, local_log_dir, last_ssh_ok_at}
        self._instance_info: dict[str, dict] = {}
        # The handler serves log requests on the command thread and needs to
        # reach a running job's instance.  The key path is passed as a getter
        # because it is generated later, in _initialize_queue.
        handler.attach_instances(
            self._instance_info.get, lambda: self._ssh_key_path
        )
        atexit.register(self._terminate_instances_atexit)
        # Working registry: snapshot IDs accumulated from completed steps; persisted
        # alongside pipeline_runtime.yaml so resume picks up where it left off.
        self._working_registry_path = os.path.join(
            root_dir, "snapshot_registry.json"
        )
        self._working_registry: dict = self._load_working_registry()
        self._save_working_registry()
        self._ssh_key_path: Optional[str] = None
        self._ssh_pub_key: Optional[str] = None
        self._image_id: Optional[str] = None
        self._using_prebuilt_image: bool = False
        # Fetched at _initialize_queue time.
        self._server_types: dict[str, dict] = {}
        # Computed at _initialize_queue time.
        self._workflow_slug: str = "default"
        self._run_fingerprint: str = "000000"

    def _read_registry_file(self, path: str, label: str) -> dict:
        if not os.path.exists(path):
            return {}
        try:
            return json.loads(Path(path).read_text())
        except (json.JSONDecodeError, OSError) as e:
            self.log.log.warning(f"Failed to load {label} at {path}: {e}")
            return {}

    def _load_working_registry(self) -> dict:
        """Seed from the profile build's registry, then this run's own harvests.

        Two registries, two questions.  PYPE_SNAPSHOT_REGISTRY is machine-level
        and durable: the programs and reference files `pype profiles build`
        produced, shared by every pipeline on this coordinator.  The run-local
        file accumulates the outputs *this* run harvested, and is kept next to
        pipeline_runtime.yaml so a resume picks up where it left off; it is
        per-run on purpose, since two concurrent pipelines writing the same
        output path would otherwise collide in one shared file.

        Only this merged view is seeded into workers, so skipping the first
        file meant no worker ever saw a conda env or SIF staged at build time —
        the job failed later and elsewhere, as a missing conda prefix.

        Run-local wins: a harvested output is newer than anything the build
        recorded.  The key spaces do not overlap anyway (programs are keyed
        "profile/programs/key", data by absolute path).
        """
        build_registry = PYPE_SNAPSHOT_REGISTRY or _DEFAULT_SNAPSHOT_REGISTRY
        merged = self._read_registry_file(
            build_registry, "profile build registry"
        )
        if merged:
            self.log.log.info(
                f"Seeded {len(merged)} registry entr(y/ies) from "
                f"{build_registry}"
            )
        merged.update(
            self._read_registry_file(
                self._working_registry_path, "working registry"
            )
        )
        return merged

    def _save_working_registry(self) -> None:
        try:
            Path(self._working_registry_path).write_text(
                json.dumps(self._working_registry, indent=2)
            )
        except OSError as e:
            self.log.log.warning(f"Failed to save working registry: {e}")

    def _initialize_queue(self) -> None:
        # Workflow slug: basename of PYPE_MODULES path (e.g. "somatic" from ~/pype_modules/somatic).
        pype_modules = os.environ.get("PYPE_MODULES", "").rstrip("/")
        self._workflow_slug = (
            _slug(os.path.basename(pype_modules)) if pype_modules else "default"
        )
        # Run fingerprint: short hash of the log dir path — unique per pipeline invocation.
        self._run_fingerprint = hashlib.md5(
            os.path.dirname(self.log.__path__).encode()
        ).hexdigest()[:6]

        # Generate ephemeral SSH keypair for this run
        key_dir = tempfile.mkdtemp(prefix="scw-ssh-")
        self._ssh_key_path = os.path.join(key_dir, "id_rsa")
        subprocess.run(
            [
                "ssh-keygen",
                "-t",
                "rsa",
                "-b",
                "4096",
                "-f",
                self._ssh_key_path,
                "-N",
                "",
            ],
            check=True,
            capture_output=True,
        )
        with open(self._ssh_key_path + ".pub") as f:
            self._ssh_pub_key = f.read().strip()

        # Fetch the instance type catalogue (replaces PYPE_QUEUE_PARTITIONS_CONFIG).
        try:
            self._server_types = self._compute_api.list_server_types()
            self.log.log.info(
                f"Loaded {len(self._server_types)} Scaleway instance types"
            )
        except Exception as e:
            self.log.log.warning(
                f"Could not load server types, falling back to {self._server_type}: {e}"
            )

        # Use pre-built worker image when available (boots in ~30s vs ~10min init).
        wimg_name = worker_image_name(self._image_label)
        wimg = self._compute_api.find_worker_image(wimg_name)
        if wimg:
            self._image_id = wimg["id"]
            self._using_prebuilt_image = True
            self.log.log.info(
                f"Using pre-built worker image: {wimg_name} ({self._image_id})"
            )
        else:
            self.log.log.warning(
                f"Pre-built worker image '{wimg_name}' not found — "
                f"workers will provision from base OS (~10 min first boot). "
                f"Run: pype queues scaleway save-image <server-id> "
                f"to snapshot a prepared instance for PYPE_SCW_WORKER_VERSION={PYPE_SCW_WORKER_VERSION}"
            )
            self._image_id = self._compute_api.find_image(self._image_label)[
                "id"
            ]
            self._using_prebuilt_image = False

        self.log.log.info(
            f"Scaleway Queue: zone={self._zone}, type={self._server_type}, "
            f"max_instances={MAX_JOBS_IN_QUEUE}"
        )
        self._save_queue_config_to_metadata(
            {
                "zone": self._zone,
                "server_type": self._server_type,
                "max_jobs": MAX_JOBS_IN_QUEUE,
            }
        )
        self._initialize_api_watchers()

    def _terminate_tracked_instances(self, reason: str) -> None:
        """Terminate every instance this queue still knows about.

        Idempotent: each entry is dropped as it goes, so the atexit hook and
        _cleanup_queue cannot fight over the same server, and whichever runs
        second finds nothing to do.
        """
        for run_id, info in list(self._instance_info.items()):
            server_id = info.get("server_id")
            self._instance_info.pop(run_id, None)
            if not server_id:
                continue
            try:
                self._compute_api.server_action(server_id, "terminate")
                self.log.log.info(f"Terminated {server_id} ({reason})")
            except Exception as e:
                self.log.log.warning(
                    f"Failed to terminate {server_id} during {reason}: {e}. "
                    f"Run 'pype queues scaleway terminate <id>' to "
                    f"reclaim it."
                )

    def _terminate_instances_atexit(self) -> None:
        """Last resort for a path that never reaches execute()'s finally.

        An interpreter torn down by an unhandled exception, or a shutdown whose
        cleanup itself was interrupted, would otherwise leave instances running
        and billing with nothing left that knows their ids.
        """
        if not self._instance_info:
            return
        self._terminate_tracked_instances("interpreter exit")

    def _cleanup_queue(self) -> None:
        self._terminate_tracked_instances("queue cleanup")
        if self._ssh_key_path:
            shutil.rmtree(
                os.path.dirname(self._ssh_key_path), ignore_errors=True
            )
        self._cleanup_api_watchers()

    def _submit_job(
        self, run_id: str, job_data: dict[str, Any]
    ) -> Optional[str]:
        command = job_data.get("command", "")
        local_log_dir = self.handler.extract_log_path(command)

        # Derive per-job naming context for the worker's StorageBackend.
        step_label = _slug(job_data.get("name", run_id), 16)
        profile_slug = "unknown"
        if "--profile" in command:
            parts = command.split()
            try:
                idx = parts.index("--profile")
                profile_slug = _slug(Path(parts[idx + 1]).stem, 16)
            except (ValueError, IndexError) as e:
                self.log.log.warning(
                    f"Failed to parse --profile from command for {run_id}: {e}"
                )

        # Select the cheapest instance type that satisfies this snippet's requirements.
        requirements = job_data.get("requirements", {})
        server_type = _select_instance_type(
            self._server_types, requirements, self._server_type
        )

        # Check availability before requesting; bounce back if the type is out of stock.
        try:
            availability = self._compute_api.get_server_availability()
            avail = availability.get(server_type, "available")
            if avail in ("shortage", "unavailable"):
                self.log.log.warning(
                    f"{server_type} not available ({avail}) for {run_id}, "
                    f"will retry next poll cycle"
                )
                return None
        except Exception as e:
            self.log.log.debug(f"Availability check failed (non-fatal): {e}")

        user_data = self._build_cloud_init(
            command, local_log_dir, step_label, profile_slug
        )
        server_name = f"pype-wkr-{self._run_fingerprint}-{_pype_ts()}"

        try:
            server = self._compute_api.create_server(
                server_name, server_type, self._image_id, user_data
            )
            server_id = server["id"]
            self._compute_api.server_action(server_id, "poweron")
        except Exception as e:
            msg = str(e)
            if any(tok in msg for tok in ("quota", "429", "403", "limit")):
                self.log.log.warning(
                    f"Quota or availability error for {server_type} ({run_id}): {msg} — "
                    f"will retry next poll cycle"
                )
                return None
            self.log.log.error(f"Failed to launch instance for {run_id}: {e}")
            return None

        # Everything past poweron is waiting: boot, SSH, two rsyncs.  It used
        # to run here, inside the loop's serial submission pass, so filling ten
        # slots cost about fifteen minutes during which nothing was polled, no
        # completion was noticed, no samples were collected, and finished
        # instances idled at full price.  A thread does the waiting instead.
        info = {
            "server_id": server_id,
            "ip": None,
            "log_path": local_log_dir,
            "local_log_dir": local_log_dir,
            "submitted_at": time.time(),
            "seeded": False,
            "seeded_at": None,
            "provision_error": None,
            "abandoned": False,
        }
        self._instance_info[run_id] = info
        thread = threading.Thread(
            target=self._provision_instance,
            args=(run_id, info),
            daemon=True,
            name=f"scw-provision-{run_id}",
        )
        thread.start()

        self.handler.quota_mgr.allocate()
        self.log.log.info(
            f"Launched instance {server_id} for {run_id}; provisioning"
        )
        return server_id

    def _provision_instance(self, run_id: str, info: dict) -> None:
        """Wait for boot and SSH, seed the instance, start its log streams.

        Runs on its own thread, one per instance.  It mutates only *info*,
        which is queue-local state: the pipeline runtime stays the main loop's
        to write, so the single-writer rule holds without any locking here.
        The loop reads `seeded` and `provision_error` and decides what to do.
        """
        try:
            server = self._compute_api.wait_server(
                info["server_id"], target="running", timeout=180
            )
            ip = server.get("public_ip", {}).get("address")
            if info["abandoned"]:
                return
            info["ip"] = ip
            if not ip:
                info["provision_error"] = "Instance has no public IP"
                return
            if not self._ssh_key_path:
                # No key: nothing can be seeded, and the job script would wait
                # for a marker nobody can touch.
                info["provision_error"] = "No SSH key for this run"
                return
            if not self._wait_ssh(ip):
                info["provision_error"] = (
                    f"SSH not reachable on {ip} after 180s"
                )
                return
            if info["abandoned"]:
                return

            # Sample the cache's mtime *before* the rsync that ships it.
            # Reading it afterwards records anything written in between as
            # already pushed, and since an hour's value is written once,
            # `newest` never moves again and _refresh_carbon_cache never fires:
            # the worker runs the whole hour on the flat fallback while the
            # coordinator holds a real measurement.  Re-pushing a cache the
            # worker already has costs one small rsync; skipping one costs the
            # job's entire carbon record.
            carbon_mtime_before_seed = self._carbon_cache_mtime()
            self._seed_worker_home(ip)
            info["carbon_pushed_at"] = carbon_mtime_before_seed

            info["seeded_at"] = time.time()
            # Seeding proves SSH works.  Without seeding it here, an instance
            # that never answers a *poll* keeps last_ssh_ok_at unset, and the
            # unresponsiveness timeout below is written as `if last_ok and
            # ...` — so the one instance that was never reachable was the one
            # exempt from the check meant to catch it.
            info["last_ssh_ok_at"] = time.time()
            info["seeded"] = True
            self.log.log.info(f"Instance {info['server_id']} ({ip}) seeded")
        except Exception as e:
            # The loop turns this into a failed job; it must never be silent,
            # because the job script would otherwise wait on its ready marker
            # for the lifetime of the run.
            info["provision_error"] = f"Provisioning failed: {e}"
            self.log.log.warning(
                f"Provisioning {info['server_id']} for {run_id} failed: {e}"
            )

    _WORKER_SNAPSHOT_REGISTRY = _DEFAULT_SNAPSHOT_REGISTRY
    # SIF cache path used during pype profiles build on the worker instance.
    # restore_program bind-mounts it from /mnt/merged back to this real path,
    # so singularity finds SIFs here without any path substitution.
    _WORKER_SIF_CACHE = "/opt/sif"

    def _build_cloud_init(
        self,
        command: str,
        log_dir: Optional[str],
        step_label: str = "step",
        profile_slug: str = "unknown",
    ) -> str:
        registry_json = json.dumps(self._working_registry, indent=2)

        env_vars: dict[str, str] = {
            "PYPE_OVERLAY_MODE": "scaleway",
            "SCW_SECRET_KEY": self._secret_key,
            "SCW_DEFAULT_ZONE": self._zone,
            "PYPE_SNAPSHOT_REGISTRY": self._WORKER_SNAPSHOT_REGISTRY,
            "PYPE_SINGULARITY_CACHE": self._WORKER_SIF_CACHE,
            "PYPE_MODULES": "/home/ubuntu/pype_modules",
            "PYPE_SCW_WORKFLOW_SLUG": self._workflow_slug,
            "PYPE_SCW_PROFILE_SLUG": profile_slug,
            "PYPE_SCW_STEP_LABEL": step_label,
            "PYPE_SCW_RUN_FINGERPRINT": self._run_fingerprint,
            # The instance's cache is local to it, so the fetch-lock there is
            # uncontended and would shed nothing: every instance would call
            # the carbon API for itself. A follower never calls it and reads
            # only what _seed_worker_home and _refresh_carbon_cache put there.
            "PYPE_CARBON_ROLE": "follower",
            "PYPE_HOME": self._WORKER_PYPE_HOME,
        }
        if PYPE_CARBON_COUNTRY:
            # Without the zone the follower cannot find its region directory.
            env_vars["PYPE_CARBON_COUNTRY"] = PYPE_CARBON_COUNTRY
        if PYPE_CO2EQ_SRC:
            env_vars["PYPE_CO2EQ_SRC"] = PYPE_CO2EQ_SRC
        if self._project_id:
            env_vars["SCW_DEFAULT_PROJECT_ID"] = self._project_id

        env_block = "\n".join(f"export {k}='{v}'" for k, v in env_vars.items())

        # Send the job's own output to the two files every reader already
        # expects, the way parallel.py's _run_command does: QueueLogDir owns
        # these paths, they are what _rsync_logs brings back, what
        # a live log fetch reads, and what rotate_streams/get_snippet_logs
        # operate on.  Without this the output went only to job.log, which is
        # never collected and dies with the instance — so a failed cloud job
        # left no stderr anywhere, and live log streaming had nothing to tail.
        # job.log keeps the wrapper's own output (marker waits, exit code).
        if log_dir:
            qlog = QueueLogDir(log_dir)
            log_mkdir = f"mkdir -p {shlex.quote(log_dir)}"
            run_line = (
                f"{command} > {shlex.quote(qlog.stdout)} "
                f"2> {shlex.quote(qlog.stderr)}"
            )
        else:
            log_mkdir = "mkdir -p /var/log/pype-jobs"
            run_line = command

        job_script_lines = [
            "#!/bin/bash",
            "set -o pipefail",
            "export PATH=/opt/pype-venv/bin:$PATH",
            env_block,
            log_mkdir,
            # Wait for worker provisioning (no-op on pre-built image, file already exists).
            f"while [ ! -f {WORKER_READY_MARKER} ]; do sleep 10; done",
            # Wait for PYPE_MODULES to be synced by the coordinator.
            f"while [ ! -f {_MARKER_MODULES_READY} ]; do sleep 2; done",
            # Proof the job actually started.  Without it a worker stuck in
            # either wait loop above is indistinguishable, from the
            # coordinator's side, from one busy doing the work: SSH answers
            # either way and no exit code appears.
            f"touch {_MARKER_JOB_STARTED}",
            run_line,
            f"echo $? > {_MARKER_EXIT_CODE}",
            "while true; do sleep 60; done",
        ]
        job_script = "\n".join(job_script_lines)

        parts = [
            "#cloud-config",
            "ssh_authorized_keys:",
            f"  - {self._ssh_pub_key}",
            "",
            "write_files:",
            f"  - path: {self._WORKER_SNAPSHOT_REGISTRY}",
            "    content: |",
            _indent(registry_json),
            "    owner: ubuntu:ubuntu",
            "    permissions: '0644'",
        ]

        if not self._using_prebuilt_image:
            # Embed the init script so the base OS instance provisions itself.
            parts += [
                f"  - path: {_WORKER_INIT_SCRIPT_PATH}",
                "    content: |",
                _indent(WORKER_INIT_SCRIPT),
                "    owner: root:root",
                "    permissions: '0755'",
            ]

        parts += [
            "  - path: /var/lib/pype/run_job.sh",
            "    content: |",
            _indent(job_script),
            "    owner: ubuntu:ubuntu",
            "    permissions: '0755'",
            "",
            "runcmd:",
            # First, unconditionally: cloud-init's write_files creates this
            # directory implicitly as root:root when it puts the registry
            # there, and only the init script would later chown it.  On a
            # pre-built image the init script does not run, so the job's own
            # `nohup ... >job.log` redirect failed as ubuntu with permission
            # denied and the script never executed a single line.
            f"  - mkdir -p {_WORKER_STATE_DIR}",
            f"  - chown ubuntu:ubuntu {_WORKER_STATE_DIR}",
        ]

        if not self._using_prebuilt_image:
            # Run init synchronously first; it touches WORKER_READY_MARKER when done.
            parts.append(f"  - bash {_WORKER_INIT_SCRIPT_PATH}")

        parts += [
            "  - su -s /bin/bash ubuntu -c 'nohup /var/lib/pype/run_job.sh >/var/lib/pype/job.log 2>&1 &'",
            "",
        ]

        return "\n".join(parts)

    # Separates the two payloads of the poll script below.  Chosen so it can
    # never appear in an exit code or in the JSON of a sample.
    _POLL_SEPARATOR = "__PYPE_SAMPLES__"
    _POLL_STARTED_SEPARATOR = "__PYPE_EXIT__"

    def _poll_script(self, info: dict) -> str:
        """One remote command returning the exit code and the samples so far.

        The status poll already SSHes into every running instance each cycle,
        so the samples ride along rather than costing a second round trip.
        Without this there is no live resource timeline for a cloud job at all:
        the base class reads resource_samples.json from the coordinator's own
        disk, where it does not exist until the job ends and its logs are
        rsynced back.
        """
        script = f"test -f {_MARKER_JOB_STARTED} && echo started; "
        script += f"echo {self._POLL_STARTED_SEPARATOR}; "
        script += f"cat {_MARKER_EXIT_CODE} 2>/dev/null; echo; "
        script += f"echo {self._POLL_SEPARATOR}; "
        log_dir = info.get("local_log_dir")
        if log_dir:
            samples = os.path.join(shlex.quote(log_dir), "*", "resource_samples.json")
            # Unquoted glob on purpose: the snippet subdirectory is named at
            # runtime on the instance, so the shell has to expand it.
            script += f"cat {samples} 2>/dev/null"
        return script

    def _split_poll_output(self, result, info: dict):
        """Split the poll output, stashing samples and leaving the exit code.

        Returns a result-alike whose stdout is just the exit code, so the
        status logic below is unchanged.
        """
        started, _, head = result.stdout.partition(
            self._POLL_STARTED_SEPARATOR
        )
        if "started" in started and not info.get("job_started_at"):
            info["job_started_at"] = time.time()
        head, _, tail = head.partition(self._POLL_SEPARATOR)
        if tail.strip():
            try:
                info["resource_samples"] = json.loads(tail.strip())
            except json.JSONDecodeError as e:
                # A partially flushed file is expected mid-write; say so at
                # debug level, but never swallow it entirely.
                self.log.log.debug(
                    f"Ignoring unparsable samples from "
                    f"{info.get('server_id')}: {e}"
                )
        return subprocess.CompletedProcess(
            result.args, result.returncode, head, result.stderr
        )

    def _read_job_resource_samples(
        self, run_id: str, job_data: dict[str, Any]
    ) -> Optional[list[dict[str, Any]]]:
        """Samples fetched by the status poll, not read from local disk.

        The file lives on the instance until the job ends; the coordinator only
        receives it via _rsync_logs at termination, far too late for a timeline.
        """
        info = self._instance_info.get(run_id)
        if info is None:
            return None
        return info.get("resource_samples")

    def _check_job_status(
        self, run_id: str, job_data: dict[str, Any]
    ) -> tuple[JobStatus, Optional[str]]:
        """SSH-poll /tmp/pype_exit_code; track responsiveness; fall back to Scaleway API."""
        info = self._instance_info.get(run_id)
        if not info:
            return (JobStatus.FAILED, "No instance info")

        ip = info.get("ip")
        server_id = info["server_id"]

        # Provisioning runs on its own thread (see _provision_instance).
        if info.get("provision_error"):
            return (JobStatus.FAILED, info["provision_error"])
        if not info.get("seeded"):
            waited = time.time() - info.get("submitted_at", time.time())
            if waited > _PROVISION_TIMEOUT_S:
                mins = _PROVISION_TIMEOUT_S // 60
                return (
                    JobStatus.FAILED,
                    f"Instance not provisioned within {mins}min",
                )
            # The job script is blocked on its ready marker until seeding
            # touches it, so there is nothing to poll for yet.
            return (JobStatus.PENDING, None)

        if ip and self._ssh_key_path:
            try:
                result = subprocess.run(
                    _ssh_argv(
                        self._ssh_key_path,
                        (
                            "-o",
                            "ConnectTimeout=5",
                            f"ubuntu@{ip}",
                            self._poll_script(info),
                        ),
                    ),
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                # SSH connection succeeded — record last-seen time regardless of exit code.
                info["last_ssh_ok_at"] = time.time()
                result = self._split_poll_output(result, info)
                # Cheap: a local walk every poll, an rsync only when the
                # coordinator's cache actually gained a new value.
                self._refresh_carbon_cache(info)
                if result.returncode == 0 and result.stdout.strip():
                    code = result.stdout.strip()
                    return (
                        (
                            JobStatus.COMPLETED
                            if code == "0"
                            else JobStatus.FAILED
                        ),
                        None if code == "0" else f"Exit code: {code}",
                    )
                # Connected, no exit code yet: either working, or stuck in a
                # wait loop before the command.  The started marker tells them
                # apart; without this check the second case reported RUNNING
                # for the lifetime of the run.
                if not info.get("job_started_at"):
                    since = time.time() - (info.get("seeded_at") or time.time())
                    if since > _JOB_START_GRACE_S:
                        mins = _JOB_START_GRACE_S // 60
                        return (
                            JobStatus.FAILED,
                            f"Job never started on the instance "
                            f"({mins}min after seeding); check "
                            f"{_WORKER_STATE_DIR}/job.log",
                        )
                return (JobStatus.RUNNING, None)
            except (subprocess.TimeoutExpired, subprocess.SubprocessError) as e:
                self.log.log.warning(
                    f"SSH status check failed for {server_id}: {e}"
                )

        # Unresponsiveness timeout: only triggers after at least one successful SSH connection.
        last_ok = info.get("last_ssh_ok_at")
        if last_ok and (time.time() - last_ok) > _UNRESPONSIVE_TIMEOUT_S:
            mins = _UNRESPONSIVE_TIMEOUT_S // 60
            return (JobStatus.FAILED, f"Instance unresponsive for >{mins}min")

        # Scaleway API fallback for early boot period or transient SSH failures.
        try:
            server = self._compute_api.get_server(server_id)
            state = server.get("state", "")
            if state == "error":
                return (JobStatus.FAILED, "Instance error state")
            if state == "stopped":
                return (JobStatus.FAILED, "Instance stopped unexpectedly")
            if state == "running":
                return (JobStatus.RUNNING, None)
        except Exception as e:
            self.log.log.warning(
                f"Scaleway state fallback failed for {server_id}: {e}"
            )

        return (JobStatus.PENDING, None)

    def _collect_job_artifacts(
        self, run_id: str, job_data: dict[str, Any]
    ) -> None:
        """Bring the finished job's logs over before its status is written.

        This has to happen here rather than in _on_job_terminal: Runtime
        attaches resource_consumption, data_sizes and snapshot_registry to the
        job entry when it records the terminal status, and that is the only
        time it looks.  Rsyncing afterwards put the files on disk seconds too
        late, so every cloud run reported jobs_with_co2: 0 and no per-job
        resource record, with perfectly good files sitting in the log dir.
        """
        info = self._instance_info.get(run_id)
        if info and not info.get("logs_collected"):
            self._rsync_logs(info)
            info["logs_collected"] = True

    def _on_job_terminal(self, run_id: str, status: JobStatus) -> None:
        """Merge registry, clean up stranded volumes, terminate instance.

        Logs have already been collected by _collect_job_artifacts; this only
        rsyncs again if that did not happen (a path that reaches a terminal
        state without going through the monitor).
        """
        info = self._instance_info.get(run_id)
        if not info:
            return
        if not info.get("logs_collected"):
            self._rsync_logs(info)
            info["logs_collected"] = True
        snippet_log = QueueLogDir(info["local_log_dir"]).find_snippet_log()
        snap_reg = snippet_log.read_snapshot_registry() if snippet_log else None
        if snap_reg:
            self._working_registry.update(snap_reg)
            self._save_working_registry()
        self._cleanup_stranded_volumes(info)
        self._finalize_instance(run_id, info, status)

    def _cleanup_stranded_volumes(self, info: dict) -> None:
        """Read the worker's volume manifest and delete any volumes left behind."""
        local_log_dir = info.get("local_log_dir")
        if not local_log_dir:
            return
        manifest_path = Path(local_log_dir) / "volume_manifest.json"
        if not manifest_path.exists():
            return
        try:
            manifest: dict = json.loads(manifest_path.read_text())
        except (json.JSONDecodeError, OSError) as e:
            # Same stakes as _manifest_read: unreadable means any volume this
            # worker left attached is never reclaimed.
            self.log.log.warning(
                f"Volume manifest unreadable at {manifest_path}, "
                f"stranded volumes will not be reclaimed: {e}"
            )
            return
        if not manifest:
            return
        for vol_id, meta in list(manifest.items()):
            purpose = (
                meta.get("purpose", "?")
                if isinstance(meta, dict)
                else str(meta)
            )
            try:
                self._storage_api.wait_volume(
                    vol_id, target="available", timeout=30
                )
                self._storage_api.delete_volume(vol_id)
                self.log.log.warning(
                    f"Cleaned up stranded volume {vol_id} (purpose: {purpose})"
                )
            except Exception as e:
                self.log.log.warning(
                    f"Could not clean up stranded volume {vol_id}: {e}"
                )

    def _rsync_logs(self, info: dict) -> None:
        ip = info.get("ip")
        log_path = info.get("log_path")
        local_log_dir = info.get("local_log_dir")
        if not all([ip, log_path, local_log_dir, self._ssh_key_path]):
            return
        try:
            os.makedirs(local_log_dir, exist_ok=True)
            result = subprocess.run(
                [
                    "rsync",
                    "-a",
                    "-e",
                    _ssh_rsh(self._ssh_key_path),
                    f"ubuntu@{ip}:{log_path}/",
                    f"{local_log_dir}/",
                ],
                timeout=120,
                capture_output=True,
                text=True,
            )
        except Exception as e:
            self.log.log.warning(f"Log rsync failed for {ip}: {e}")
            return
        # This is the only path that brings a job's evidence back before the
        # instance is destroyed, so a non-zero exit must not pass unremarked:
        # rsync reports it in its status, not by raising.
        if result.returncode != 0:
            self.log.log.warning(
                f"Log rsync from {ip}:{log_path} exited "
                f"{result.returncode}: {result.stderr.strip()}"
            )
        else:
            self.log.log.debug(f"Logs collected from {ip}:{log_path}")

    def _finalize_instance(
        self, run_id: str, info: dict, status: Optional[JobStatus] = None
    ) -> None:
        # A provisioning thread may still be waiting on boot or SSH for an
        # instance we are about to destroy; tell it to stop before it seeds a
        # host that is going away.
        info["abandoned"] = True
        if status == JobStatus.FAILED and _KEEP_FAILED_INSTANCES:
            self.log.log.warning(
                f"Keeping failed instance {info['server_id']} "
                f"({info.get('ip')}) for inspection "
                f"(SCW_KEEP_FAILED_INSTANCES). Terminate it yourself when "
                f"done: ssh -i {self._ssh_key_path} ubuntu@{info.get('ip')}"
            )
            self.handler.quota_mgr.release()
            self._instance_info.pop(run_id, None)
            return
        try:
            self._compute_api.server_action(info["server_id"], "terminate")
            self.log.log.info(f"Terminated instance {info['server_id']}")
        except Exception as e:
            self.log.log.warning(
                f"Failed to terminate {info['server_id']}: {e}"
            )
        self.handler.quota_mgr.release()
        self._instance_info.pop(run_id, None)

    def _wait_ssh(self, ip: str, timeout: int = 180) -> bool:
        """Poll until SSH accepts connections. Returns True if reachable within timeout."""
        return wait_ssh(ip, self._ssh_key_path, timeout, self.log.log)

    _WORKER_PYPE_HOME = "/home/ubuntu/.bio_pype"

    def _rsync_to_instance(
        self,
        ip: str,
        src: str,
        dest: str,
        delete: bool,
        label: str,
        excludes: tuple[str, ...] = (),
    ) -> bool:
        """One rsync to an instance.  Failure is a warning, never fatal."""
        cmd = [
            "rsync",
            "-a",
            "-e",
            _ssh_rsh(self._ssh_key_path),
        ]
        if delete:
            cmd.append("--delete")
        cmd.extend(f"--exclude={pattern}" for pattern in excludes)
        cmd.extend([f"{src}/", f"ubuntu@{ip}:{dest}/"])
        try:
            subprocess.run(cmd, timeout=120, check=True, capture_output=True)
            self.log.log.info(f"{label} synced to {ip}:{dest}")
            return True
        except Exception as e:
            self.log.log.warning(f"{label} rsync to {ip} failed: {e}")
            return False

    def _seed_worker_home(self, ip: str) -> None:
        """Seed a fresh instance and signal that its job may start.

        Two rsyncs.  PYPE_MODULES carries the workflow being developed, and
        PYPE_HOME carries the registry built by the warm-up step plus the
        carbon cache, which is what keeps the instance from calling the carbon
        API for itself: it runs as a follower and reads only what is seeded
        here (see _build_cloud_init).  ``logs`` is excluded because
        PYPE_LOGDIR defaults inside PYPE_HOME and grows per run, and no
        instance has any use for the coordinator's log history.

        No --delete on PYPE_HOME: a pre-built image may already carry config
        there that this coordinator does not have.
        """
        pype_home = os.environ.get("PYPE_HOME") or os.path.join(
            os.path.expanduser("~"), ".bio_pype"
        )
        if os.path.isdir(pype_home):
            self._rsync_to_instance(
                ip,
                pype_home.rstrip("/"),
                self._WORKER_PYPE_HOME,
                delete=False,
                label="PYPE_HOME",
                excludes=("logs",),
            )
        self._sync_pype_modules(ip)

    def _push_carbon_cache(self, ip: str) -> bool:
        """Re-seed just the carbon cache on a live instance.

        Callers gate this on the local cache having actually changed.  The
        compute.bio provider publishes no forecast, so an instance seeded at
        submit has exactly one hour of data; without this a job outliving that
        hour coasts on a stale value for the rest of its life.
        """
        if not self._ssh_key_path or not os.path.isdir(PYPE_CARBON_CACHE):
            return False
        return self._rsync_to_instance(
            ip,
            PYPE_CARBON_CACHE.rstrip("/"),
            os.path.join(self._WORKER_PYPE_HOME, "carbon_cache"),
            delete=False,
            label="carbon cache",
        )

    def _carbon_cache_mtime(self) -> float:
        """Newest mtime in the local carbon cache, or 0.0.

        A put that changes nothing does not rewrite its file, so this moves
        only when a value really changed: at most three times an hour.
        """
        newest = 0.0
        for root, _dirs, files in os.walk(PYPE_CARBON_CACHE):
            for name in files:
                if not name.endswith(".json"):
                    continue
                try:
                    newest = max(
                        newest, os.path.getmtime(os.path.join(root, name))
                    )
                except OSError:
                    continue
        return newest

    def _refresh_carbon_cache(self, info: dict) -> None:
        """Push the carbon cache to *info*'s instance if it has moved on."""
        ip = info.get("ip")
        if not ip:
            return
        try:
            newest = self._carbon_cache_mtime()
        except OSError:
            return
        if newest <= info.get("carbon_pushed_at", 0.0):
            return
        if self._push_carbon_cache(ip):
            info["carbon_pushed_at"] = newest

    def _sync_pype_modules(self, ip: str) -> None:
        """Rsync PYPE_MODULES to the worker; always touch the ready marker so the job starts."""
        pype_modules = os.environ.get("PYPE_MODULES", "").rstrip("/")
        if pype_modules and os.path.isdir(pype_modules):
            self._rsync_to_instance(
                ip,
                pype_modules,
                "/home/ubuntu/pype_modules",
                delete=True,
                label="PYPE_MODULES",
            )
        try:
            result = subprocess.run(
                _ssh_argv(
                    self._ssh_key_path,
                    (
                        "-o",
                        "ConnectTimeout=5",
                        f"ubuntu@{ip}",
                        f"mkdir -p {_WORKER_STATE_DIR} && "
                        f"touch {_MARKER_MODULES_READY}",
                    ),
                ),
                timeout=10,
                capture_output=True,
                text=True,
            )
        except Exception as e:
            raise PypeError(
                f"Could not signal modules-ready on {ip}: {e}"
            ) from e
        if result.returncode != 0:
            # Without this marker the job script waits forever, so a failure
            # here has to reach the loop rather than log and move on.
            raise PypeError(
                f"Could not signal modules-ready on {ip}: "
                f"{result.stderr.strip()}"
            )

    def _get_resource_manager(self):
        return self.handler.quota_mgr


# ===========================================================================
# Module entry points  (register / get_handler / execute)
# ===========================================================================


def get_handler(
    runtime_data: Optional[dict[str, Any]] = None,
) -> ScalewayCommandHandler:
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


class QueueAdmin:
    """Scaleway cli helpers.

    Everything here is bootstrap work that has to happen *before* a run: the
    queue creates and destroys its own workers, but nothing creates the
    coordinator instance or the pre-built worker image the queue looks for.
    """

    def __init__(self):
        self.name = "scaleway"
        self.description = "Companion scripts for the Scaleway queue"

    def add_parser(self, subparsers: Any) -> Any:
        """Add argument parser for this queue admin."""
        return subparsers.add_parser(
            self.name, help=self.description, add_help=False
        )

    def queue_admin(self, subparser, module_name, argv, log):
        args = self._parse(subparser, module_name, argv)
        api = self._compute_api()
        if args.action == "spawn":
            self._spawn(api, args, log)
        elif args.action == "save-image":
            image_name = args.image_name or worker_image_name(args.image)
            api.create_worker_image(args.server_id, image_name, log.log)
        elif args.action == "compact":
            self._compact(args, log)
        elif args.action == "save-registry":
            self._save_registry(args, log)
        elif args.action == "restore-registry":
            self._restore_registry(args, log)
        elif args.action == "check-registry":
            self._check_registry(args, log)
        elif args.action == "instances":
            self._list_instances(api, args, log)
        elif args.action == "volumes":
            self._list_volumes(log)
        elif args.action == "snapshots":
            self._list_snapshots(log)
        elif args.action == "terminate":
            self._terminate(api, args, log)
        elif args.action == "delete-volume":
            self._delete_resources(
                args.ids, self._storage_api().delete_volume, "volume", log
            )
        elif args.action == "delete-snapshot":
            self._delete_resources(
                args.ids, self._storage_api().delete_snapshot, "snapshot", log
            )

    # --- registry durability --------------------------------------------
    #
    # The profile registry lives on the coordinator's disk. Lose that instance
    # and the snapshots survive but nothing maps paths to them, so they become
    # unfindable garbage that still bills, and the only recovery is a full
    # profile rebuild. Keeping a copy in a snapshot means a brand new
    # coordinator can pick up an existing profile without building anything.
    #
    # The registry cannot live inside a snapshot it describes (the id does not
    # exist until the snapshot does), but a *separate* snapshot only references
    # the program snapshots, so it stores the file verbatim.
    #
    # Restored once at bootstrap and then discarded: no volume stays attached,
    # and the standing cost is one 1 GB snapshot per profile version.

    _REGISTRY_KIND_TAG = "pype-kind=profile-registry"
    _REGISTRY_IN_SNAPSHOT_NAME = "snapshot_registry.json"
    # The workflow itself travels with the registry. The registry names
    # snapshots, but the built profile YAML and the snippets live in
    # PYPE_MODULES, so a coordinator holding only the registry has nothing to
    # run: it reports the workflow as not installed and finds no pipelines.
    _MODULES_IN_SNAPSHOT_NAME = "pype_modules"
    _BUNDLE_MANIFEST_NAME = "pype_bundle.json"

    @staticmethod
    def _name_suffix(args, *fields: str) -> str:
        """Slugged `-a-b-c` from whichever of *fields* are set, or ''.

        Tags are what the commands search on, but a name is what a human reads
        in the console and in `snapshots`, so both carry the identity.
        """
        parts = [
            _slug(str(getattr(args, field)), 24)
            for field in fields
            if getattr(args, field, None)
        ]
        return "-" + "-".join(parts) if parts else ""

    @staticmethod
    def _registry_tags(args, include_kind: bool = True) -> list[str]:
        """Tags identifying one profile registry.

        Scaleway tags are flat strings, so key=value is a convention of ours.
        Including the version is what makes a registry snapshot immutable: a
        workflow update produces a new version, so it produces a new snapshot,
        and the old one keeps describing the old version correctly.
        """
        tags = [QueueAdmin._REGISTRY_KIND_TAG] if include_kind else []
        for field in ("workflow", "profile", "version"):
            value = getattr(args, field, None)
            if value:
                tags.append(f"pype-{field}={value}")
        return tags

    def _save_registry(self, args, log) -> None:
        """Snapshot the profile registry so a future coordinator can find it."""
        registry_path = Path(
            PYPE_SNAPSHOT_REGISTRY or _DEFAULT_SNAPSHOT_REGISTRY
        )
        if not registry_path.is_file():
            raise PypeError(
                f"No registry at {registry_path}. Build a profile first, or "
                f"set PYPE_SNAPSHOT_REGISTRY to the right path."
            )
        entries = json.loads(registry_path.read_text())
        storage = self._storage_api()
        server_id = _get_instance_id()
        tags = self._registry_tags(args)

        modules_dir = args.modules_dir or os.environ.get("PYPE_MODULES") or ""
        modules_path = Path(modules_dir) if modules_dir else None
        if modules_path and not modules_path.is_dir():
            raise PypeError(
                f"PYPE_MODULES points at {modules_path}, which is not a "
                f"directory. Pass --modules-dir, or --no-modules to save the "
                f"registry alone."
            )
        if args.no_modules:
            modules_path = None
        if modules_path is None:
            log.log.warning(
                "Saving the registry without the workflow modules. A fresh "
                "coordinator will have the snapshot ids but no pipelines or "
                "built profile, and will report the workflow as not installed."
            )

        data_bytes = registry_path.stat().st_size
        entry_count = 2
        if modules_path:
            mod_bytes, mod_entries = _tree_footprint(modules_path)
            data_bytes += mod_bytes
            entry_count += mod_entries

        mount = Path(tempfile.mkdtemp(prefix="cow-registry-"))
        vol_id, _ = _provision_and_mount(
            storage,
            server_id,
            f"pype-tmp-registry-{_pype_ts()}",
            _volume_size(data_bytes, entry_count),
            mount,
            inodes=_volume_inodes(
                entry_count, _volume_size(data_bytes, entry_count)
            ),
        )
        try:
            shutil.copy2(
                str(registry_path), str(mount / self._REGISTRY_IN_SNAPSHOT_NAME)
            )
            manifest = {
                "registry_path": str(registry_path),
                "modules_path": str(modules_path) if modules_path else None,
                "saved_at": _dt.datetime.now(
                    _dt.timezone.utc
                ).isoformat(),
                "tags": tags,
            }
            if modules_path:
                shutil.copytree(
                    str(modules_path),
                    str(mount / self._MODULES_IN_SNAPSHOT_NAME),
                    symlinks=True,
                )
            (mount / self._BUNDLE_MANIFEST_NAME).write_text(
                json.dumps(manifest, indent=2)
            )
            subprocess.run(_sudo(["umount", str(mount)]), check=True)
            snap_id = _snapshot_and_detach(
                storage,
                server_id,
                vol_id,
                f"pype-registry"
                f"{self._name_suffix(args, 'workflow', 'profile', 'version')}"
                f"-{_pype_ts()}",
                tags=tags,
            )
        except Exception:
            self._discard_volume(storage, server_id, vol_id, mount, log)
            raise
        shutil.rmtree(str(mount), ignore_errors=True)

        log.log.info(
            f"Saved {len(entries)} registry entries"
            + (f" and {modules_path}" if modules_path else "")
            + f" to snapshot {snap_id} [{', '.join(tags)}]"
        )

    def _check_registry(self, args, log) -> None:
        """Report registry entries whose snapshot no longer exists.

        A dangling entry does not fail until a worker tries to restore it,
        which is after instance creation, boot, SSH and seeding: two to four
        minutes per job, and since submission is non blocking, every ready job
        burns an instance in parallel before any of them reports why. One API
        call here turns that into an immediate answer.

        Deliberately one directional. Reporting snapshots that *nothing*
        references would also flag the worker image's backing snapshot and the
        registry bundles, which are unreferenced by design, and acting on that
        report would break the image. Use `snapshots` and delete by id.

        Needs no volumes, so unlike compact and the registry commands it runs
        anywhere the registry file is readable.
        """
        registry_path = Path(
            args.registry or PYPE_SNAPSHOT_REGISTRY or _DEFAULT_SNAPSHOT_REGISTRY
        )
        if not registry_path.is_file():
            raise PypeError(f"No registry at {registry_path}")
        entries = json.loads(registry_path.read_text())
        if not entries:
            log.log.info(f"{registry_path} is empty")
            return

        referenced: dict[str, list[str]] = {}
        for key, entry in entries.items():
            snap_id = entry.get("snapshot_id")
            if snap_id:
                referenced.setdefault(snap_id, []).append(key)

        existing = {s["id"] for s in self._storage_api().list_snapshots()}
        missing = {
            snap_id: keys
            for snap_id, keys in referenced.items()
            if snap_id not in existing
        }
        if not missing:
            log.log.info(
                f"{len(entries)} entries across {len(referenced)} snapshots, "
                f"all present"
            )
            return

        # Programs are needed by every job, so a missing one dooms the run.
        # Data entries accumulate from earlier runs and this pipeline may never
        # touch them, so they are reported without failing.
        fatal = False
        for snap_id, keys in missing.items():
            for key in keys:
                is_program = "/programs/" in key
                fatal = fatal or is_program
                log.log.warning(
                    f"{'MISSING PROGRAM' if is_program else 'missing output'}: "
                    f"{key} -> {snap_id}"
                )
        if fatal:
            log.log.error(
                f"{len(missing)} snapshot(s) referenced by the registry no "
                f"longer exist, including programs every job needs. Restore a "
                f"saved bundle with 'restore-registry', or rebuild the profile."
            )
            sys.exit(1)
        log.log.info(
            f"{len(missing)} snapshot(s) are gone, but only outputs from "
            f"earlier runs reference them. A pipeline needing those inputs "
            f"will fail; one that does not is unaffected."
        )

    def _restore_registry(self, args, log) -> None:
        """Find the registry snapshot by tag and write it to disk."""
        registry_path = Path(
            PYPE_SNAPSHOT_REGISTRY or _DEFAULT_SNAPSHOT_REGISTRY
        )
        storage = self._storage_api()
        server_id = _get_instance_id()

        tags = self._registry_tags(args)
        candidates = storage.list_snapshots(tags=tags)
        if not candidates:
            raise PypeError(
                f"No registry snapshot matching [{', '.join(tags)}]. List what "
                f"exists with 'pype queues scaleway snapshots'."
            )
        # Newest wins. Normally there is exactly one per version; a rebuild of
        # the same version is the case that produces more.
        candidates.sort(key=lambda s: s.get("created_at") or "", reverse=True)
        snapshot = candidates[0]
        if len(candidates) > 1:
            log.log.info(
                f"{len(candidates)} matching snapshots; using the newest "
                f"({snapshot['id']}, {snapshot.get('created_at')})"
            )

        mount = Path(tempfile.mkdtemp(prefix="cow-registry-restore-"))
        vol_id, _ = _restore_and_mount(
            storage,
            server_id,
            snapshot["id"],
            f"pype-tmp-registry-{_pype_ts()}",
            mount,
        )
        try:
            source = mount / self._REGISTRY_IN_SNAPSHOT_NAME
            if not source.is_file():
                raise PypeError(
                    f"Snapshot {snapshot['id']} has no "
                    f"{self._REGISTRY_IN_SNAPSHOT_NAME}; it is tagged as a "
                    f"profile registry but does not contain one"
                )
            entries = json.loads(source.read_text())
            registry_path.parent.mkdir(parents=True, exist_ok=True)
            if registry_path.is_file():
                # Never silently replace a registry: whatever it names is the
                # only handle on those snapshots.
                backup = registry_path.with_name(
                    f"{registry_path.name}.{_pype_ts()}.bak"
                )
                shutil.copy2(str(registry_path), str(backup))
                log.log.warning(
                    f"{registry_path} existed; kept a copy at {backup}"
                )
            shutil.copy2(str(source), str(registry_path))
            restored_modules = self._restore_modules(mount, args, log)
        finally:
            self._discard_volume(storage, server_id, vol_id, mount, log)
        log.log.info(
            f"Restored {len(entries)} registry entries from "
            f"{snapshot['id']} to {registry_path}"
        )
        if restored_modules:
            log.log.info(
                f"Restored workflow modules to {restored_modules}. Point "
                f"PYPE_MODULES at it (export PYPE_MODULES={restored_modules})."
            )

    def _restore_modules(self, mount: Path, args, log) -> Optional[Path]:
        """Write the bundled workflow modules out, or explain why not.

        Destination, in order: --modules-dir, the path recorded when the
        bundle was saved, then PYPE_MODULES. Preferring the recorded path keeps
        the new coordinator's layout identical to the old one, which matters
        because each job's command carries an absolute PYPE_MODULES.
        """
        source = mount / self._MODULES_IN_SNAPSHOT_NAME
        if not source.is_dir():
            log.log.warning(
                "This bundle carries no workflow modules; it was saved with "
                "--no-modules or by an older pype. Install the workflow with "
                "'pype registry install' before running a pipeline."
            )
            return None

        manifest_file = mount / self._BUNDLE_MANIFEST_NAME
        recorded = None
        if manifest_file.is_file():
            try:
                recorded = json.loads(manifest_file.read_text()).get(
                    "modules_path"
                )
            except (json.JSONDecodeError, OSError) as e:
                log.log.warning(f"Bundle manifest unreadable: {e}")

        target = Path(
            args.modules_dir
            or recorded
            or os.environ.get("PYPE_MODULES")
            or ""
        )
        if not str(target):
            log.log.warning(
                "Modules are in the bundle but there is nowhere to put them: "
                "no --modules-dir, no path recorded in the bundle, and "
                "PYPE_MODULES is unset."
            )
            return None

        if target.exists() and any(target.iterdir()):
            if not args.force:
                log.log.warning(
                    f"{target} already exists and is not empty; leaving it "
                    f"alone. Pass --force to replace it."
                )
                return None
            shutil.rmtree(str(target))
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(str(source), str(target), symlinks=True)
        return target

    # --- compaction -----------------------------------------------------

    def _compact(self, args, log) -> None:
        """Merge the profile registry's small snapshots into one.

        Scaleway's minimum snapshot is 1 GB, and a conda env or reference file
        is usually far smaller, so every entry wastes most of a gigabyte. This
        merges the wasteful ones into a single snapshot and rewrites the
        registry to point at it.

        Snapshots at or above the floor are left alone: they waste nothing, and
        isolating them keeps volumes small for the jobs that do not need them.
        A step needing one small file would otherwise have to provision a volume
        holding the profile's whole reference set.

        Manual by design, and it must run on the coordinator instance: it
        attaches volumes, so it needs a Scaleway instance to attach them to, and
        the profile registry it rewrites lives there.

        Selection reads snapshot sizes from the API, so nothing is restored to
        decide what to merge.
        """
        registry_path = Path(
            PYPE_SNAPSHOT_REGISTRY or _DEFAULT_SNAPSHOT_REGISTRY
        )
        registry = SnapshotRegistry(registry_path, log=log)
        entries = registry.data()
        if not entries:
            log.log.info(f"No registry entries in {registry_path}")
            return

        storage = self._storage_api()
        server_id = _get_instance_id()

        # Several entries routinely share a snapshot, so work per snapshot.
        by_snapshot: dict[str, list[str]] = {}
        for key, entry in entries.items():
            snap_id = entry.get("snapshot_id")
            if snap_id:
                by_snapshot.setdefault(snap_id, []).append(key)

        threshold = int(args.max_size_gb * 1_000_000_000)
        wasteful: list[str] = []
        billed_per_snapshot: dict[str, int] = {}
        for snap_id in by_snapshot:
            try:
                snapshot = storage.get_snapshot(snap_id)
            except Exception as e:
                log.log.warning(f"Skipping {snap_id}, cannot read it: {e}")
                continue
            size = snapshot.get("size") or 0
            if size <= threshold:
                wasteful.append(snap_id)
                billed_per_snapshot[snap_id] = size
            else:
                log.log.info(
                    f"Leaving {snap_id} alone "
                    f"({size / 1_000_000_000:.1f} GB, above the floor)"
                )

        if len(wasteful) < 2:
            log.log.info(
                "Nothing to gain: fewer than two snapshots are below the "
                "floor. Compaction merges wasteful snapshots; a single one is "
                "already as small as it can be billed."
            )
            return

        log.log.info(
            f"Merging {len(wasteful)} snapshots covering "
            f"{sum(len(by_snapshot[s]) for s in wasteful)} registry entries, "
            f"billing {sum(billed_per_snapshot.values()) / 1_000_000_000:.1f}"
            f" GB today"
        )
        if args.dry_run:
            for snap_id in wasteful:
                log.log.info(f"  would merge {snap_id}")
            return

        self._merge_snapshots(
            storage,
            server_id,
            registry,
            by_snapshot,
            wasteful,
            args,
            log,
            label=self._profiles_label(entries),
            billed_per_snapshot=billed_per_snapshot,
        )

    @staticmethod
    def _profiles_label(entries: dict) -> str:
        """Which profiles a set of registry entries belongs to, for naming.

        Program keys are `<profile>/programs/<key>`; reference files are keyed
        by path and say nothing about their profile. A name is only a label, so
        report what can be known and fall back rather than guessing.
        """
        profiles = sorted(
            {
                key.split("/", 1)[0]
                for key in entries
                if "/programs/" in key
            }
        )
        if not profiles:
            return "default"
        if len(profiles) == 1:
            return _slug(profiles[0], 24)
        return f"{_slug(profiles[0], 16)}-and-{len(profiles) - 1}-more"

    def _merge_snapshots(
        self,
        storage,
        server_id,
        registry,
        by_snapshot,
        wasteful,
        args,
        log,
        label: str = "default",
        billed_per_snapshot: Optional[dict[str, int]] = None,
    ) -> None:
        """Restore, pack into capped volumes, snapshot each, rewrite, delete.

        Bins are capped rather than merged into one volume: twenty small
        entries summing to 10 GB would otherwise become a single 10 GB
        snapshot, and a step needing one 30 KB BED file would restore all of
        it. Capping keeps the storage saving and leaves every restore at the
        floor.

        Deletion order is forced by the API, not chosen: DeleteSnapshot
        requires the snapshot "must not be in use", and a volume restored from
        a snapshot holds a reference to it. So every restored volume has to be
        gone before any old snapshot can be removed.
        """
        billed_per_snapshot = billed_per_snapshot or {}
        cap_bytes = int(args.bin_size_gb * 1_000_000_000)
        measured: list[tuple] = []  # (snap_id, vol_id, mount, bytes, entries)
        snapshot_map: dict[str, str] = {}  # old snapshot -> new snapshot
        new_total = 0
        try:
            for snap_id in wasteful:
                mountpoint = Path(tempfile.mkdtemp(prefix="cow-compact-src-"))
                vol_id, _ = _restore_and_mount(
                    storage,
                    server_id,
                    snap_id,
                    f"pype-tmp-compact-{_pype_ts()}",
                    mountpoint,
                )
                size, entries = _tree_footprint(mountpoint)
                measured.append((snap_id, vol_id, mountpoint, size, entries))
                log.log.info(
                    f"Restored {snap_id} ({size / 1_000_000_000:.2f} GB)"
                )

            # A bin holding one source would copy that snapshot's data into a
            # fresh snapshot of the same billed size: work, risk and no gain.
            # Leave those alone, untouched and still registered.
            packed = self._pack_bins(measured, cap_bytes)
            bins = [b for b in packed if len(b) > 1]
            alone = [b[0] for b in packed if len(b) == 1]
            for snap_id, _vol, _mount, size, _e in alone:
                log.log.info(
                    f"Leaving {snap_id} alone: nothing else fits beside its "
                    f"{size / 1_000_000_000:.2f} GB within "
                    f"{args.bin_size_gb} GB"
                )
            if not bins:
                log.log.info(
                    f"Nothing to merge at --bin-size-gb {args.bin_size_gb}: no "
                    f"two snapshots fit in one volume. A larger cap merges "
                    f"more, at the cost of a step restoring a bigger volume "
                    f"for one small file."
                )
                raise _NothingToDo()
            log.log.info(
                f"Packing {sum(len(b) for b in bins)} snapshots into "
                f"{len(bins)} volume(s) of at most {args.bin_size_gb} GB"
            )

            for index, members in enumerate(bins):
                bin_bytes = sum(m[3] for m in members)
                bin_entries = sum(m[4] for m in members)
                dest_size = _volume_size(
                    bin_bytes, bin_entries, buffer=_COMPACT_BUFFER
                )
                dest_mount = Path(
                    tempfile.mkdtemp(prefix="cow-compact-dest-")
                )
                dest_vol_id, _ = _provision_and_mount(
                    storage,
                    server_id,
                    f"pype-tmp-compact-dest-{_pype_ts()}",
                    dest_size,
                    dest_mount,
                    inodes=_volume_inodes(bin_entries, dest_size),
                )
                try:
                    for _snap, _vol, mountpoint, _s, _e in members:
                        # Files are stored at their full path relative to
                        # root, so merging is a plain overlay of one tree onto
                        # another and in_snapshot_path stays valid unchanged.
                        shutil.copytree(
                            str(mountpoint),
                            str(dest_mount),
                            symlinks=True,
                            dirs_exist_ok=True,
                            # mkfs.ext4 puts a root-owned 0700 lost+found at
                            # the root of every volume. Reading it as ubuntu
                            # raises, and it is filesystem bookkeeping rather
                            # than anything staged.
                            ignore=shutil.ignore_patterns("lost+found"),
                        )
                    subprocess.run(
                        _sudo(["umount", str(dest_mount)]), check=True
                    )
                    new_snap_id = _snapshot_and_detach(
                        storage,
                        server_id,
                        dest_vol_id,
                        f"pype-prof-compact-{label}-{index}-{_pype_ts()}",
                    )
                except Exception:
                    self._discard_volume(
                        storage, server_id, dest_vol_id, dest_mount, log
                    )
                    raise
                shutil.rmtree(str(dest_mount), ignore_errors=True)
                new_total += dest_size
                for snap_id, _vol, _mount, _s, _e in members:
                    snapshot_map[snap_id] = new_snap_id
                log.log.info(
                    f"Bin {index}: {len(members)} snapshot(s), "
                    f"{bin_bytes / 1_000_000_000:.2f} GB of data into a "
                    f"{dest_size / 1_000_000_000:.1f} GB volume -> "
                    f"{new_snap_id}"
                )
        except _NothingToDo:
            for _snap, vol_id, mountpoint, _s, _e in measured:
                self._discard_volume(
                    storage, server_id, vol_id, mountpoint, log
                )
            return
        except Exception:
            log.log.error(
                "Compaction failed before the registry was touched; the "
                "original snapshots are untouched and still authoritative"
            )
            for _snap, vol_id, mountpoint, _s, _e in measured:
                self._discard_volume(
                    storage, server_id, vol_id, mountpoint, log
                )
            raise

        merged_before = sum(
            billed_per_snapshot.get(m[0], 0)
            for members in bins
            for m in members
        )
        saved = merged_before - new_total
        log.log.info(
            f"{merged_before / 1_000_000_000:.1f} GB billed becomes "
            f"{new_total / 1_000_000_000:.1f} GB, saving "
            f"{saved / 1_000_000_000:.1f} GB"
        )
        if saved <= 0:
            # Do not commit a no-op that destroys its own inputs: leave the
            # originals registered and delete the volumes just written.
            log.log.warning(
                "The merged volumes are no smaller than the snapshots they "
                "replace, so nothing was changed. The registry still points "
                "at the originals. Try a larger --bin-size-gb."
            )
            for _snap, vol_id, mountpoint, _s, _e in measured:
                self._discard_volume(
                    storage, server_id, vol_id, mountpoint, log
                )
            for new_snap_id in set(snapshot_map.values()):
                try:
                    storage.delete_snapshot(new_snap_id)
                    log.log.info(f"Discarded unused snapshot {new_snap_id}")
                except Exception as e:
                    log.log.warning(
                        f"Could not discard {new_snap_id}: {e}. Remove it with "
                        f"'pype queues scaleway delete-snapshot {new_snap_id}'."
                    )
            return

        # Sources are still attached; release them before deleting anything.
        for _snap, vol_id, mountpoint, _s, _e in measured:
            self._discard_volume(storage, server_id, vol_id, mountpoint, log)

        rewritten = 0
        for old_snap_id, new_snap_id in snapshot_map.items():
            for key in by_snapshot[old_snap_id]:
                entry = registry.get(key)
                if entry is None:
                    continue
                registry.put(
                    key,
                    new_snap_id,
                    entry["in_snapshot_path"],
                    entry.get("bind_path"),
                )
                rewritten += 1
        log.log.info(f"Rewrote {rewritten} registry entries")

        if args.keep_originals:
            log.log.info(
                "Keeping the original snapshots (--keep-originals). Delete "
                "them with 'pype queues scaleway delete-snapshot <id>...' once "
                "you are satisfied."
            )
            for snap_id in snapshot_map:
                log.log.info(f"  superseded: {snap_id}")
            return

        for snap_id in snapshot_map:
            try:
                snapshot = storage.get_snapshot(snap_id)
                if snapshot.get("references"):
                    log.log.warning(
                        f"Not deleting {snap_id}: still referenced by "
                        f"{len(snapshot['references'])} resource(s)"
                    )
                    continue
                storage.delete_snapshot(snap_id)
                log.log.info(f"Deleted superseded snapshot {snap_id}")
            except Exception as e:
                log.log.warning(f"Could not delete {snap_id}: {e}")

    @staticmethod
    def _pack_bins(measured: list[tuple], cap_bytes: int) -> list[list[tuple]]:
        """Group sources into bins no larger than one volume's worth.

        First fit decreasing. Largest first, then each source goes into the
        first open bin it fits, so two small sources pair up even when a large
        one separated them in registry order. Next fit, which only considered
        the bin currently open, left 0.24 GB and 0.10 GB in separate volumes
        because a 0.58 GB source came between them.

        Sorting is a separate step from placing on purpose: a future grouping
        strategy (co-occurrence, say) replaces the sort and leaves the packer
        alone.

        Sized with `_COMPACT_BUFFER` rather than `_volume_size`'s default: that
        margin exists for a destination whose allocation may differ from the
        source, and compaction has already measured exactly what it will copy.
        At 15% a nominally 1 GB bin held only about 0.6 GB and nothing ever
        merged.

        A source too big for an empty bin gets one of its own; a source cannot
        be split.
        """
        bins: list[list[tuple]] = []
        totals: list[tuple[int, int]] = []  # (bytes, entries) per bin
        for item in sorted(measured, key=lambda m: m[3], reverse=True):
            size, entries = item[3], item[4]
            for index, (bin_bytes, bin_entries) in enumerate(totals):
                if (
                    _volume_size(
                        bin_bytes + size,
                        bin_entries + entries,
                        buffer=_COMPACT_BUFFER,
                    )
                    <= cap_bytes
                ):
                    bins[index].append(item)
                    totals[index] = (bin_bytes + size, bin_entries + entries)
                    break
            else:
                bins.append([item])
                totals.append((size, entries))
        return bins

    @staticmethod
    def _discard_volume(storage, server_id, vol_id, mountpoint, log) -> None:
        """Umount, detach and delete one transient volume. Best effort."""
        if mountpoint is not None:
            result = subprocess.run(
                _sudo(["umount", str(mountpoint)]),
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                log.log.debug(
                    f"umount {mountpoint}: {result.stderr.strip()}"
                )
        for label, action in (
            ("detach", lambda: storage.detach_volume(server_id, vol_id)),
            (
                "wait",
                lambda: storage.wait_volume(
                    vol_id, target="available", timeout=60
                ),
            ),
            ("delete", lambda: storage.delete_volume(vol_id)),
        ):
            try:
                action()
            except Exception as e:
                log.log.warning(f"compaction: {label} {vol_id} failed: {e}")
        if mountpoint is not None:
            shutil.rmtree(str(mountpoint), ignore_errors=True)

    # --- listing --------------------------------------------------------
    #
    # Read-only, deliberately.  These say what exists; they never decide what
    # is safe to remove.  Working out which instances a live coordinator is
    # driving is only possible on that coordinator, cannot see runs on another
    # host, and cannot use instance age as a proxy (a genomics step routinely
    # runs 4 to 24 hours).  So the operator reads the list, removes the ids
    # they know are live, and deletes the rest.

    @staticmethod
    def _age(created: Optional[str]) -> str:
        if not created:
            return "?"
        try:
            when = _dt.datetime.fromisoformat(created.replace("Z", "+00:00"))
        except ValueError:
            return "?"
        delta = _dt.datetime.now(_dt.timezone.utc) - when
        hours = delta.total_seconds() / 3600
        return f"{hours:.1f}h" if hours < 48 else f"{hours / 24:.1f}d"

    def _list_instances(self, api, args, log) -> None:
        servers = api.list_servers(
            name_prefix=None if args.all else "pype-wkr-"
        )
        if not servers:
            log.log.info("No instances found")
            return
        for server in servers:
            log.log.info(
                f"{server['id']}  {self._age(server.get('creation_date')):>6}  "
                f"{server.get('state', '?'):<10} "
                f"{server.get('commercial_type', '?'):<12} "
                f"{(server.get('public_ip') or {}).get('address') or '-':<15} "
                f"{server.get('name')}"
            )
        log.log.info(
            f"{len(servers)} instance(s). Some may belong to a running "
            f"pipeline: terminate only ids you know are idle."
        )

    def _list_volumes(self, log) -> None:
        volumes = self._storage_api().list_volumes(name_prefix="pype-")
        if not volumes:
            log.log.info("No pype-* volumes found")
            return
        for volume in volumes:
            attached = "attached" if volume.get("references") else "free"
            log.log.info(
                f"{volume['id']}  {self._age(volume.get('created_at')):>6}  "
                f"{volume.get('status', '?'):<12} {attached:<9} "
                f"{(volume.get('size') or 0) / 1_000_000_000:>7.1f} GB  "
                f"{volume.get('name')}"
            )
        log.log.info(f"{len(volumes)} volume(s)")

    def _list_snapshots(self, log) -> None:
        snapshots = self._storage_api().list_snapshots(name_prefix="pype-")
        if not snapshots:
            log.log.info("No pype-* snapshots found")
            return
        total = 0
        for snapshot in snapshots:
            size = (snapshot.get("size") or 0) / 1_000_000_000
            total += size
            log.log.info(
                f"{snapshot['id']}  "
                f"{self._age(snapshot.get('created_at')):>6}  "
                f"{snapshot.get('status', '?'):<12} {size:>7.1f} GB  "
                f"{snapshot.get('name')}"
            )
        log.log.info(f"{len(snapshots)} snapshot(s), {total:.1f} GB total")

    # --- destruction ----------------------------------------------------

    def _terminate(self, api, args, log) -> None:
        ids = list(args.ids)
        if args.older_than_hours is not None:
            cutoff = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(
                hours=args.older_than_hours
            )
            for server in api.list_servers(name_prefix="pype-wkr-"):
                created = server.get("creation_date")
                if not created:
                    continue
                try:
                    when = _dt.datetime.fromisoformat(
                        created.replace("Z", "+00:00")
                    )
                except ValueError:
                    continue
                if when < cutoff and server["id"] not in ids:
                    ids.append(server["id"])
        if not ids:
            log.log.info("Nothing to terminate")
            return
        self._delete_resources(
            ids,
            lambda sid: api.server_action(sid, "terminate"),
            "instance",
            log,
        )

    @staticmethod
    def _delete_resources(ids, delete, label, log) -> None:
        """Delete each id, reporting every outcome.

        One failure never stops the rest: a volume that is still attached is
        expected to refuse while its instance shuts down, and the operator
        should still see the others go.
        """
        failed = 0
        for resource_id in ids:
            try:
                delete(resource_id)
                log.log.info(f"Deleted {label} {resource_id}")
            except Exception as e:
                failed += 1
                log.log.warning(f"Failed to delete {label} {resource_id}: {e}")
        if failed:
            log.log.warning(
                f"{failed} of {len(ids)} {label}(s) could not be deleted"
            )

    def _parse(self, subparser, module_name, argv):
        """Build the verb parsers and parse what queues.py did not consume."""
        parser = self.add_parser(subparser)
        actions = parser.add_subparsers(dest="action")

        spawn = actions.add_parser(
            "spawn",
            help="Create an instance to use as coordinator or to prepare a worker image",
        )
        spawn.add_argument(
            "--type",
            dest="type",
            default=os.environ.get("SCW_SERVER_TYPE", "DEV1-S"),
            help="Scaleway instance type. Default: %(default)s",
        )
        spawn.add_argument(
            "--name",
            dest="name",
            default="pype-coordinator",
            help="Instance name. Default: %(default)s",
        )
        spawn.add_argument(
            "--image",
            dest="image",
            default=DEFAULT_IMAGE_LABEL,
            help="Base OS image label. Default: %(default)s",
        )

        save = actions.add_parser(
            "save-image",
            help="Snapshot a prepared instance as the pre-built worker image",
        )
        save.add_argument("server_id", help="Instance to snapshot")
        save.add_argument(
            "--image",
            dest="image",
            default=DEFAULT_IMAGE_LABEL,
            help="Base OS label the image was built from. Default: %(default)s",
        )
        save.add_argument(
            "--image-name",
            dest="image_name",
            default=None,
            help=(
                "Override the image name. Defaults to the name the queue looks "
                "for, pype-worker-<version>-<label>"
            ),
        )

        for verb, helptext in (
            (
                "save-registry",
                "Snapshot the profile registry so a future coordinator can "
                "adopt this profile without rebuilding it. Run on the "
                "coordinator, after compact.",
            ),
            (
                "restore-registry",
                "Find a saved profile registry by tag and write it to "
                "PYPE_SNAPSHOT_REGISTRY. Run on a fresh coordinator.",
            ),
        ):
            registry_parser = actions.add_parser(verb, help=helptext)
            registry_parser.add_argument(
                "--workflow",
                default=None,
                help="Workflow name, recorded as a tag",
            )
            registry_parser.add_argument(
                "--profile", default=None, help="Profile name, recorded as a tag"
            )
            registry_parser.add_argument(
                "--version",
                default=None,
                help=(
                    "Workflow version. Including it makes the saved registry "
                    "immutable: a new version saves a new snapshot and the old "
                    "one keeps describing the old version."
                ),
            )
            registry_parser.add_argument(
                "--modules-dir",
                default=None,
                help=(
                    "Workflow modules to bundle, or where to restore them. "
                    "Defaults to PYPE_MODULES on save, and on restore to the "
                    "path recorded when the bundle was saved."
                ),
            )
            if verb == "save-registry":
                registry_parser.add_argument(
                    "--no-modules",
                    action="store_true",
                    help=(
                        "Save the registry alone. A fresh coordinator will "
                        "then need 'pype registry install' before it can run "
                        "anything."
                    ),
                )
            else:
                registry_parser.add_argument(
                    "--force",
                    action="store_true",
                    help=(
                        "Replace the modules directory if it already exists "
                        "and is not empty"
                    ),
                )

        check_registry = actions.add_parser(
            "check-registry",
            help=(
                "Report registry entries whose snapshot no longer exists. "
                "Exits non-zero if a program is missing, since no job can "
                "succeed without it."
            ),
        )
        check_registry.add_argument(
            "--registry",
            default=None,
            help="Registry file to check. Default: PYPE_SNAPSHOT_REGISTRY",
        )

        compact = actions.add_parser(
            "compact",
            help=(
                "Merge the profile registry's sub-1GB snapshots into one, "
                "recovering the minimum-snapshot-size waste. Run on the "
                "coordinator instance."
            ),
        )
        compact.add_argument(
            "--max-size-gb",
            type=float,
            default=1.0,
            help=(
                "Merge snapshots at or below this size. Above it a snapshot "
                "wastes nothing and is left alone so jobs needing small files "
                "do not have to restore large ones. Default: %(default)s"
            ),
        )
        compact.add_argument(
            "--bin-size-gb",
            type=float,
            default=2.0,
            help=(
                "Cap on each merged volume. Below Scaleway's 1 GB floor a "
                "volume costs the same as a 1 GB one, so bins of this size "
                "recover the waste while keeping every restore at the floor. "
                "Set it very high to merge everything into one volume, at the "
                "cost of a step needing one small file restoring all of them. "
                "Default: %(default)s"
            ),
        )
        compact.add_argument(
            "--keep-originals",
            action="store_true",
            help=(
                "Rewrite the registry but do not delete the superseded "
                "snapshots, so they can be checked first"
            ),
        )
        compact.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be merged and stop",
        )

        instances = actions.add_parser(
            "instances",
            help="List pype worker instances (read-only)",
        )
        instances.add_argument(
            "--all",
            action="store_true",
            help="Include instances not named pype-wkr-*",
        )
        actions.add_parser(
            "volumes", help="List pype block volumes (read-only)"
        )
        actions.add_parser(
            "snapshots", help="List pype snapshots (read-only)"
        )

        terminate = actions.add_parser(
            "terminate",
            help=(
                "Terminate instances by id. These may include workers of a "
                "running pipeline: list them first and pass only ids you know "
                "are idle."
            ),
        )
        terminate.add_argument(
            "ids", nargs="*", help="Instance ids to terminate"
        )
        terminate.add_argument(
            "--older-than-hours",
            type=int,
            default=None,
            help=(
                "Also terminate every pype-wkr-* instance older than this. A "
                "genomics step can legitimately run for many hours, so choose "
                "a value larger than your longest job."
            ),
        )

        delete_volume = actions.add_parser(
            "delete-volume", help="Delete block volumes by id"
        )
        delete_volume.add_argument(
            "ids", nargs="+", help="Volume ids to delete"
        )

        delete_snapshot = actions.add_parser(
            "delete-snapshot", help="Delete snapshots by id"
        )
        delete_snapshot.add_argument(
            "ids", nargs="+", help="Snapshot ids to delete"
        )

        args = parser.parse_args(argv)
        if getattr(args, "action", None) is None:
            parser.print_help()
            sys.exit(0)
        return args

    def _compute_api(self) -> ScalewayComputeAPI:
        """Build the API client, naming the variable that is missing."""
        missing = [
            v
            for v in ("SCW_SECRET_KEY", "SCW_DEFAULT_ZONE")
            if not os.environ.get(v)
        ]
        if missing:
            raise PypeError(
                "Scaleway credentials incomplete: %s not set. See the Scaleway "
                "console, Identity and Access Management." % ", ".join(missing)
            )
        return ScalewayComputeAPI(
            os.environ["SCW_SECRET_KEY"],
            os.environ["SCW_DEFAULT_ZONE"],
            os.environ.get("SCW_DEFAULT_PROJECT_ID"),
        )

    def _storage_api(self) -> ScalewayStorageAPI:
        """Block-storage client, same credentials as _compute_api."""
        return ScalewayStorageAPI(
            os.environ["SCW_SECRET_KEY"],
            os.environ["SCW_DEFAULT_ZONE"],
            os.environ.get("SCW_DEFAULT_PROJECT_ID"),
        )

    def _spawn(self, api: ScalewayComputeAPI, args: Any, log: Any) -> None:
        """Create an instance, wait for it, and print how to reach it.

        Boots from the pre-built worker image when one exists, which is also
        what the queue does, so what you get here is what a worker gets.
        """
        ssh_key = read_ssh_pubkey()
        image_label = args.image
        wimg_name = worker_image_name(image_label)
        wimg = api.find_worker_image(wimg_name)
        if wimg:
            log.log.info(
                f"Using pre-built worker image {wimg_name} ({wimg['id']})"
            )
            image_id = wimg["id"]
            needs_init = False
        else:
            log.log.info(
                f"No image named {wimg_name}, booting {image_label} and provisioning "
                f"in place (~10 min). Snapshot it afterwards with: "
                f"pype queues scaleway save-image <server-id>"
            )
            image_id = api.find_image(image_label)["id"]
            needs_init = True

        log.log.info(f"Creating {args.type} instance {args.name!r}")
        server = api.create_server(
            args.name,
            args.type,
            image_id,
            bootstrap_cloud_init(ssh_key, needs_init),
        )
        server_id = server["id"]
        api.server_action(server_id, "poweron")
        server = api.wait_server(server_id, target="running", timeout=180)
        ip = server.get("public_ip", {}).get("address")
        log.log.info(f"Instance {server_id} running at {ip}")

        if not wait_ssh(ip, timeout=180, log=log.log):
            log.log.warning(
                f"SSH not reachable on {ip} after 180s; check the console"
            )
            return
        if needs_init and not wait_worker_ready(ip, log.log):
            log.log.warning(
                f"Provisioning did not finish in time; check "
                f"ssh ubuntu@{ip} tail -f /var/log/pype-init.log"
            )
            return

        log.log.info(f"Ready. ssh ubuntu@{ip}")
        log.log.info(
            "On the instance, export: "
            "PATH=/opt/pype-venv/bin:$PATH PYPE_OVERLAY_MODE=scaleway "
            "PYPE_DOCKER=singularity PYPE_SINGULARITY_CACHE=%s "
            "PYPE_SNAPSHOT_REGISTRY=%s, plus the SCW_* credentials"
            % (
                ScalewayQueue._WORKER_SIF_CACHE,
                ScalewayQueue._WORKER_SNAPSHOT_REGISTRY,
            )
        )
        log.log.info(
            f"Terminate with: pype queues scaleway terminate {server_id}"
        )
