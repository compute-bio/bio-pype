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
import contextlib
import datetime as _dt
import hashlib
import json
import logging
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

from collections import defaultdict
from collections.abc import Callable, Iterator

from pathlib import Path
from typing import Any, ClassVar, Optional

from pype.__config__ import (
    env_dict as PYPE_ENV_DICT,
    pype_config,
    PYPE_CARBON_CACHE,
    PYPE_MAX_JOBS_IN_QUEUE,
    PYPE_QUEUE_POLL_INTERVAL,
    PYPE_SNAPSHOT_REGISTRY,
    PYPE_TMP,
)
from pype.exceptions import PypeError
from pype.misc import read_json, SubcommandHelpFormatter
from pype.utils.logs import PipelineLogDir, QueueLogDir, SnippetLogDir
from pype.utils.overlay import OverlayVolume, get_build_context
from pype.utils.queue_base import BaseQueue
from pype.utils.queue_commands import (
    QueueCommandHandler,
    _update_command_requirements,
)
from pype.utils.queues import register  # noqa: F401 — queue module entry point
from pype.utils.queues import JobCountQuotaManager
from pype.utils.resource_matcher import parse_mem_to_gb
from pype.utils.runlock import CoordinatorLock
from pype.utils.runtime import JobStatus

SCW_INSTANCE_BASE = "https://api.scaleway.com/instance/v1/zones"
SCW_BLOCK_BASE = "https://api.scaleway.com/block/v1/zones"
SCW_MARKETPLACE_BASE = "https://api.scaleway.com/marketplace/v2"
SCW_METADATA_URL = "http://169.254.42.42/conf?format=json"

# For the parts of this module that hold no ExtLog: the API client, which is
# also constructed on a worker, and the module-level volume helpers.  A child of
# "pype.queues", which pype.logger attaches the run's handlers to, so records
# propagate into the run's log file and a retried request is traceable rather
# than silent.
_LOG = logging.getLogger("pype.queues.scaleway")


def _env_minutes(name: str, default: int) -> int:
    return int(os.environ.get(name, str(default))) * 60


# All snippet writes land on this block volume, never on the 20 GB root disk.
# 100 GB leaves headroom within a typical 500 GB SBS quota.
_DEFAULT_SCRATCH_SIZE_GB: int = int(
    os.environ.get("SCW_SCRATCH_SIZE_GB", "100")
)

# One constant for both the queue and the `pype queues scaleway` helpers: the
# label is part of the worker image name, so if the two disagree the queue
# fails to find the image the helper saved and reprovisions from the base OS.
DEFAULT_IMAGE_LABEL: str = os.environ.get("SCW_IMAGE_LABEL", "ubuntu_noble")

MAX_JOBS_IN_QUEUE: int = (
    PYPE_MAX_JOBS_IN_QUEUE if PYPE_MAX_JOBS_IN_QUEUE is not None else 8
)
POLL_INTERVAL: int = (
    PYPE_QUEUE_POLL_INTERVAL if PYPE_QUEUE_POLL_INTERVAL is not None else 15
)
# Fail a running instance whose SSH has been unreachable this long.
_UNRESPONSIVE_TIMEOUT_S: int = _env_minutes(
    "SCW_UNRESPONSIVE_TIMEOUT_MINUTES", 30
)
# Give up on an instance that never finishes provisioning (boot, SSH, seeding).
# Generous: a base-OS image installs singularity and a venv before it touches
# its ready marker.
_PROVISION_TIMEOUT_S: int = _env_minutes("SCW_PROVISION_TIMEOUT_MINUTES", 20)
# Grace for a job to reach its first line, measured from seeding rather than
# submission: everything it waits on has happened by then.
_JOB_START_GRACE_S: int = _env_minutes("SCW_JOB_START_GRACE_MINUTES", 10)
# Keep a failed job's instance for inspection.  Off by default: an instance
# kept is an instance billed, and nothing reclaims it.
_KEEP_FAILED_INSTANCES: bool = os.environ.get(
    "SCW_KEEP_FAILED_INSTANCES", ""
).lower() in ("1", "true", "yes")

# Reuse the instance of a job that exited nonzero, as for a success.  Off by
# default; a failed snippet usually leaves a healthy instance, but it is the
# likelier case for a bad one.
_REUSE_AFTER_FAILURE: bool = os.environ.get(
    "SCW_REUSE_AFTER_FAILURE", ""
).lower() in ("1", "true", "yes")

# An instance is billed for at least this long whether or not it runs anything,
# so a finished worker is kept for the next job until the window closes.  0
# turns reuse off.
_INSTANCE_REUSE_TTL_S: int = int(
    os.environ.get("SCW_INSTANCE_REUSE_TTL_S", "3600")
)
# Not worth keeping, or claiming, an instance with less paid time than this
# left: boot and seeding a new one is about as fast as the job's own start.
_REUSE_MIN_REMAINING_S: int = 180
# Share of an instance's RAM offered to a job as `mem`.  Setting a value smaller
# would leave the OS the remaining memory.
_MEM_FRACTION: float = 1.0

# How long a volume create refused for quota keeps retrying on a worker.  The
# coordinator's storage ledger is what keeps a run inside the quota; this is
# the backstop for what it cannot see (another run, a rough estimate).
_QUOTA_WAIT_S: int = int(os.environ.get("SCW_QUOTA_WAIT_S", "1800"))
_QUOTA_RETRY_S: int = 30
# The project's block storage quota, in GB of provisioned volumes.  A job is
# admitted only while its estimated volumes fit under it, so a full project
# keeps jobs pending instead of leaving booted, billed workers retrying.
# ponytail: a setting because reading the real quota needs an IAM call with
# organization scope; read it from the API if the default ever misleads.
_VOLUME_QUOTA_GB: float = float(os.environ.get("SCW_VOLUME_QUOTA_GB", "3000"))
# Kept free for what the ledger does not plan: the coordinator's own volumes
# during a merge, a harvest launched by hand.
_VOLUME_QUOTA_RESERVE_GB: float = float(
    os.environ.get("SCW_VOLUME_QUOTA_RESERVE_GB", "100")
)
# A batch lane: an instance that runs a batch's iterations one after another
# and keeps the snapshots they read restored and attached in between.  Kept
# volumes are mounted under here on the worker, one directory per snapshot id,
# so the mount table is the record of what is kept and nothing can go stale.
_KEPT_ROOT: str = "/var/lib/pype/kept"
# How long an idle lane outlives its paid hour while its batch still has
# iterations that are not ready yet; past the hour it bills by the minute.
_LANE_IDLE_GRACE_S: int = 120
# Scaleway's largest block volume.  The cap for a merge meant to end in one
# snapshot whatever its size.
_MAX_VOLUME_BYTES: int = 10_000_000_000_000
# Root disk of a worker, counted because an SBS root is a volume like any other.
_WORKER_ROOT_GB: float = 20.0


def _scratch_size_gb() -> float:
    """The snippet's own `scratch_gb` requirement, else the global default."""
    try:
        req = json.loads(os.environ.get("PYPE_SNIPPET_REQUIREMENTS") or "{}")
        return float(req.get("scratch_gb") or _DEFAULT_SCRATCH_SIZE_GB)
    except (ValueError, TypeError, AttributeError):
        return _DEFAULT_SCRATCH_SIZE_GB


# Runtime compaction of this run's harvest snapshots.  Every completed snippet
# snapshots its outputs, Scaleway bills a 1 GB floor per snapshot, and a wide
# DAG makes hundreds of nearly-empty ones.  Set SCW_RUNTIME_COMPACT=0 to leave
# them alone.
_RUNTIME_COMPACT: bool = os.environ.get(
    "SCW_RUNTIME_COMPACT", "1"
).lower() not in ("0", "false", "no")
# Merge only once this much is recoverable, so a run does not stop to reclaim
# a gigabyte.  Recoverable, not billed: a snapshot holding 900 MB wastes
# almost nothing and is left alone however many of them there are.
_RUNTIME_COMPACT_MIN_WASTE_GB: float = float(
    os.environ.get("SCW_COMPACT_MIN_WASTE_GB", "5")
)
_RUNTIME_COMPACT_BIN_GB: float = float(
    os.environ.get("SCW_COMPACT_BIN_SIZE_GB", "2")
)
# A Scaleway instance takes at most this many attached volumes, its root
# included.  Everything that attaches has to fit under it: a merge holds every
# source at once plus the destination it writes, and a worker holds one volume
# per input snapshot, one per program and its scratch.  Exceeding it fails the
# request outright with `volumes.16: extra keys not allowed`, which is how the
# first real compaction ended: 15 restored, the 16th refused.
_ATTACH_CEILING: int = int(os.environ.get("SCW_MAX_ATTACHED_VOLUMES", "16"))
# Used when the instance cannot be asked how many volumes it already has.
# Deliberately pessimistic: acting on a guessed-high budget is what the ceiling
# failure was, while a guessed-low one only costs a slower path.
_ATTACH_BUDGET_FALLBACK: int = 2
# Upper bound on one compaction pass, now that the budget itself is measured.
# Its remaining purpose is to bound how long the pass blocks the loop, which was
# about 105 seconds for 15 sources.
_MAX_COMPACT_SOURCES: int = int(os.environ.get("SCW_COMPACT_MAX_SOURCES", "14"))
# One free slot for the volume a merge writes into.
_COMPACT_RESERVED_SLOTS: int = 1
# What a snippet still has to attach after its inputs: the program snapshot its
# namespace needs, the scratch volume every write lands on, and the staging
# volume `harvest` writes while the inputs are still attached.
_SNIPPET_RESERVED_SLOTS: int = 3
# Passes per drain.  Each pass merges what fits, so a large backlog needs
# several; bounded so a drain cannot spin, and it stops early anyway as soon as
# a pass finds nothing worth merging.
_MAX_COMPACT_PASSES: int = 5

# Marks a snapshot holding a saved profile registry bundle. Module level
# because two very different things need it: `save-registry` writes it, and a
# run's compaction refuses to delete anything wearing it.
_REGISTRY_KIND_TAG: str = "pype-kind=profile-registry"
# Scaleway's minimum billable snapshot.
_SNAPSHOT_FLOOR_BYTES: int = 1_000_000_000

# Every rsync here runs against a freshly booted cloud instance whose sshd
# resets connections while cloud-init is still settling, so a single attempt is
# not a fair test of whether the instance is reachable.  Observed repeatedly as
# `kex_exchange_identification: read: Connection reset by peer`, seconds after
# _wait_ssh had already succeeded against the same address.
_RSYNC_ATTEMPTS: int = 3
_RSYNC_RETRY_S: int = 5
# ssh's own exit status when it could not carry the command at all: a refused or
# reset connection, a dead multiplexed master, a failed handshake.  A remote
# command that genuinely exits 255 is indistinguishable, and that is ssh's
# limitation rather than a choice here; nothing this module runs remotely does.
_SSH_TRANSPORT_RC: int = 255

# Every HTTP request in this module goes through _ScalewayAPI._call, so an
# unbounded one blocks whichever thread made it: on the loop thread that is the
# whole coordinator, and _wait_state's deadline cannot help because the block is
# inside its read().
_API_TIMEOUT_S: int = int(os.environ.get("SCW_API_TIMEOUT_SECONDS", "30"))
_API_ATTEMPTS: int = 4
_API_RETRY_BASE_S: float = 2.0
# Refusals that say nothing about this request in particular: a rate limiter, an
# overloaded gateway, a transient 5xx.  Safe to repeat for a method that carries
# no state change.
_API_RETRY_STATUSES: frozenset = frozenset({429, 500, 502, 503, 504})
# A POST creates something, and Scaleway returns no idempotency key, so a
# repeat can leave a second volume nobody tracks and nothing but the invoice
# says so.  Only these two are retried: 429 is the rate limiter refusing the
# request before it reached a handler, 503 is the service declining to take it.
# 500, 502 and 504 are all reachable *after* the resource was created.
_API_POST_RETRY_STATUSES: frozenset = frozenset({429, 503})

# Part of the worker image's name, and nothing more: one number, bumped by hand
# when there is a release worth naming.  It is *not* a cache key for the script
# below: an image is found by name, and rebuilding after changing the script is
# a manual step (`pype queues scaleway save-image`), like every other step of
# preparing an image.
#
# Worth knowing when you do rebuild: `find_worker_image` takes the first private
# image with this exact name, so delete the old one or the stale image keeps
# winning.  The venv is installed at build time and nothing updates it after,
# so an image not rebuilt runs an older pype than its coordinator: that is why
# one run recorded no output sizes and compaction correctly did nothing.
PYPE_SCW_WORKER_VERSION: str = "1.0.0"

# Touched by the init script when provisioning is complete; the job script
# polls for it before running any pype command.
WORKER_READY_MARKER: str = "/var/lib/cloud/pype-worker-ready"
_WORKER_INIT_SCRIPT_PATH: str = "/var/lib/cloud/pype-init.sh"

# Fallback when PYPE_SNAPSHOT_REGISTRY is unset: the same path on a worker,
# where cloud-init writes the registry the coordinator seeded.
_DEFAULT_SNAPSHOT_REGISTRY: str = "/var/lib/pype/snapshot_registry.json"

# Compaction has measured exactly what it will copy, so it needs only slack for
# filesystem variance rather than _volume_size's default 15%.
_COMPACT_BUFFER: float = 0.02


class _NothingToDo(Exception):
    """Internal signal: unwind compaction's setup without reporting a failure."""


# Worker-side state and markers.  Never /tmp: cloud-init's write_files and
# runcmd stages are minutes apart and a file staged in /tmp does not survive
# between them.  These also outlive the job, since the coordinator reads the
# exit code after the fact.  Created and chowned to ubuntu by the init script.
_WORKER_STATE_DIR: str = "/var/lib/pype"
_MARKER_MODULES_READY: str = f"{_WORKER_STATE_DIR}/modules_ready"
_MARKER_JOB_STARTED: str = f"{_WORKER_STATE_DIR}/job_started"
_MARKER_EXIT_CODE: str = f"{_WORKER_STATE_DIR}/exit_code"

# UserKnownHostsFile is not laziness about host keys: Scaleway recycles public
# IPs, so a stale entry makes ssh refuse outright (StrictHostKeyChecking=no
# permits a *new* key, never a changed one) and the coordinator cannot reach
# its own worker.  These instances live minutes and authenticate with a keypair
# this run generated for itself.
_SSH_OPTS: tuple[str, ...] = (
    "-o",
    "StrictHostKeyChecking=no",
    "-o",
    "UserKnownHostsFile=/dev/null",
    "-o",
    "LogLevel=ERROR",
    # A dropped connection is retried by the caller; these two make ssh itself
    # notice a wedged one instead of sitting in a read for the kernel's own
    # timeout, which outlasts every deadline in this module.
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=3",
)
# Deliberately *not* set: ConnectionAttempts. Every caller here already wraps a
# call in a hard subprocess timeout, and retrying is the job of `_poll_until`
# for the waiters and `_ssh_retrying` for one-shot calls. Letting ssh retry
# underneath both makes each layer's timeout a lie: with ConnectTimeout=5 and
# three attempts, `wait_ssh`'s 10 s probe was killed before ssh had finished
# trying, so a booting instance cost the full 10 s instead of failing fast, and
# a killed ssh can leave a control socket behind that disables multiplexing for
# every later call.

# Multiplexing is the one change that reduces how often sshd resets us rather
# than recovering from it: without it every status poll of every instance is a
# fresh TCP connection and key exchange, so ten instances mean ten handshakes
# per poll interval against hosts that have just booted.  With it each instance
# holds one connection that later polls and rsyncs ride through.
_SSH_CONTROL_PERSIST_S: int = 120


def _ssh_control_socket(key_path: Optional[str], ip: str) -> Optional[Path]:
    """The concrete socket path for *ip*, or None when not multiplexing.

    Named after the host rather than by ssh's `%C` hash so this module can
    compute it: a socket left behind by a killed ssh has to be removable, and
    `ssh -O exit` refuses a stale one instead of clearing it.  Every connection
    here is `ubuntu` on port 22, so the host alone identifies it.
    """
    if not key_path:
        return None
    return Path(os.path.dirname(key_path)) / f"cm-{ip}"


def _ssh_control_opts(key_path: Optional[str]) -> tuple[str, ...]:
    """Multiplexing options, sharing the lifetime of the run's key directory.

    The socket lives beside the per-run key, which the queue creates 0700 and
    removes in `_cleanup_queue`, so nothing new owns its lifecycle and no other
    user can pre-create the path.  Without a key there is no such directory and
    no multiplexing: that is the `pype queues scaleway spawn` case, a handful of
    calls made by hand.
    """
    if not key_path:
        return ()
    control = os.path.join(os.path.dirname(key_path), "cm-%h")
    return (
        "-o",
        "ControlMaster=auto",
        "-o",
        f"ControlPath={control}",
        "-o",
        f"ControlPersist={_SSH_CONTROL_PERSIST_S}",
    )


def _ssh_argv(key_path: Optional[str], extra: tuple[str, ...] = ()) -> list[str]:
    """`ssh` with the standard options, keyed when a key path is given."""
    key = ["-i", key_path] if key_path else []
    return ["ssh", *key, *_SSH_OPTS, *_ssh_control_opts(key_path), *extra]


def _ssh_rsh(key_path: str) -> str:
    """The same options as one string, for rsync's -e."""
    return " ".join(_ssh_argv(key_path))


def _ssh_run(
    ip: str,
    script: str,
    key_path: Optional[str] = None,
    connect_timeout: int = 5,
    timeout: int = 15,
    input: Optional[str] = None,
) -> subprocess.CompletedProcess:
    """Run one command on an instance over SSH.  Raises on timeout, as Popen does.

    *input* is fed to the remote command's stdin.

    A timeout kills ssh, which can leave a control socket it never finished
    setting up.  Cleared here, at the one place ssh is invoked, because a stale
    socket makes every later call to that host silently unmultiplexed: ssh
    reports it as a warning, which `LogLevel=ERROR` hides.
    """
    try:
        return subprocess.run(
            _ssh_argv(
                key_path,
                (
                    "-o",
                    f"ConnectTimeout={connect_timeout}",
                    f"ubuntu@{ip}",
                    script,
                ),
            ),
            capture_output=True,
            text=True,
            timeout=timeout,
            input=input,
        )
    except subprocess.TimeoutExpired:
        _ssh_drop_master(ip, key_path)
        raise


def _poll_until(
    check: Callable[[], bool],
    timeout: int,
    interval: int,
    on_error: Optional[Callable[[Exception], None]] = None,
) -> bool:
    """Call *check* until it is true or *timeout* elapses.

    An exception from *check* is a failed attempt, not an abort: these poll
    a booting instance, where a refused connection is the expected answer for
    the first minute.  *on_error* is how the caller reports one.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if check():
                return True
        except (subprocess.TimeoutExpired, subprocess.SubprocessError) as e:
            if on_error is not None:
                on_error(e)
        time.sleep(interval)
    return False


_WORKER_PYPE_BIN = "/opt/pype-venv/bin/pype"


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
    wget curl ca-certificates pciutils\
    util-linux e2fsprogs rsync git bzip2 rclone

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

# ---- NVIDIA driver (open modules, branch 580) ----
distro=ubuntu2404
arch=x86_64
branch=580

curl -fsSLO "https://developer.download.nvidia.com/compute/cuda/repos/${distro}/${arch}/cuda-keyring_1.1-1_all.deb"
dpkg -i cuda-keyring_1.1-1_all.deb
rm -f cuda-keyring_1.1-1_all.deb
apt-get update

apt-get install -y "nvidia-driver-pinning-${branch}"

apt-get install -yV \
    "libnvidia-compute-${branch}" \
    "nvidia-dkms-${branch}-open" \
    "nvidia-utils-${branch}" \
    "nvidia-compute-utils-${branch}"

dkms status | grep -q 'nvidia.*installed' || { echo "[pype-init] nvidia module failed to build"; exit 1; }

mkdir -p /etc/systemd/system/nvidia-persistenced.service.d
cat > /etc/systemd/system/nvidia-persistenced.service.d/10-gpu-present.conf <<'EOF'
[Unit]
ConditionPathExistsGlob=/sys/bus/pci/drivers/nvidia/0000:*
EOF
systemctl enable nvidia-persistenced


# Python venv with bio-pype
python3 -m venv /opt/pype-venv
/opt/pype-venv/bin/pip install --upgrade pip --quiet
/opt/pype-venv/bin/pip install git+https://codeberg.org/bio-pype/bio-pype.git

# pype on PATH for every shell, interactive or not.  A symlink rather than a
# PATH entry because a non-login ssh command (`ssh host pype ...`) reads no
# profile at all, and the coordinator is driven both ways.
ln -sf /opt/pype-venv/bin/pype /usr/local/bin/pype
ln -sf /opt/pype-venv/bin/pype-activate /usr/local/bin/pype-activate || true

# Set PYPE_OVERLAY_MODE, PYPE_SINGULARITY_CACHE, PYPE_CONDA and PYPE_DOCKER
# in the profile.d script so they are available to every shell.
#
cat > /etc/profile.d/pype.sh <<'EOF'
export PYPE_OVERLAY_MODE=scaleway
export PYPE_SINGULARITY_CACHE=/opt/sif
export PYPE_CONDA=micromamba
export PYPE_DOCKER=singularity
EOF
chmod 644 /etc/profile.d/pype.sh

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
    return _poll_until(
        lambda: _ssh_run(ip, "true", key_path, timeout=10).returncode == 0,
        timeout,
        interval=5,
        on_error=lambda e: log
        and log.warning(f"SSH readiness check failed for {ip}: {e}"),
    )


def wait_cloud_init(
    ip: str, key_path: Optional[str], timeout: int, log: Any = None
) -> bool:
    """Poll until cloud-init has finished on *ip*. True if it finished in time.

    `wait_ssh` returning True only means sshd answered once. cloud-init is
    still running then, and it goes on to process write_files, runcmd and its
    own ssh module, which regenerates host keys and restarts sshd. A
    connection landing in that restart is accepted and then closed during the
    banner exchange, which is what
    `kex_exchange_identification: read: Connection reset by peer` is, and it
    was resetting the seeding rsyncs seconds after ssh had demonstrably
    worked.

    `/var/lib/cloud/instance/boot-finished` is cloud-init's own completion
    marker and exists on every cloud-init image, unlike WORKER_READY_MARKER
    which is baked into a pre-built image and so is already there on boot.
    """
    return _poll_until(
        lambda: _ssh_run(
            ip,
            "test -f /var/lib/cloud/instance/boot-finished",
            key_path,
            timeout=15,
        ).returncode
        == 0,
        timeout,
        interval=5,
        on_error=lambda e: log
        and log.warning(f"cloud-init check failed for {ip}: {e}"),
    )


def wait_worker_ready(ip: str, log: Any, timeout: int = 600) -> bool:
    """Poll an instance for WORKER_READY_MARKER, i.e. provisioning finished.

    The queue does this from inside the job script; a hand-driven instance has
    no job script, so the caller waits here instead.
    """
    log.info(
        f"Waiting for provisioning (follow: ssh ubuntu@{ip} "
        f"tail -f /var/log/pype-init.log)"
    )
    return _poll_until(
        lambda: _ssh_run(
            ip,
            f"test -f {WORKER_READY_MARKER}",
            connect_timeout=10,
            timeout=20,
        ).returncode
        == 0,
        timeout,
        interval=15,
        on_error=lambda e: log.warning(
            f"Ready-marker check failed for {ip}: {e}"
        ),
    )


# ===========================================================================
# Snapshot registry
# ===========================================================================


class SnapshotRegistry:
    """Local JSON registry mapping paths and program keys to Scaleway snapshot IDs.

    Two key spaces:
      data entries    keyed by file path: "/data/sample.bam"
      program entries keyed by "{profile_name}/programs/{program_key}"

    One process routinely holds several of these: a profile build keeps one
    for its whole run while each snippet builds its own inside Command.run().
    So the file on disk, not any instance's dict, is the authority: reads
    re-read it and writes merge into it.
    """

    def __init__(self, path: Path, log: Any = None):
        self.path = path
        self.log = log
        self._mtime_ns: Optional[int] = None
        self._data: dict[str, dict] = {}
        self._refresh()

    def _load(self) -> dict:
        # An unreadable registry reads as empty, which is safe to continue on
        # but never harmless: every program and reference this run needs is in
        # here, and losing one surfaces much later as a missing conda prefix or
        # a re-pulled image.  read_json says so.
        return read_json(self.path, self.log, "snapshot registry")

    def _refresh(self) -> None:
        """Reload if the file changed since this instance last looked at it."""
        try:
            mtime_ns = self.path.stat().st_mtime_ns
        except FileNotFoundError:
            # Not written yet.  Keep what we have; a write recreates it.
            return
        except OSError as e:
            if self.log:
                self.log.log.warning(
                    f"Cannot stat snapshot registry {self.path}, serving a "
                    f"possibly stale copy: {e}"
                )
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
        size_bytes: Optional[int] = None,
    ) -> None:
        """Record where a path lives, and how big it was when written.

        *size_bytes* is what the file measured at harvest time, kept because
        it is free there and unobtainable later: once the overlay is torn down
        the path exists only inside a snapshot, and reading its size back would
        mean restoring and attaching a volume. Optional, so an entry written by
        an older version simply has no size and callers fall back.
        """
        entry: dict = {
            "snapshot_id": snapshot_id,
            "in_snapshot_path": in_snapshot_path,
        }
        if bind_path:
            entry["bind_path"] = bind_path
        if size_bytes is not None:
            entry["size_bytes"] = size_bytes
        self._refresh()
        self._data[key] = entry
        self.save()

    def data(self) -> dict:
        self._refresh()
        return dict(self._data)


# ===========================================================================
# Scaleway API clients  (ported from POC, sudo removed — instance runs as root)
# ===========================================================================


class _ScalewayAPI:
    """Shared credentials and one HTTP call for every Scaleway endpoint.

    Each API family differs only in its base URL and in whether an empty body
    comes back as 204 or as zero bytes, so both are handled here rather than
    once per client.
    """

    def __init__(
        self, secret_key: str, zone: str, project_id: Optional[str] = None
    ):
        self.secret_key = secret_key
        self.zone = zone
        self.project_id = project_id

    def _call(
        self,
        url: str,
        method: str = "GET",
        body: Optional[Any] = None,
        api: str = "API",
        content_type: str = "application/json",
    ) -> dict:
        """One Scaleway request, turning an HTTP error into a readable one.

        The server's response body carries the reason a request was refused
        (a quota, a precondition, a name already taken), and callers match on
        it — `create_volume_from_snapshot` retries on precondition_failed and
        `_submit_job` bounces a job on a quota error — so it must reach the
        message rather than being reduced to a status code.

        Bounded and timed, because this is the funnel for every request the
        module makes, on the coordinator and on a worker alike.  A refusal that
        says nothing about this request (a rate limiter, an overloaded gateway)
        is repeated rather than turned into a failed job or a failed
        provisioning; see `_retryable`, which is deliberately narrower for a
        POST.
        """
        if body is not None and content_type == "application/json":
            body = json.dumps(body).encode()
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "X-Auth-Token": self.secret_key,
                "Content-Type": content_type,
            },
            method=method,
        )
        # At least one attempt, so `error` below is always bound and this can
        # never fall out of the loop with nothing returned and nothing raised.
        for attempt in range(1, max(1, _API_ATTEMPTS) + 1):
            try:
                with urllib.request.urlopen(
                    req, timeout=_API_TIMEOUT_S
                ) as resp:
                    if resp.status == 204:
                        return {}
                    raw = resp.read()
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                # Read once: the body is a stream and the message needs it.
                detail = exc.read().decode(errors="replace")
                error = RuntimeError(
                    f"Scaleway {api} {method} {url}: HTTP {exc.code}: {detail}"
                )
                retry = self._retryable(method, exc.code)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                error = RuntimeError(
                    f"Scaleway {api} {method} {url}: {type(exc).__name__}: "
                    f"{exc}"
                )
                # No response arrived, so a POST may or may not have created
                # the resource.  Repeating one is how a second volume appears
                # with nothing tracking it.
                retry = method != "POST"
            if not retry or attempt >= _API_ATTEMPTS:
                raise error
            delay = _API_RETRY_BASE_S * (2 ** (attempt - 1))
            _LOG.warning(
                f"{api} {method} {url} failed (attempt {attempt}/"
                f"{_API_ATTEMPTS}), retrying in {delay:.0f}s: {error}"
            )
            time.sleep(delay)

    @staticmethod
    def _retryable(method: str, status: int) -> bool:
        """Whether repeating this request cannot create a second anything."""
        if method == "POST":
            return status in _API_POST_RETRY_STATUSES
        return status in _API_RETRY_STATUSES

    def _instance_request(
        self, method: str, path: str, body: Optional[dict] = None
    ) -> dict:
        return self._call(
            f"{SCW_INSTANCE_BASE}/{self.zone}/{path}",
            method,
            body,
            "Instance API",
        )

    def _wait_state(
        self,
        read: Callable[[], dict],
        what: str,
        target: str,
        field: str = "status",
        timeout: int = 300,
        interval: int = 5,
    ) -> dict:
        """Poll a resource until *field* reaches *target*.

        An 'error' state is final and raises immediately rather than being
        waited out: every caller is holding up a job while it waits.
        """
        deadline = time.time() + timeout
        state = None
        while time.time() < deadline:
            data = read()
            state = data.get(field, "")
            if state == target:
                return data
            if state == "error":
                raise RuntimeError(f"{what} entered error state")
            time.sleep(interval)
        raise TimeoutError(
            f"{what}: {field}={state!r}, waited {timeout}s for {target!r}"
        )


class ScalewayStorageAPI(_ScalewayAPI):
    """Volumes and snapshots via the SBS block API (block/v1alpha1)."""

    def _block_request(
        self, method: str, path: str, body: Optional[dict] = None
    ) -> dict:
        return self._call(
            f"{SCW_BLOCK_BASE}/{self.zone}/{path}", method, body, "Block API"
        )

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
                # precondition_failed here means the snapshot is still being
                # written; anything else is not going to improve by waiting.
                if "precondition_failed" not in str(exc):
                    raise
                if attempt == retries - 1:
                    raise
                time.sleep(min(retry_delay * (1.5**attempt), 60.0))
        raise RuntimeError(  # unreachable; keeps the return type honest
            f"Volume {name!r} from snapshot {snapshot_id}: retries exhausted"
        )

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

    def delete_volume(self, volume_id: str) -> None:
        self._block_request("DELETE", f"volumes/{volume_id}")

    def _get_server_volumes(self, server_id: str) -> dict:
        server = self._instance_request("GET", f"servers/{server_id}")["server"]
        return server.get("volumes", {})

    def count_attached_volumes(self, server_id: str) -> int:
        """Volumes attached to *server_id* right now, its root included.

        The one number every attach has to budget against; see
        `_attach_budget`.
        """
        return len(self._get_server_volumes(server_id))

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
        return self._wait_state(
            lambda: self.get_volume(volume_id),
            f"Volume {volume_id}",
            target,
            timeout=timeout,
            interval=2,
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
        return self._wait_state(
            lambda: self.get_snapshot(snapshot_id),
            f"Snapshot {snapshot_id}",
            "available",
            timeout=timeout,
        )


class ScalewayComputeAPI(_ScalewayAPI):
    """Scaleway instance lifecycle operations."""

    # The compute client talks only to the instance API, so its one request
    # helper is that one under the name the rest of the class uses.
    _request = _ScalewayAPI._instance_request

    def _marketplace_request(
        self, path: str, params: Optional[dict] = None
    ) -> dict:
        qs = ("?" + urllib.parse.urlencode(params)) if params else ""
        return self._call(
            f"{SCW_MARKETPLACE_BASE}/{path}{qs}", api="Marketplace"
        )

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
        quoted = urllib.parse.quote(name)
        data = self._request("GET", f"images?name={quoted}&public=false")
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
        root_gb: Optional[int] = None,
    ) -> dict:
        body: dict = {
            "name": name,
            "commercial_type": server_type,
            "image": image_id,
        }
        if root_gb:
            # The block root defaults to the image's size (about 10 GB);
            # cloud-init grows the filesystem into the larger volume.
            body["volumes"] = {
                "0": {
                    "volume_type": "sbs_volume",
                    "boot": True,
                    "size": root_gb * 10**9,
                }
            }
        if self.project_id:
            body["project"] = self.project_id
        server = self._request("POST", "servers", body)["server"]
        if user_data:
            self._call(
                f"{SCW_INSTANCE_BASE}/{self.zone}/servers/{server['id']}"
                f"/user_data/cloud-init",
                "PATCH",
                user_data.encode(),
                "Instance API",
                content_type="text/plain",
            )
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
        return self._wait_state(
            lambda: self.get_server(server_id),
            f"Server {server_id}",
            target,
            field="state",
            timeout=timeout,
        )

    def _wait_available(
        self, path: str, key: str, what: str, timeout: int
    ) -> dict:
        """Poll an instance-API resource until its state is 'available'."""
        return self._wait_state(
            lambda: self._request("GET", path)[key],
            what,
            "available",
            field="state",
            timeout=timeout,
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

        Two paths, because Scaleway rejects the same flow on both root volume
        types: block storage must be *stopped* and snapshotted explicitly,
        while local storage (l_ssd, the DEV1-* range) uses the `backup` action
        and must be *running* (stopping it first returns HTTP 500).

        Returns the image id. Name it with worker_image_name() so
        _initialize_queue finds it next run.
        """
        server = self.get_server(server_id)
        volumes = server.get("volumes", {})
        root_vol = volumes.get("0", {})
        arch = server.get("arch", "x86_64")

        # Snapshotting is the point of no return, so check the thing the image
        # exists to carry while the instance can still be inspected.
        ip = (server.get("public_ip") or {}).get("address")
        if server["state"] == "running" and ip:
            probe = _ssh_run(
                ip, f"test -x {_WORKER_PYPE_BIN}", connect_timeout=10, timeout=20
            )
            if probe.returncode != 0:
                raise RuntimeError(
                    f"{_WORKER_PYPE_BIN} is missing on {server_id} ({ip}); "
                    f"not saving an image without pype. Look at "
                    f"/var/log/pype-init.log on the instance."
                )
        else:
            log.warning(
                f"{server_id} is not running, cannot check that pype is "
                f"installed before snapshotting"
            )

        if root_vol.get("volume_type", "") in ("b_ssd", "sbs_volume"):
            if server["state"] != "stopped":
                log.info(f"Stopping {server_id} for a clean snapshot")
                self.server_action(server_id, "poweroff")
                self.wait_server(server_id, target="stopped", timeout=120)
            self._detach_extra_volumes(server_id, volumes, log)

            log.info(f"Snapshotting root volume {root_vol['id']}")
            if root_vol["volume_type"] == "sbs_volume":
                # A block volume is unknown to the Instance API's snapshots.
                blocks = ScalewayStorageAPI(
                    self.secret_key, self.zone, self.project_id
                )
                snap_id = blocks.create_snapshot(root_vol["id"], name)["id"]
                blocks.wait_snapshot(snap_id, timeout)
            else:
                snap_body: dict = {"name": name, "volume_id": root_vol["id"]}
                if self.project_id:
                    snap_body["project"] = self.project_id
                snap_id = self._request("POST", "snapshots", snap_body)[
                    "snapshot"
                ]["id"]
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


def _parse_scw_time(value: Optional[str]) -> Optional[_dt.datetime]:
    """A Scaleway RFC-3339 timestamp as an aware datetime, or None."""
    if not value:
        return None
    try:
        return _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _needs(requirements: dict[str, Any]) -> tuple[int, float, int]:
    """(ncpu, mem in GB, gpu) a job asks for, as the matcher reads them."""
    return (
        int(requirements.get("ncpu", 1)),
        parse_mem_to_gb(str(requirements.get("mem", "1G"))),
        int(requirements.get("gpu", 0)),
    )


def _type_fits(specs: dict[str, Any], requirements: dict[str, Any]) -> bool:
    ncpu, mem_gb, gpu = _needs(requirements)
    return (
        # The worker image is x86_64; an arm64 type is refused at creation.
        specs.get("arch", "x86_64") == "x86_64"
        and int(specs.get("ncpus", 0)) >= ncpu
        and specs.get("ram", 0) / (1024**3) >= mem_gb
        and int(specs.get("gpu", 0)) >= gpu
    )


def _select_instance_type(
    server_types: dict[str, dict],
    requirements: dict[str, Any],
) -> Optional[str]:
    """Return the cheapest Scaleway instance type that satisfies requirements.

    Parses ncpu/mem/gpu from requirements (same keys as SLURM/HPC queues).
    Sorts candidates by hourly_price ascending; falls back to (ncpus, ram).
    Returns None if nothing fits.
    """

    candidates: list[tuple] = [
        (
            float(specs.get("hourly_price", 0) or 0),
            int(specs.get("ncpus", 0)),
            specs.get("ram", 0) / (1024**3),
            type_name,
        )
        for type_name, specs in server_types.items()
        if _type_fits(specs, requirements)
    ]
    return min(candidates)[3] if candidates else None


def _largest_cpu_type(server_types: dict[str, dict]) -> Optional[str]:
    """The biggest x86_64 type without a GPU, for a request nothing satisfies."""
    cpu = [
        (int(sp.get("ncpus", 0)), sp.get("ram", 0), name)
        for name, sp in server_types.items()
        if sp.get("arch", "x86_64") == "x86_64" and not int(sp.get("gpu", 0))
    ]
    return max(cpu)[2] if cpu else None


def _scaled_requirements(
    requirements: dict[str, Any], specs: dict[str, Any]
) -> dict[str, Any]:
    """`ncpu`/`mem` a job is given on an instance with *specs*.

    The instance is paid for whole, so cores and RAM the job did not ask for
    would sit idle.  Only ever raised: a requirement above the instance (a
    fallback type, a wrong spec table) is passed through, never lowered.
    """
    ncpu, mem_gb, _gpu = _needs(requirements)
    return {
        "ncpu": max(ncpu, int(specs.get("ncpus", 0))),
        "mem": "%dG"
        % max(
            math.ceil(mem_gb),
            math.floor(specs.get("ram", 0) / (1024**3) * _MEM_FRACTION),
        ),
    }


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


def _warn(log: Any, message: str) -> None:
    """Warn through an ExtLog provider when there is one, else `_LOG`.

    The API command handler's log is optional, and a helper shared with the
    queue must not be the place that discovers it.
    """
    (log.log if log is not None else _LOG).warning(message)


def _ssh_transport_failed(result: Optional[subprocess.CompletedProcess]) -> bool:
    """Whether ssh itself failed, as opposed to the command it carried.

    ssh reports its own failures as exit status 255 rather than by raising, so a
    reset connection and a remote command that exited nonzero are the same thing
    to a caller that only reads `returncode`.  Conflating them is how the
    unresponsiveness timeout came to exempt the instances it exists to catch: a
    255 every cycle was recorded as a successful connection.
    """
    return result is not None and result.returncode == _SSH_TRANSPORT_RC


def _ssh_drop_master(ip: str, key_path: Optional[str]) -> None:
    """Tear down the multiplexed connection to *ip*, if there is one.

    Called after a transport failure or a timeout so the next attempt builds a
    fresh connection.  Otherwise one wedged master answers 255 for every later
    poll and rsync, and an instance that is perfectly healthy is failed for being
    unresponsive.  Best effort by nature: usually there is nothing to close, and
    `ssh -O exit` says so on stderr.

    The socket is then unlinked if it is still there, because `-O exit` asks a
    *live* master to leave and refuses a stale one, and a stale socket is
    exactly what a killed ssh leaves behind.
    """
    socket = _ssh_control_socket(key_path, ip)
    if socket is None:
        return
    with contextlib.suppress(Exception):
        subprocess.run(
            _ssh_argv(key_path, ("-O", "exit", f"ubuntu@{ip}")),
            capture_output=True,
            timeout=10,
        )
    with contextlib.suppress(OSError):
        socket.unlink(missing_ok=True)


def _ssh_retrying(
    ip: str,
    script: str,
    key_path: Optional[str],
    label: str,
    log: Any,
    timeout: int = 30,
) -> Optional[subprocess.CompletedProcess]:
    """`_ssh_run`, repeating a transport failure but never a command failure.

    Returns whatever the remote command produced, including a nonzero exit
    status, which is an answer and not something to retry.  None means ssh never
    got through, which callers report rather than acting on.
    """
    for attempt in range(1, _RSYNC_ATTEMPTS + 1):
        try:
            result = _ssh_run(ip, script, key_path, timeout=timeout)
            reason: Any = result.stderr.strip() or "exit status 255"
        except (subprocess.TimeoutExpired, subprocess.SubprocessError) as e:
            result, reason = None, e
        if result is not None and not _ssh_transport_failed(result):
            return result
        _ssh_drop_master(ip, key_path)
        if attempt < _RSYNC_ATTEMPTS:
            _warn(
                log,
                f"{label}: SSH attempt {attempt}/{_RSYNC_ATTEMPTS} to {ip} "
                f"failed, retrying: {reason}",
            )
            time.sleep(_RSYNC_RETRY_S)
    _warn(
        log,
        f"{label}: SSH to {ip} failed after {_RSYNC_ATTEMPTS} attempts: "
        f"{reason}",
    )
    return None


def _rsync_retrying(cmd: list, label: str, log: Any) -> bool:
    """Run an rsync, retrying a reset connection. True if it eventually ran.

    Every rsync in this module talks to an instance that has just booted, and
    sshd there resets connections while cloud-init settles: a reset seconds
    after `_wait_ssh` succeeded against the same address is routine, not a
    verdict on the instance. Retrying is what makes the outcome depend on the
    instance rather than on which call happened to land in the gap.

    Returns rather than raises, because callers differ on what a failure
    means: seeding an instance must abort provisioning, refreshing its carbon
    cache must not.
    """
    for attempt in range(1, _RSYNC_ATTEMPTS + 1):
        try:
            subprocess.run(cmd, timeout=120, check=True, capture_output=True)
            return True
        except Exception as e:
            last = e
            if attempt < _RSYNC_ATTEMPTS:
                log.log.warning(
                    f"{label} rsync attempt {attempt}/{_RSYNC_ATTEMPTS} "
                    f"failed, retrying: {e}"
                )
                time.sleep(_RSYNC_RETRY_S)
    log.log.warning(
        f"{label} rsync failed after {_RSYNC_ATTEMPTS} attempts: {last}"
    )
    return False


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


def _require_rclone() -> None:
    """Fail with the package name rather than a traceback from subprocess."""
    if shutil.which("rclone") is None:
        raise PypeError(
            "rclone is not installed, and the results harvest uploads with "
            "it. On the coordinator image: apt-get install -y rclone. An "
            "image built before it was added to WORKER_INIT_SCRIPT predates "
            "it; rebuild with 'pype queues scaleway save-image'."
        )


def _rclone_remote_env() -> dict[str, str]:
    """Configure the `scw` remote entirely from the environment.

    rclone reads a remote's settings from RCLONE_CONFIG_<NAME>_* when no
    config file names it, so nothing has to be written to disk or set up by
    hand before the verb runs.
    """
    missing = [
        v
        for v in ("SCW_ACCESS_KEY", "SCW_SECRET_KEY", "SCW_DEFAULT_ZONE")
        if not os.environ.get(v)
    ]
    if missing:
        raise PypeError(
            "Scaleway Object Storage credentials incomplete: %s not set. The "
            "access key pairs with the secret key already used for the API; "
            "both are in the console under Identity and Access Management."
            % ", ".join(missing)
        )
    # Object Storage is regional while the queue is zonal: fr-par-1 is a zone
    # in the fr-par region, and the endpoint is named for the region.
    zone = os.environ["SCW_DEFAULT_ZONE"]
    region = zone.rsplit("-", 1)[0] if zone[-1].isdigit() else zone
    env = dict(os.environ)
    env.update(
        {
            "RCLONE_CONFIG_SCW_TYPE": "s3",
            "RCLONE_CONFIG_SCW_PROVIDER": "Scaleway",
            "RCLONE_CONFIG_SCW_ACCESS_KEY_ID": os.environ["SCW_ACCESS_KEY"],
            "RCLONE_CONFIG_SCW_SECRET_ACCESS_KEY": os.environ["SCW_SECRET_KEY"],
            "RCLONE_CONFIG_SCW_REGION": region,
            "RCLONE_CONFIG_SCW_ENDPOINT": f"s3.{region}.scw.cloud",
        }
    )
    return env


def _rclone_check_bucket(bucket: str, env: dict[str, str], log: Any) -> None:
    """Fail early if the bucket is missing or the credentials do not reach it.

    Scaleway supports HeadBucket, and the copies run with
    --s3-no-check-bucket so the verb never silently creates one; this is the
    one place that asks.
    """
    result = subprocess.run(
        ["rclone", "lsd", f"scw:{bucket}", "--max-depth", "1"],
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise PypeError(
            f"Cannot reach bucket {bucket!r}: {result.stderr.strip()}. Check "
            f"the name, that it exists in region "
            f"{env.get('RCLONE_CONFIG_SCW_REGION', '?')}, and that "
            f"SCW_ACCESS_KEY has access to it."
        )
    log.log.debug(f"Bucket {bucket} is reachable")


def _rclone_copy(
    root: str,
    rel_paths: list[str],
    bucket: str,
    prefix: str,
    env: dict[str, str],
    log: Any,
) -> None:
    """Copy *rel_paths*, resolved under *root*, to bucket/prefix/<rel_path>.

    One invocation per source tree rather than one per file, and --files-from
    is what makes the object key come out as the file's original path: rclone
    preserves each entry's path relative to *root*, and both the in-snapshot
    layout and an absolute path under `/` already are that path.
    """
    paths = [p for p in rel_paths if p]
    if len(paths) != len(rel_paths):
        # A registry entry naming a snapshot but no path inside it: the file
        # is unreachable, and dropping it quietly would report a clean harvest
        # that silently delivered fewer results than it claimed.
        raise PypeError(
            f"{len(rel_paths) - len(paths)} output(s) have a snapshot but no "
            f"path recorded inside it, so they cannot be read. The working "
            f"registry is malformed for those entries."
        )
    if not paths:
        return
    with tempfile.NamedTemporaryFile(
        "wt", prefix="rclone-files-", suffix=".txt", delete=False
    ) as f:
        f.write("\n".join(paths) + "\n")
        list_file = f.name
    try:
        result = subprocess.run(
            [
                "rclone",
                "copy",
                root,
                f"scw:{bucket}/{prefix}",
                "--files-from",
                list_file,
                "--s3-no-check-bucket",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
    finally:
        os.unlink(list_file)
    if result.returncode != 0:
        raise PypeError(
            f"rclone exited {result.returncode} uploading to "
            f"{bucket}/{prefix}: {result.stderr.strip()}"
        )
    log.log.info(f"Uploaded {len(paths)} file(s) from {root}")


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


# ext4 charges for more than the bytes it stores: every file rounds up to a
# 4 KiB block and the journal is a fixed cost. Sizing on apparent bytes alone
# made a 1.21 GiB env overflow a 1.4 GiB volume.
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


def _set_config_setting(key: str, value: str) -> Optional[str]:
    """Set *key* in pype's config file, leaving every other line as it was.

    Local rather than beside `load_config`, so nothing in core changes for one
    verb's convenience.  An existing key is rewritten where it stands, so its
    position and the comments around it survive: this file is hand-edited, and
    it holds the API token and the carbon settings as well as this.

    Returns the value that was there before, or None.
    """
    lines: list[str] = []
    if os.path.isfile(pype_config):
        with open(pype_config, "rt") as handle:
            lines = handle.readlines()

    previous, written, out = None, False, []
    for line in lines:
        stripped = line.strip()
        name = stripped.partition("=")[0].strip()
        if stripped.startswith("#") or "=" not in stripped or name != key:
            out.append(line)
            continue
        # load_config strips quotes and inline comments; match it, so a caller
        # comparing this against a path sees what pype would have read.
        previous = (
            stripped.partition("=")[2].split("#", 1)[0].strip().strip("\"'")
        )
        if not written:
            out.append(f"{key}={value}\n")
            written = True
    if not written:
        if out and not out[-1].endswith("\n"):
            out[-1] += "\n"
        out.append(f"{key}={value}\n")

    os.makedirs(os.path.dirname(pype_config) or ".", exist_ok=True)
    tmp = f"{pype_config}.tmp.{os.getpid()}"
    with open(tmp, "wt") as handle:
        handle.writelines(out)
    os.replace(tmp, pype_config)
    return previous


def _build_registry_snapshots(log: Any = None) -> set:
    """Snapshot ids the machine level profile registry owns.

    The boundary a run must not cross, defined once because two very different
    callers need the same answer: the queue's compaction, and `harvest-results
    --purge`.  Both would otherwise destroy a profile, since a run's saved
    registry is the *merged* view and a program is indistinguishable from an
    output by key (reference data is keyed by its path too).

    By snapshot id rather than by key: the snapshot is what a delete destroys,
    and a run that re-harvests one of those paths writes a snapshot of its own,
    which is its to remove.
    """
    build_registry = PYPE_SNAPSHOT_REGISTRY or _DEFAULT_SNAPSHOT_REGISTRY
    entries = read_json(build_registry, log, "profile build registry")
    return {
        entry.get("snapshot_id")
        for entry in entries.values()
        if isinstance(entry, dict) and entry.get("snapshot_id")
    }


def _attach_budget(
    api: ScalewayStorageAPI,
    server_id: str,
    reserve: int,
    log: Any = None,
) -> int:
    """How many more volumes may be attached, keeping *reserve* slots free.

    Measured rather than assumed.  Both callers used to work from a constant
    chosen to sit "well below" the ceiling, which is a guess in the one place a
    guess is expensive: too high fails the request and loses the whole pass, too
    low leaves storage unmerged or copies data that need not be copied.  What
    the instance already holds is knowable, and it differs between a coordinator
    carrying volumes of its own and a freshly booted worker.
    """
    try:
        # int() inside the try: an answer that is not a number is the same
        # problem as no answer, and must not raise out of a budget check.
        attached = int(api.count_attached_volumes(server_id))
    except Exception as e:
        _warn(
            log,
            f"Could not count the volumes attached to {server_id}, assuming "
            f"room for {_ATTACH_BUDGET_FALLBACK}: {e}",
        )
        return _ATTACH_BUDGET_FALLBACK
    return max(0, _ATTACH_CEILING - attached - reserve)


def _restore_and_mount(
    api: ScalewayStorageAPI,
    server_id: str,
    snapshot_id: str,
    vol_name: str,
    mountpoint: Path,
) -> tuple[str, str]:
    """CoW-restore snapshot -> attach -> mount read-only.
    Returns (volume_id, device)."""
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
    """Create a volume -> attach -> format ext4 -> mount rw.
    Returns (volume_id, device)."""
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


class _Staged:
    """The mountpoint a `staging_volume` block writes into, plus its result."""

    def __init__(self, mount: Path, vol_id: str):
        self.mount = mount
        self.vol_id = vol_id
        self.snapshot_id: Optional[str] = None


@contextlib.contextmanager
def staging_volume(
    api: ScalewayStorageAPI,
    server_id: str,
    vol_name: str,
    snap_name: str,
    data_bytes: int,
    entries: int,
    log: Any = None,
    tags: Optional[list[str]] = None,
    buffer: float = 0.15,
    prefix: str = "cow-stage-",
    on_created: Optional[Callable[[str], None]] = None,
    on_released: Optional[Callable[[str], None]] = None,
) -> Iterator[_Staged]:
    """Provision a volume sized for the data, take a snapshot of what is written.

    Every caller that turns local files into a snapshot does the same five
    things around its own copy loop: size the volume, provision and mount it,
    write, unmount and snapshot, then release the volume whatever happened.
    Getting the failure path wrong here leaks a volume that stays attached to
    the instance and bills until someone notices, so it is written once.

    The block's `staged.snapshot_id` holds the result on exit.  *on_created*
    receives the volume id as soon as it exists and *on_released* once it is
    gone, on the failure path as much as the success one: that pair is how a
    caller keeps a manifest that outlives a crash, and a manifest that only
    ever gained entries would send the coordinator hunting volumes that no
    longer exist.
    """
    size = _volume_size(data_bytes, entries, buffer=buffer)
    mount = Path(tempfile.mkdtemp(prefix=prefix))
    vol_id, _ = _provision_and_mount(
        api,
        server_id,
        vol_name,
        size,
        mount,
        inodes=_volume_inodes(entries, size),
    )
    if on_created is not None:
        on_created(vol_id)
    staged = _Staged(mount, vol_id)
    try:
        yield staged
        subprocess.run(_sudo(["umount", str(mount)]), check=True)
        staged.snapshot_id = _snapshot_and_detach(
            api, server_id, vol_id, snap_name, tags=tags
        )
    except Exception:
        # Nothing else tracks this volume: it is meant to live only until the
        # snapshot exists, so no cleanup pass would reclaim it.
        _discard_mounted_volume(api, server_id, vol_id, mount, log, "staging")
        if on_released is not None:
            on_released(vol_id)
        raise
    if on_released is not None:
        on_released(vol_id)
    shutil.rmtree(str(mount), ignore_errors=True)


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
    PYPE_OVERLAY_MODE names a cloud backend.  `log` is the ExtLog provider,
    which carries .__path__.  Called in the order prepare_inputs,
    restore_program, prepare_outputs, then harvest and cleanup.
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
        self._vol_ids: list[str] = []  # volumes to delete in cleanup
        # The ones cleanup leaves attached for the lane's next iteration.
        self._kept_vol_ids: set = set()
        self._upper_dir: Optional[str] = None
        self._merged_dir: Optional[Path] = None
        self._work_dir: Optional[str] = None
        # Original paths of snapshotted programs.  The merged-side path is computed
        # in prepare_outputs once we know where the overlayfs is mounted.
        self._bind_paths: list[str] = []
        self._cleaned_up: bool = False
        self._warned_no_manifest: bool = False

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
        # Without a log directory there is nowhere the coordinator can read
        # this, so any volume left attached is reclaimed by nobody.  Said once
        # per backend rather than per volume.
        if not self._warned_no_manifest:
            self._warned_no_manifest = True
            self.log.log.warning(
                "No log directory on this backend, so no volume manifest is "
                "kept: volumes left behind by a crash will not be reclaimed"
            )
        return None

    def _manifest_write(self, mutate: Callable[[dict], None]) -> None:
        path = self._manifest_path()
        if path is None:
            return
        data = self._manifest_read()
        mutate(data)
        try:
            path.write_text(json.dumps(data, indent=2))
        except OSError as e:
            self.log.log.warning(f"Failed to write volume manifest: {e}")

    def _manifest_add(self, vol_id: str, purpose: str) -> None:
        self._manifest_write(
            lambda data: data.__setitem__(
                vol_id, {"purpose": purpose, "ts": time.time()}
            )
        )

    def _manifest_remove(self, vol_id: str) -> None:
        self._manifest_write(lambda data: data.pop(vol_id, None))

    def _manifest_read(self) -> dict:
        path = self._manifest_path()
        if path is None:
            return {}
        # This manifest is how the coordinator finds volumes a worker left
        # attached.  Unreadable means they are never reclaimed, and the only
        # symptom is the bill.
        return read_json(path, self.log, "volume manifest")

    def _staging_volume(
        self,
        vol_name: str,
        snap_name: str,
        data_bytes: int,
        entries: int,
        purpose: str,
    ) -> Any:
        """`staging_volume` wired to this backend's api, instance and manifest."""
        return staging_volume(
            self._storage_api,
            self._server_id,
            vol_name,
            snap_name,
            data_bytes,
            entries,
            log=self.log,
            on_created=lambda vol_id: self._manifest_add(vol_id, purpose),
            on_released=self._manifest_remove,
        )

    def _create_within_quota(
        self, attach: Callable[..., tuple[str, str]]
    ) -> tuple[str, str]:
        """attach() a fresh volume, waiting while the project quota is full.

        The refusal comes before anything is created, so repeating is safe.
        """
        deadline = time.time() + _QUOTA_WAIT_S
        while True:
            try:
                return attach()
            except Exception as e:
                if "quotas_exceeded" not in str(e) or time.time() > deadline:
                    raise
                self.log.log.warning(
                    f"Volume quota full, retrying in {_QUOTA_RETRY_S}s: {e}"
                )
                time.sleep(_QUOTA_RETRY_S)

    def _provision_scratch(self, prefix: str, purpose: str) -> Path:
        """Mount a scratch block volume; cleanup() deletes it. SI units
        (10^9) to match Scaleway's quota accounting."""
        mount = Path(tempfile.mkdtemp(prefix=prefix))
        vol_id, _ = self._create_within_quota(
            lambda: _provision_and_mount(
                self._storage_api,
                self._server_id,
                f"pype-tmp-{purpose}-{_pype_ts()}",
                _scratch_size_gb() * 1_000_000_000,
                mount,
            )
        )
        self._mounts.append(str(mount))
        self._vol_ids.append(vol_id)
        self._manifest_add(vol_id, purpose)
        return mount

    def _mount_overlay(
        self, lowers: list[str], upper: Path, work: Path, target: Path
    ) -> None:
        subprocess.run(
            _sudo(
                [
                    "mount",
                    "-t",
                    "overlay",
                    "overlay",
                    "-o",
                    f"lowerdir={':'.join(lowers)},"
                    f"upperdir={upper},workdir={work}",
                    str(target),
                ]
            ),
            check=True,
        )
        self._mounts.append(str(target))

    def _bind_mount(self, source: Path, target: Path) -> None:
        target.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            _sudo(["mount", "--bind", str(source), str(target)]), check=True
        )
        self._mounts.append(str(target))
        self.log.log.info(f"Bind-mounted {source} → {target}")

    @staticmethod
    def _keeping_inputs() -> bool:
        """Whether this job runs on a batch lane (set by the job script)."""
        return os.environ.get("PYPE_SCW_KEEP_INPUTS") == "1"

    def _is_kept(self, snapshot_id: str) -> bool:
        return self._keeping_inputs() and os.path.ismount(
            os.path.join(_KEPT_ROOT, snapshot_id)
        )

    def _restore_or_reuse(
        self, snapshot_id: str, prefix: str, mountpoint: Path, purpose: str
    ) -> str:
        """Mount snapshot_id read-only at mountpoint. Returns the volume id.

        On a batch lane the restored volume is mounted once under _KEPT_ROOT
        and bound to *mountpoint*, so the next iteration on this instance finds
        it there instead of restoring its own copy. cleanup() unmounts the bind
        and leaves the volume; the coordinator removes it with the lane.
        """
        restore = lambda target: self._create_within_quota(
            lambda: _restore_and_mount(
                self._storage_api,
                self._server_id,
                snapshot_id,
                f"pype-tmp-{purpose}-{_pype_ts()}",
                target,
            )
        )[0]
        if not self._keeping_inputs():
            return restore(mountpoint)
        kept = Path(_KEPT_ROOT) / snapshot_id
        sidecar = Path(_KEPT_ROOT) / f"{snapshot_id}.json"
        if os.path.ismount(kept):
            vol_id = json.loads(sidecar.read_text())["vol_id"]
            self.log.log.info(f"Reusing kept volume {vol_id} ({purpose})")
        else:
            vol_id = restore(kept)
            sidecar.write_text(
                json.dumps({"vol_id": vol_id, "purpose": purpose})
            )
        self._kept_vol_ids.add(vol_id)
        mountpoint.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            _sudo(["mount", "--bind", str(kept), str(mountpoint)]), check=True
        )
        return vol_id

    def _drop_unneeded_kept(self, needed: set) -> None:
        """Release kept input volumes this iteration does not read.

        A batch whose iterations share their inputs keeps everything. One with
        an input of its own per iteration (a sample each) would otherwise pile
        a volume per finished iteration onto the lane, against both the quota
        and the attach ceiling. Programs stay: they are small and shared.
        """
        for sidecar in Path(_KEPT_ROOT).glob("*.json"):
            try:
                meta = json.loads(sidecar.read_text())
            except (OSError, ValueError) as e:
                self.log.log.warning(f"Unreadable kept record {sidecar}: {e}")
                continue
            if meta.get("purpose") != "input" or sidecar.stem in needed:
                continue
            _discard_mounted_volume(
                self._storage_api,
                self._server_id,
                meta["vol_id"],
                Path(_KEPT_ROOT) / sidecar.stem,
                self.log,
                "kept input no longer needed",
            )
            sidecar.unlink(missing_ok=True)

    def prepare_inputs(
        self, inputs: list[str], overlay_volumes: list[OverlayVolume]
    ) -> None:
        """Restore input snapshots as read-only lower dirs; add input OverlayVolumes."""
        snap_to_inputs: dict[str, list[str]] = {}
        for inp in inputs:
            entry = self._registry.get(inp)
            if entry is not None:
                # Companions (`x.fa` -> `x.fa.fai`): inputs are often declared
                # with a trailing wildcard, which cannot see snapshot files.
                snaps = {entry["snapshot_id"]} | {
                    e["snapshot_id"]
                    for key, e in self._registry.data().items()
                    if key.startswith(inp + ".")
                }
            else:
                # The registry keys files, a step may take their directory.
                prefix = inp.rstrip("/") + "/"
                snaps = {
                    e["snapshot_id"]
                    for key, e in self._registry.data().items()
                    if key.startswith(prefix)
                }
            if not snaps:
                self.log.log.warning(
                    f"Input not in registry, using real path: {inp}"
                )
                continue
            for snap_id in sorted(snaps):
                snap_to_inputs.setdefault(snap_id, []).append(inp)

        if self._keeping_inputs():
            self._drop_unneeded_kept(set(snap_to_inputs))
        for snap_id in self._mountable_inputs(snap_to_inputs):
            lower = Path(tempfile.mkdtemp(prefix="cow-lower-"))
            vol_id = self._restore_or_reuse(
                snap_id, "cow-lower-", lower, "input"
            )
            self._vol_ids.append(vol_id)
            self._manifest_add(vol_id, "input")
            self._mounts.append(str(lower))
            self._lower_dirs.append(str(lower))

        for inp in dict.fromkeys(
            i for paths in snap_to_inputs.values() for i in paths
        ):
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

    def _mountable_inputs(self, snap_to_inputs: dict[str, list[str]]) -> list[str]:
        """The input snapshots to restore individually, consolidating any excess.

        One volume per input snapshot is the cheap path and the usual one, but an
        instance takes only `_ATTACH_CEILING` volumes in total, root included,
        and a snippet still needs its program, its scratch and the volume
        `harvest` writes.  A step fanning in from more producers than that fits
        used to reach the API's `volumes.16: extra keys not allowed` from inside
        `prepare_inputs`, with nothing in the message about inputs.  Worse, it is
        deterministic: a resume re-ran the step and failed the same way, so the
        run could not be finished at all.

        The excess is copied into one volume by `_consolidate_inputs` instead.
        The largest snapshots keep their own volume, so what gets copied is the
        cheapest data to copy.
        """
        if not snap_to_inputs:
            return []
        # A snapshot the lane already holds needs no slot of its own.
        kept = [s for s in snap_to_inputs if self._is_kept(s)]
        if kept:
            return kept + self._mountable_inputs(
                {s: v for s, v in snap_to_inputs.items() if s not in kept}
            )
        budget = _attach_budget(
            self._storage_api,
            self._server_id,
            _SNIPPET_RESERVED_SLOTS,
            self.log,
        )
        if len(snap_to_inputs) <= budget:
            return list(snap_to_inputs)
        if budget < 2:
            raise PypeError(
                f"This instance has room for {budget} more attached volume(s) "
                f"of the {_ATTACH_CEILING} it allows, and this step needs at "
                f"least two to read its {len(snap_to_inputs)} input "
                f"snapshot(s). Nothing can be read here; check what else is "
                f"attached to the instance."
            )
        # Two slots go to the consolidation: the volume being written and the
        # one source mounted at a time.
        keep = max(0, budget - 2)
        sizes = self._snapshot_sizes(list(snap_to_inputs))
        ordered = sorted(
            snap_to_inputs, key=lambda s: sizes.get(s, 0), reverse=True
        )
        mounted, overflow = ordered[:keep], ordered[keep:]
        self.log.log.info(
            f"{len(snap_to_inputs)} input snapshots but room for {budget} "
            f"volume(s): mounting {len(mounted)} directly and copying "
            f"{len(overflow)} into one volume"
        )
        self._consolidate_inputs(overflow, sizes)
        return mounted

    def _snapshot_sizes(self, snap_ids: list[str]) -> dict[str, int]:
        """Each snapshot's billed size, which bounds what it can hold.

        Not the registry's `size_bytes`, which covers only the entries this
        run's snippets declared: the copy below takes the whole tree, so the
        volume has to be sized for the whole tree.  An unreadable snapshot is
        not sized rather than sized as zero, and the caller then treats it as
        the largest thing there is, since undersizing the destination is the one
        error that cannot be recovered from.
        """
        sizes: dict[str, int] = {}
        for snap_id in snap_ids:
            try:
                sizes[snap_id] = int(
                    self._storage_api.get_snapshot(snap_id).get("size") or 0
                )
            except Exception as e:
                self.log.log.warning(
                    f"Could not read the size of snapshot {snap_id}: {e}"
                )
        return sizes

    def _consolidate_inputs(
        self, snap_ids: list[str], sizes: dict[str, int]
    ) -> None:
        """Copy several input snapshots into one volume, one source at a time.

        Holds two slots at any moment, whatever the number of snapshots, at the
        cost of copying their contents once.  Whole trees are copied, exactly as
        `merge_snapshots` does, so `in_snapshot_path` stays valid and the
        companion files a snippet reaches through its bound directory (a `.fai`
        beside its `.fa`) come along without anything having to name them.
        """
        # An unsized snapshot is charged the largest size seen, so a failed
        # lookup cannot silently undersize the destination.
        largest = max(sizes.values(), default=_SNAPSHOT_FLOOR_BYTES)
        data = sum(sizes.get(s, largest) for s in snap_ids)
        mount = Path(tempfile.mkdtemp(prefix="cow-input-merged-"))
        vol_id, _ = _provision_and_mount(
            self._storage_api,
            self._server_id,
            f"pype-tmp-inputs-{_pype_ts()}",
            _volume_size(data),
            mount,
        )
        self._vol_ids.append(vol_id)
        self._manifest_add(vol_id, "input-consolidated")
        self._mounts.append(str(mount))
        self._lower_dirs.append(str(mount))

        for snap_id in snap_ids:
            source = Path(tempfile.mkdtemp(prefix="cow-input-src-"))
            src_vol_id, _ = _restore_and_mount(
                self._storage_api,
                self._server_id,
                snap_id,
                f"pype-tmp-input-src-{_pype_ts()}",
                source,
            )
            self._manifest_add(src_vol_id, "input-source")
            try:
                shutil.copytree(
                    str(source),
                    str(mount),
                    symlinks=True,
                    dirs_exist_ok=True,
                    # Root-owned 0700 filesystem bookkeeping that mkfs.ext4
                    # leaves at the root of every volume; reading it as ubuntu
                    # raises.
                    ignore=shutil.ignore_patterns("lost+found"),
                )
            finally:
                # Released before the next source is restored, which is what
                # keeps this within two slots however many there are.
                _discard_mounted_volume(
                    self._storage_api,
                    self._server_id,
                    src_vol_id,
                    source,
                    self.log,
                    "input consolidation",
                )
                self._manifest_remove(src_vol_id)
            self.log.log.info(f"Copied input snapshot {snap_id} into {vol_id}")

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
        purpose = f"prog:{_slug(program_key, 16)}"
        vol_id = self._restore_or_reuse(
            entry["snapshot_id"], "cow-prog-lower-", lower, purpose
        )
        self._vol_ids.append(vol_id)
        self._manifest_add(vol_id, purpose)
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

        if not (self._lower_dirs or dir_to_outputs):
            return

        # Upper, work and merged all live on the scratch volume, so no snippet
        # write ever touches the instance root volume.
        scratch_mount = self._provision_scratch("pype-scratch-", "scratch")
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

        self._mount_overlay(
            self._lower_dirs, upper_dir, work_dir, merged_dir
        )

        # Bind-mount snapshotted programs at their original paths.
        # merged_dir is now known, so we can resolve the source path.
        for bind_path in self._bind_paths:
            merged_path = merged_dir / bind_path.lstrip("/")
            if merged_path.exists():
                self._bind_mount(merged_path, Path(bind_path))
            else:
                # The registry said this program lives here; if it does not,
                # the snippet will fail later looking for a binary that is
                # simply absent, with nothing pointing back to the snapshot.
                self.log.log.warning(
                    f"Program bind path {bind_path} is not in the merged "
                    f"view at {merged_path}; it will not be available"
                )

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

        # The job's tmp holds the big intermediates (an .sra before it is
        # converted); on the instance it is the small root disk.  Redirect it to
        # the scratch volume like an output dir; harvest() skips it.
        tmp = str(Path(os.path.expandvars(PYPE_TMP)))
        if tmp not in dir_to_outputs:
            tmp_scratch = scratch_mount / "tmp"
            tmp_scratch.mkdir(exist_ok=True)
            overlay_volumes.append(
                OverlayVolume(
                    path=tmp,
                    original_dir=tmp,
                    scratch_dir=str(tmp_scratch),
                    bind_file=str(tmp_scratch),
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

        # An output directory that holds (or lies inside) an input must stay on
        # the merged view: its scratch dir is empty and would hide the input.
        # harvest() maps the merged path back to the overlay upper.
        inputs = [ov for ov in overlay_volumes if not ov.harvest]
        for ov in overlay_volumes:
            if not ov.harvest:
                continue
            odir = Path(ov.original_dir)
            merged_odir = merged_dir / ov.original_dir.lstrip("/")
            if merged_odir.is_dir() and any(
                Path(i.path).is_relative_to(odir)
                or odir.is_relative_to(i.original_dir)
                for i in inputs
            ):
                ov.scratch_dir = str(merged_odir)
                # Same directory-output handling as the scratch dirs above.
                out_name = Path(ov.path).name
                if not Path(ov.path).suffix or Path(ov.path).is_dir():
                    (merged_odir / out_name).mkdir(parents=True, exist_ok=True)
                ov.bind_file = str(merged_odir / out_name)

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
            if merged_p.is_dir():
                self._bind_mount(merged_p, Path(odir))

    def harvest(self, upper: Path, original_dir: Path) -> None:
        """Snapshot the overlayfs upper layer; write snapshot_registry.json to log subdir.

        Nothing is copied back to the original paths, on a worker or on the
        coordinator: the snapshot plus its registry entry *is* the record, and
        every consumer reaches it through the backend — `check_outputs` for
        existence, `prepare_inputs` for a bind mount at the original path.  A
        caller that stats the filesystem instead will not find these files.
        """
        if str(original_dir) == str(Path(os.path.expandvars(PYPE_TMP))):
            return  # scratch space, not a result
        # An output directory shared with an input is bound from the merged
        # view (see prepare_outputs); its writes sit in the overlay upper.
        if self._merged_dir and upper.is_relative_to(self._merged_dir):
            upper = Path(self._upper_dir) / upper.relative_to(self._merged_dir)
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

        # Store each file at its full original path within the snapshot volume so that
        # when the snapshot is later restored as a lower dir the merged view exposes
        # the file at merged_dir/home/ubuntu/data/ref/.../filename — exactly where
        # the input bind-mount code looks for it.
        path_map: dict[str, str] = {}  # original_path → in_snap_path
        with self._staging_volume(
            f"pype-tmp-harvest-{ts}",
            f"pype-out-{self._profile_slug}-{self._run_fingerprint}"
            f"-{self._step_label}-{ts}",
            total_bytes,
            entry_count,
            purpose="harvest",
        ) as staged:
            for f in output_files:
                rel = f.relative_to(upper)
                original_path = str(original_dir / rel)
                in_snap = original_path.lstrip("/")
                dest = staged.mount / in_snap
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(f), str(dest))
                # Size recorded here because it is free (the file is in hand)
                # and unobtainable afterwards: once cleanup() tears the overlay
                # down, this path lives only inside the snapshot, and reading
                # it back would mean restoring and attaching a volume.
                path_map[original_path] = (in_snap, f.stat().st_size)
        snap_id = staged.snapshot_id

        entries: dict[str, dict] = {
            original_path: {
                "snapshot_id": snap_id,
                "in_snapshot_path": in_snap,
                "size_bytes": size,
            }
            for original_path, (in_snap, size) in path_map.items()
        }

        # Write directly to the local registry (coordinator and worker both need this).
        for original_path, entry in entries.items():
            self._registry.put(
                original_path,
                entry["snapshot_id"],
                entry["in_snapshot_path"],
                size_bytes=entry["size_bytes"],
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

    def expand_wildcard(self, prefix: str) -> list[str]:
        """Registered paths starting with `prefix`; a `name*` input cannot be
        globbed on the filesystem when its files live in snapshots."""
        return [k for k in self._registry.data() if k.startswith(prefix)]

    def recorded_sizes(self, paths: list[str]) -> dict[str, int]:
        """Sizes from the registry, with no snapshot restored and no I/O.

        A snippet's inputs are measured *after* it has run, because the input
        manifest only exists by then, and by that point cleanup() has torn the
        overlay down and every input is back to living inside a snapshot. A
        plain stat therefore finds nothing and silently contributes zero, which
        is why a whole run's inputs came out as 0 GB while its outputs were
        counted correctly through check_outputs.

        A directory resolves to the sum of the entries beneath it, since the
        registry keys individual files while a snippet may declare a directory.

        Entries written before sizes were recorded simply have none, and are
        absent from the result rather than reported as zero: the caller must be
        able to tell "not known here" from "empty".
        """
        sizes: dict[str, int] = {}
        for path in paths:
            entry = self._registry.get(path)
            if entry is not None:
                if entry.get("size_bytes") is not None:
                    sizes[path] = entry["size_bytes"]
                continue
            prefix = path.rstrip("/") + "/"
            below = [
                e.get("size_bytes")
                for key, e in self._registry.data().items()
                if key.startswith(prefix)
            ]
            if below and all(size is not None for size in below):
                sizes[path] = sum(below)
        return sizes

    def check_outputs(self, paths: list[str]) -> dict[str, Optional[int]]:
        """Return {path: size_in_bytes} for files found in snapshots, {path: None} for missing.

        Groups paths by snapshot_id so each snapshot is mounted at most once.
        """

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
        """Umount all mounts in reverse order; detach and delete every volume.

        A volume never outlives the job that created it: a detached one still
        counts against the project quota, and nothing else would know to
        remove it. Resets per-execution state so the instance can be reused
        across snippets."""
        self._cleaned_up = True
        for mnt in reversed(self._mounts):
            _umount(mnt, self.log, "cleanup")
        for vol_id in self._vol_ids:
            if vol_id not in self._kept_vol_ids:
                _detach_and_delete(
                    self._storage_api, self._server_id, vol_id, self.log,
                    "cleanup",
                )
            self._manifest_remove(vol_id)
        self._kept_vol_ids.clear()
        self._mounts.clear()
        self._vol_ids.clear()
        self._lower_dirs.clear()
        self._bind_paths.clear()
        self._upper_dir = None
        self._work_dir = None

    def prepare_build(
        self, paths: list[str], program_keys: Optional[list[str]] = None
    ) -> None:
        """Provision scratch volume; restore program snapshots as lower dirs.

        Each known program is restored read-only and stacked over its original
        directory, so pull_profile_images sees the artifact already present and
        skips re-pulling it. Everything is tracked and torn down by cleanup().
        """
        if not paths:
            return

        # A mount left by an earlier run (its cleanup found the path busy)
        # would become a lower of the new overlay, and overlay-on-overlay past
        # the kernel's stacking depth fails as a bare "wrong fs type".
        stale = [p for p in paths if os.path.ismount(p)]
        if stale:
            raise PypeError(
                f"{', '.join(stale)} is still mounted, probably left by an "
                f"earlier build whose cleanup found it busy. Stop what holds "
                f"it (`sudo fuser -vm {stale[0]}`; a leftover singularity or "
                f"curl is the usual one) and run `sudo umount -R "
                f"{stale[0]}`, then build again."
            )

        # Restore already-staged program snapshots as read-only lower dirs.
        # These are accumulated locally; they must not mix into self._lower_dirs
        # which is reserved for snippet-execution input lower dirs.
        # Keyed by the build path each snapshot belongs to: with more than one
        # build path (the singularity cache and the conda env dir) a flat list
        # would stack conda envs under /opt/sif and SIFs under the env dir.
        prog_lower_dirs: dict[str, list[str]] = {p: [] for p in paths}
        restored: dict[str, Path] = {}
        for prog_key in program_keys or []:
            entry = self._registry.get(prog_key)
            if entry is None:
                # Not an error: the build is about to create it.  Said out
                # loud because the same silence, once the build has run, means
                # the artifact will be pulled again from scratch.
                self.log.log.info(
                    f"No snapshot registered for {prog_key} yet; it will be "
                    f"built rather than restored"
                )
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
            snap_id = entry["snapshot_id"]
            lower = restored.get(snap_id)
            if lower is None:
                # One volume per snapshot, not per program: compaction packs
                # several programs into one snapshot.
                lower = Path(tempfile.mkdtemp(prefix="cow-prog-build-lower-"))
                purpose = f"prog-build:{_slug(prog_key, 16)}"
                try:
                    vol_id = self._restore_or_reuse(
                        snap_id, "cow-prog-build-lower-", lower, purpose
                    )
                except Exception as e:
                    self.log.log.warning(
                        f"Failed to restore {prog_key} for build: {e}"
                    )
                    shutil.rmtree(lower, ignore_errors=True)
                    continue
                restored[snap_id] = lower
                self._vol_ids.append(vol_id)
                self._manifest_add(vol_id, purpose)
                self._mounts.append(str(lower))
            # The snapshot stores artifacts at their full path relative to root
            # (e.g. opt/sif/docker/.../htslib.sif).  The overlayfs lowerdir for
            # /opt/sif must point to lower/opt/sif so the SIF appears at the right path.
            lower_sub = lower / matched_path.lstrip("/")
            if lower_sub.exists():
                if str(lower_sub) not in prog_lower_dirs[matched_path]:
                    prog_lower_dirs[matched_path].append(str(lower_sub))
                self.log.log.info(f"Restored {prog_key} as build lower dir")
            else:
                self.log.log.warning(
                    f"Expected {lower_sub} missing in snapshot for {prog_key}"
                )

        scratch_mount = self._provision_scratch(
            "pype-profile-scratch-", "profile-scratch"
        )
        for i, path in enumerate(paths):
            path_obj = Path(path)
            path_obj.mkdir(parents=True, exist_ok=True)
            upper = scratch_mount / f"upper_{i}"
            work = scratch_mount / f"work_{i}"
            upper.mkdir()
            work.mkdir()
            # Lower dir stack: this path's program snapshots (highest
            # priority) + the original path.
            self._mount_overlay(
                prog_lower_dirs[path] + [path], upper, work, path_obj
            )

        self.log.log.info(
            f"Overlayfs over {len(paths)} build path(s) with "
            f"{sum(len(v) for v in prog_lower_dirs.values())} "
            f"program lower dir(s)"
        )

    def stage_program(
        self, profile_name: str, program_key: str, artifact_path: Path
    ) -> None:
        """Snapshot a SIF file or conda env prefix; record it in the registry.

        Called from pull_profile_images() after each pull or env create.
        bind_path is the artifact's parent for a file and the directory itself
        for a directory; restore_program later bind-mounts it back to that
        original path, so no substitution is needed.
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
        bind_path = str(
            artifact_path.parent if artifact_path.is_file() else artifact_path
        )
        # Preserve full path relative to root so overlayfs exposes it at the
        # original absolute path through /mnt/merged (e.g. opt/sif/docker/...).
        rel = artifact_path.relative_to("/")
        in_snap_path = str(artifact_path)

        with self._staging_volume(
            f"pype-tmp-stage-{_pype_ts()}",
            f"pype-prof-{self._workflow_slug}-{_slug(profile_name)}"
            f"-{_slug(program_key)}",
            size_bytes,
            entries,
            purpose=f"stage:{_slug(program_key, 16)}",
        ) as staged:
            dest = staged.mount / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if artifact_path.is_file():
                shutil.copy2(str(artifact_path), str(dest))
            else:
                # symlinks=True: a conda env prefix is dense with links
                # (lib/libfoo.so → libfoo.so.1.2).  Dereferencing them copies
                # every target twice over, and the snapshot is bind-mounted
                # back at its original path, so the links resolve as they did
                # in the source tree.
                shutil.copytree(str(artifact_path), str(dest), symlinks=True)

        self._registry.put(
            reg_key, staged.snapshot_id, in_snap_path, bind_path
        )
        self.log.log.info(
            f"Staged {reg_key} → snapshot {staged.snapshot_id} "
            f"(bind: {bind_path})"
        )


# ===========================================================================
# Quota management
# ===========================================================================


class ScalewayQuotaManager(JobCountQuotaManager):
    """Limit concurrent Scaleway instances to PYPE_MAX_JOBS_IN_QUEUE.

    Counted in process, unlike the scheduler-backed queues: there is no
    Scaleway-side notion of a queue to ask, and the instances this run owns
    are exactly the ones it launched.
    """

    counted_locally = True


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
        # Retried: this answers a person waiting in the web app, and a reset
        # connection would otherwise show them an empty log for a job that is
        # writing one.  Runs on the command thread, so the wait costs the main
        # loop nothing.
        result = _ssh_retrying(
            info["ip"],
            f"{tail} {shlex.quote(log_path)} 2>/dev/null",
            key_path,
            f"Fetch {log_path}",
            self.log,
        )
        if result is None:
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

        A hostname does not locate an instance in the console, and there is no
        scheduler job id here. Raises when the metadata endpoint is
        unreachable; the caller treats that as "no cloud identity" and keeps
        its hostname and pid defaults, since a coordinator need not be a
        Scaleway instance at all.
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
            self._terminate_and_delete_volumes(queue_id)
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
        # Finished workers kept for the next job while their paid hour lasts,
        # server_id -> info.  Still counted by the quota manager: they are real
        # provider instances.  Touched only from the loop thread.
        self._idle_instances: dict[str, dict] = {}
        # Storage ledger: (fetched_at, live GB, GB per server id), a snapshot's
        # restored size (it never changes), and the jobs already reported as
        # waiting for storage so the log says it once.
        self._volumes_seen: tuple[float, float, dict] = (0.0, 0.0, {})
        self._snapshot_gb_cache: dict[str, float] = {}
        self._storage_deferred: set = set()
        # Batches, by batch_id: wall time of each finished iteration (what the
        # lane rule estimates from) and the registry keys its iterations
        # harvested (what is merged into one snapshot when it finishes).
        # In memory only: a resumed run ramps up and merges nothing it did not
        # see finish.
        self._batch_durations: dict[str, list[float]] = {}
        self._batch_outputs: dict[str, set] = {}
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
        # The DAG drains often, so the compaction's "no recorded sizes"
        # complaint is said once rather than every cycle.
        self._warned_unsized: bool = False
        self._ssh_key_path: Optional[str] = None
        self._ssh_pub_key: Optional[str] = None
        self._image_id: Optional[str] = None
        self._using_prebuilt_image: bool = False
        # Fetched at _initialize_queue time.
        self._server_types: dict[str, dict] = {}
        # Computed at _initialize_queue time.
        self._workflow_slug: str = "default"
        self._run_fingerprint: str = "000000"

    def _load_working_registry(self) -> dict:
        """Seed from the profile build's registry, then this run's harvests.

        PYPE_SNAPSHOT_REGISTRY is machine level and durable (what `pype
        profiles build` produced); the run-local file accumulates this run's
        outputs and is per run so concurrent pipelines cannot collide.  Only
        this merged view is seeded into workers.  Run-local wins, being newer.

        Records which snapshots came from the build, because once merged the
        two are indistinguishable by key: a program is `<profile>/programs/x`,
        but reference data is keyed by its path exactly like a run's output.
        `_build_snapshot_ids` is what keeps a run's compaction off them.
        """
        build_registry = PYPE_SNAPSHOT_REGISTRY or _DEFAULT_SNAPSHOT_REGISTRY
        merged = read_json(
            build_registry, self.log, "profile build registry"
        )
        if merged:
            self.log.log.info(
                f"Seeded {len(merged)} registry entr(y/ies) from "
                f"{build_registry}"
            )
        # Read from the same file, through the helper `harvest-results --purge`
        # also uses, so the boundary is defined in one place.
        self._build_snapshot_ids: set = _build_registry_snapshots(self.log)
        merged.update(
            read_json(
                self._working_registry_path, self.log, "working registry"
            )
        )
        return merged

    def _save_working_registry(self) -> None:
        """Rewrite the working registry, atomically.

        This file is the only map from a result path to the snapshot holding
        it, and it is rewritten after every completed step, so a crash partway
        through a plain write would leave a truncated file and no way left to
        name a finished step's outputs.  Same temp-then-os.replace as
        Runtime.flush.
        """
        path = Path(self._working_registry_path)
        tmp = path.with_suffix(f".tmp.{os.getpid()}")
        try:
            tmp.write_text(json.dumps(self._working_registry, indent=2))
            os.replace(tmp, path)
        except OSError as e:
            self.log.log.warning(f"Failed to save working registry: {e}")
            tmp.unlink(missing_ok=True)

    def _clean_outputs(self, paths: list[str]) -> None:
        """Forget finished intermediates and free the snapshots left empty.

        Files inside a snapshot are never edited in place: the registry
        entries are dropped, which is what makes them unreachable, and a
        snapshot is deleted only once nothing in the registry names it.  One
        still holding other outputs (after compaction) is left for a later
        compaction or purge.  Acts on the queue's own registry, not through
        StorageBackend, so there is a single writer.
        """
        doomed = {
            key
            for key in self._working_registry
            for path in paths
            if key == path or key.startswith(path.rstrip("/") + "/")
        }
        if not doomed:
            return
        freed = {
            self._working_registry.pop(key).get("snapshot_id")
            for key in doomed
        } - {None}
        self._save_working_registry()
        still_named = {
            entry.get("snapshot_id")
            for entry in self._working_registry.values()
        }
        for snapshot_id in sorted(
            freed - still_named - self._build_snapshot_ids
        ):
            try:
                if self._storage_api.get_snapshot(snapshot_id).get(
                    "references"
                ):
                    self.log.log.warning(
                        "clean_after: snapshot %s is still referenced, "
                        "kept" % snapshot_id
                    )
                    continue
                self._storage_api.delete_snapshot(snapshot_id)
                self.log.log.info(
                    "clean_after: deleted snapshot %s" % snapshot_id
                )
            except Exception as e:
                self.log.log.warning(
                    "clean_after: could not delete snapshot %s: %s"
                    % (snapshot_id, e)
                )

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
            self._image_id = self._image_label  # label => sbs root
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
            self._terminate_server(server_id, reason)
        for server_id in list(self._idle_instances):
            self._idle_instances.pop(server_id)
            self._terminate_server(server_id, reason)

    def _terminate_and_delete_volumes(self, server_id: str) -> None:
        """Terminate, then delete the volumes it had attached.

        `terminate` removes only local volumes: an SBS root (and anything else
        block) is detached and left behind, billing and counting against the
        quota. Raises if the terminate itself fails.
        """
        api = self._compute_api
        try:
            vols = [
                v["id"]
                for v in api.get_server(server_id).get("volumes", {}).values()
                if v.get("id")
            ]
        except Exception as e:
            vols = []
            self.log.log.warning(
                f"Could not list the volumes of {server_id}, so they will "
                f"not be deleted with it: {e}"
            )
        api.server_action(server_id, "terminate")
        if not vols:
            return

        def gone() -> bool:
            try:
                api.get_server(server_id)
            except Exception as e:
                return "404" in str(e)
            return False

        _poll_until(gone, 120, 3)
        for vol_id in vols:
            _detach_and_delete(
                self._storage_api, server_id, vol_id, self.log,
                "terminate", detach=False,
            )

    def _terminate_server(self, server_id: str, reason: str) -> None:
        try:
            self._terminate_and_delete_volumes(server_id)
            self.log.log.info(f"Terminated {server_id} ({reason})")
        except Exception as e:
            self.log.log.warning(
                f"Failed to terminate {server_id} during {reason}: {e}. "
                f"Run 'pype queues scaleway terminate <id>' to reclaim it."
            )

    def _terminate_instances_atexit(self) -> None:
        """Last resort for a path that never reaches execute()'s finally.

        An interpreter torn down by an unhandled exception, or a shutdown whose
        cleanup itself was interrupted, would otherwise leave instances running
        and billing with nothing left that knows their ids.
        """
        if self._instance_info or self._idle_instances:
            self._terminate_tracked_instances("interpreter exit")

    def _on_queue_drained(self) -> None:
        """Merge wasteful harvest snapshots.

        Safe here and nowhere else: no job of this run is executing, and none
        can start while this runs, because the loop calls it on its own thread
        before submitting. That removes the whole problem the profile-build
        compaction has to reason about, which is a snapshot being read while it
        is replaced. It costs wall time and nothing else, since a drained queue
        has no instances billing.

        The DAG drains often, so this is called often and returns immediately
        unless there is real waste to recover.

        Several passes, because one is bounded by what this instance can attach
        at once: a backlog larger than that used to wait for the next drain
        point, which for the run that prompted this meant three bins where one
        would have done. Each pass reselects from the registry the previous one
        rewrote, so a fresh bin with room left is picked up as a target rather
        than sitting beside new small snapshots that never join it.
        """
        if not _RUNTIME_COMPACT:
            return
        for _pass in range(_MAX_COMPACT_PASSES):
            if not self._compaction_pass():
                return

    def _compaction_pass(self) -> bool:
        """One merge. True if it merged something, so another pass is worth it."""
        by_snapshot, candidates, data = self._compaction_candidates()
        if not candidates:
            return False

        held = sum(data[s] for s in candidates)
        billed = {s: max(data[s], _SNAPSHOT_FLOOR_BYTES) for s in candidates}
        self.log.log.info(
            f"Compacting {len(candidates)} snapshot(s) holding "
            f"{held / 1_000_000_000:.2f} GB but billed "
            f"{sum(billed.values()) / 1_000_000_000:.2f} GB"
        )
        try:
            merged = merge_snapshots(
                self._storage_api,
                _get_instance_id(),
                _DictRegistry(self._working_registry),
                by_snapshot,
                candidates,
                self.log,
                cap_bytes=int(_RUNTIME_COMPACT_BIN_GB * 1_000_000_000),
                name_prefix=f"pype-cmp-{self._run_fingerprint}",
                # Not the floor for every candidate: an absorber is billed for
                # what it holds, and claiming otherwise would let the merge's
                # own "saved <= 0" guard believe in a saving that is not there.
                billed_per_snapshot=billed,
                # Selection already excludes these; passing them again makes
                # the merge itself refuse, so a future change to selection
                # cannot quietly delete a profile's snapshots.
                protected=self._build_snapshot_ids,
            )
        except Exception as e:
            # Never fail a run to save storage.  The merge rewrites the
            # registry before deleting anything, so a failure leaves the
            # originals registered and readable.
            self.log.log.warning(
                f"Compaction failed, leaving the snapshots as they are: {e}"
            )
            return False
        if not merged:
            return False
        # Before the next pass reselects: the registry in memory is what a
        # crash would lose, and it is the only map from a result to its
        # snapshot.
        self._save_working_registry()
        self.log.log.info(f"Compaction merged {merged} snapshot(s)")
        return True

    def _compaction_candidates(self) -> tuple[dict, list, dict]:
        """Which of this run's snapshots waste enough to be worth merging.

        Sizes come from the registry, recorded by `harvest` when the files were
        in hand, so selecting costs no API calls at all. They cannot come from
        `get_snapshot`: `_volume_size` floors every volume at 1 GB, so a
        harvest snapshot reports exactly the floor whether it holds 4 KB or
        900 MB, and the waste would always compute as zero.

        Excluded, each for its own reason:

        - anything the profile build registry names. A merge deletes the
          original, and only the *run's* registry is rewritten, so compacting
          one would leave `/var/lib/pype/snapshot_registry.json` pointing at a
          deleted snapshot and break every future run on this coordinator.
          Filtering on `/programs/` is not enough: reference data is keyed by
          its path, exactly like a run's output, so a model file was selected
          for merging on the first real pass.
        - snapshots holding more than one bin's worth, which cannot be merged
          with anything.
        - any snapshot with an entry whose size was never recorded, since an
          underestimate here overfills the volume being written.

        Two kinds of candidate come back, in that order, so that a pass bounded
        by the attach budget drops absorbers first:

        - *wasteful*: below the billed floor, so merging recovers real bytes.
          These are what the trigger is measured on, and without one there is
          nothing to gain from the other kind.
        - *absorbers*: a snapshot already above the floor with room under the
          cap for the smallest wasteful one, which in practice is a bin an
          earlier pass wrote. Including it is what stops a run accumulating bins
          side by side, each with space the next never uses. One per pass, since
          absorbing means copying the absorber's own contents again for no
          direct recovery.
        """
        cap = int(_RUNTIME_COMPACT_BIN_GB * 1_000_000_000)
        by_snapshot: dict[str, list[str]] = {}
        data: dict[str, int] = {}
        unsized: set = set()
        for key, entry in self._working_registry.items():
            if "/programs/" in key:
                continue
            snap_id = entry.get("snapshot_id")
            if not snap_id or snap_id in self._build_snapshot_ids:
                continue
            by_snapshot.setdefault(snap_id, []).append(key)
            size = entry.get("size_bytes")
            if size is None:
                unsized.add(snap_id)
            else:
                data[snap_id] = data.get(snap_id, 0) + size

        if unsized and not self._warned_unsized:
            # Otherwise "no recorded sizes" and "nothing worth merging" look
            # identical forever.  The usual cause is workers booting a
            # pre-built image whose pype predates size recording.
            self._warned_unsized = True
            self.log.log.warning(
                f"{len(unsized)} snapshot(s) cannot be considered for "
                f"compaction: their registry entries carry no recorded size. "
                f"Workers older than the coordinator do not record one; "
                f"rebuild the worker image to enable compaction."
            )

        sized = {
            snap_id: total
            for snap_id, total in data.items()
            if snap_id not in unsized and total <= cap
        }
        wasteful = [s for s, t in sized.items() if t < _SNAPSHOT_FLOOR_BYTES]
        if not wasteful:
            return {}, [], {}

        recoverable = sum(_SNAPSHOT_FLOOR_BYTES - sized[s] for s in wasteful)
        if recoverable < _RUNTIME_COMPACT_MIN_WASTE_GB * 1_000_000_000:
            return {}, [], {}

        # Largest first among the wasteful, so a pass truncated by the attach
        # budget merges the ones that fill a bin soonest.
        wasteful.sort(key=lambda s: sized[s], reverse=True)
        smallest = min(sized[s] for s in wasteful)
        absorbers = sorted(
            (
                s
                for s, t in sized.items()
                if t >= _SNAPSHOT_FLOOR_BYTES
                and _volume_size(t + smallest, buffer=_COMPACT_BUFFER) <= cap
            ),
            key=lambda s: sized[s],
        )
        candidates = wasteful + absorbers[:1]
        # One snapshot alone is already as small as it can be billed, and the
        # merge would copy its data into a new snapshot of the same size.
        if len(candidates) < 2:
            return {}, [], {}
        return by_snapshot, candidates, sized

    def _cleanup_queue(self) -> None:
        self._terminate_tracked_instances("queue cleanup")
        if self._ssh_key_path:
            shutil.rmtree(
                os.path.dirname(self._ssh_key_path), ignore_errors=True
            )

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

        # Select the cheapest instance type that satisfies this snippet's
        # requirements and is in stock; a type in shortage would only bounce
        # the job every poll cycle while a dearer one is free.
        requirements = job_data.get("requirements", {})
        # Lanes are instance reuse with affinity, so off when reuse is off.
        batch_id = (
            job_data.get("batch_id") if _INSTANCE_REUSE_TTL_S > 0 else None
        )
        storage_gb = self._job_storage_gb(job_data)
        if not self._storage_admits(run_id, storage_gb):
            return None
        try:
            availability = self._compute_api.get_server_availability()
        except Exception as e:
            # Non-fatal: submission goes ahead and the create call reports a
            # shortage itself.  Still a warning, because it means every job
            # this cycle is being placed blind.
            availability = {}
            self.log.log.warning(
                f"Availability check failed, submitting anyway: {e}"
            )
        in_stock = {
            name: specs
            for name, specs in self._server_types.items()
            if availability.get(name, "available") not in ("shortage", "unavailable")
        }
        server_type = _select_instance_type(in_stock, requirements)
        if server_type is None:
            if any(
                _type_fits(sp, requirements)
                for sp in self._server_types.values()
            ):
                self.log.log.warning(
                    f"No in-stock instance type fits {run_id}, "
                    f"will retry next poll cycle"
                )
                return None
            if int(requirements.get("gpu", 0)) > 0:
                # Never a CPU node for a GPU job.
                self.log.log.error(
                    f"No instance type has {requirements}; {run_id} "
                    f"is not submitted"
                )
                return None
            server_type = _largest_cpu_type(in_stock)
            if server_type is None:
                self.log.log.warning(
                    f"No in-stock instance type for {run_id}, "
                    f"will retry next poll cycle"
                )
                return None
            self.log.log.warning(
                f"No instance type has {requirements} for {run_id}; "
                f"using the largest, {server_type}"
            )

        reused = self._claim_idle(requirements, batch_id)
        if reused is not None:
            server_id = self._start_reused(
                run_id, reused, command, requirements,
                local_log_dir, step_label, profile_slug,
                keep_inputs=bool(batch_id),
            )
            self._instance_info[run_id].update(
                storage_gb=storage_gb, batch_id=batch_id
            )
            return server_id

        # It waits for one of its batch's lanes unless another is worth a new
        # instance.
        if batch_id and not self._lane_worth_opening(batch_id):
            return None

        # Room for it only by giving up a worker that is idle anyway.
        if not self.handler.quota_mgr.can_allocate(1):
            if not self._evict_idle():
                return None

        command = self._scale_command(command, requirements, server_type)
        user_data = self._build_cloud_init(
            command, local_log_dir, step_label, profile_slug,
            keep_inputs=bool(batch_id),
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

        # Everything past poweron is waiting: boot, SSH, two rsyncs. Doing it
        # here blocked the loop's submission pass for minutes per job, so a
        # thread does the waiting instead.
        info = {
            "server_id": server_id,
            "server_type": server_type,
            "ip": None,
            "log_path": local_log_dir,
            "local_log_dir": local_log_dir,
            "submitted_at": time.time(),
            "created_at": time.time(),
            "storage_gb": storage_gb,
            "batch_id": batch_id,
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

    # --- Batch lanes --------------------------------------------------------
    # A batch's iterations read the same inputs, and every instance that runs
    # one needs its own restored copy. So the batch runs on a few instances
    # ("lanes") that each keep their copy between iterations, instead of one
    # instance and one copy per iteration. How many is not a setting: a lane is
    # opened when the work left would fill its paid hour.

    def _batch_pending(self, batch_id: str) -> int:
        """Iterations of a batch not handed to an instance yet."""
        snap = self.scheduler.snap if self.scheduler else {}
        return sum(
            1
            for run_id, job in snap.items()
            if job.get("batch_id") == batch_id
            and job.get("status") == JobStatus.PENDING.value
            # Submitted earlier in this same cycle; the snapshot is older.
            and run_id not in self._instance_info
        )

    def _lane_worth_opening(self, batch_id: str) -> bool:
        """Whether a batch should get one more instance.

        The first lane always. After that, only if the new lane would fill the
        hour it is billed for anyway: with the pending iterations shared
        evenly, or with a single iteration that long by itself. The duration is
        what this run has observed, the mean of the finished iterations or else
        how long the first has been going, never the requested walltime, which
        is a ceiling set to avoid a scheduler's kill and says nothing.
        """
        running = [
            i for i in self._instance_info.values()
            if i.get("batch_id") == batch_id
        ]
        lanes = len(running) + sum(
            1 for i in self._idle_instances.values()
            if i.get("lane") == batch_id
        )
        if not lanes:
            return True
        done = self._batch_durations.get(batch_id)
        if done:
            duration = sum(done) / len(done)
        else:
            duration = max(
                (time.time() - i["submitted_at"] for i in running), default=0.0
            )
        share = self._batch_pending(batch_id) * duration / (lanes + 1)
        return max(duration, share) >= _INSTANCE_REUSE_TTL_S

    def _release_lane(self, info: dict) -> bool:
        """Remove the volumes a lane kept, leaving a plain idle instance.

        Unmounted on the worker first: detaching under a live mount leaves a
        dead one the next job would trust. False means the instance is not
        clean and should be terminated, which removes its volumes anyway.
        """
        result = _ssh_retrying(
            info["ip"],
            f"sudo umount {_KEPT_ROOT}/*/ 2>/dev/null; rm -rf {_KEPT_ROOT}",
            self._ssh_key_path,
            "releasing lane volumes",
            self.log,
        )
        if result is None or result.returncode != 0:
            return False
        server_id = info["server_id"]
        try:
            volumes = self._compute_api.get_server(server_id).get("volumes", {})
        except Exception as e:
            self.log.log.warning(
                f"Could not list the volumes of lane {server_id}: {e}"
            )
            return False
        for slot, vol in volumes.items():
            if str(slot) != "0" and vol.get("id"):
                _detach_and_delete(
                    self._storage_api, server_id, vol["id"], self.log,
                    "lane release",
                )
        return True

    def _batch_settled(self, batch_id: str, jobs: dict) -> Optional[bool]:
        """True when every iteration completed, False when the batch ended
        otherwise, None while it is still going or still being read."""
        ids = {r for r, j in jobs.items() if j.get("batch_id") == batch_id}
        statuses = {jobs[r].get("status") for r in ids}
        if statuses - {
            JobStatus.COMPLETED.value,
            JobStatus.FAILED.value,
            JobStatus.CANCELLED.value,
        }:
            return None
        # A running job that depends on the batch may have its snapshots
        # restored, or be about to: they cannot be replaced under it.
        for run_id in self._instance_info:
            if ids & set(jobs.get(run_id, {}).get("dependencies") or []):
                return None
        return statuses == {JobStatus.COMPLETED.value}

    def _merge_finished_batches(self) -> None:
        """One snapshot for each batch whose last iteration has completed.

        Called from the monitor, so after this cycle's completions are
        recorded and before the next cycle submits what was waiting on them:
        the step that gathers a batch then mounts one volume, not one per
        iteration, whatever the width of the scatter.
        """
        if not self._batch_outputs:
            return
        jobs = self.runtime.job_entries()
        for batch_id in list(self._batch_outputs):
            settled = self._batch_settled(batch_id, jobs)
            if settled is None:
                continue
            keys = self._batch_outputs.pop(batch_id)
            if settled:
                self._merge_batch(batch_id, keys)

    def _merge_batch(self, batch_id: str, keys: set) -> None:
        # ponytail: copies the batch's whole output on the coordinator and
        # blocks the loop meanwhile. If that hurts, give each lane one output
        # volume that accumulates its iterations and attach those directly.
        registry = self._working_registry
        budget = _VOLUME_QUOTA_GB - _VOLUME_QUOTA_RESERVE_GB
        for _pass in range(_MAX_COMPACT_PASSES):
            sources = sorted(
                {registry[k]["snapshot_id"] for k in keys if k in registry}
                - self._build_snapshot_ids
            )
            if len(sources) < 2:
                return
            sizes = {s: self._snapshot_gb(s) for s in sources}
            # Every source restored, plus the volume they are copied into.
            need = 2 * sum(sizes.values())
            committed = self._storage_committed_gb()
            if committed is not None and committed + need > budget:
                self.log.log.warning(
                    f"Not merging batch {batch_id}: it needs about "
                    f"{need:.0f} GB of volumes and {committed:.0f} of "
                    f"{budget:.0f} GB are committed. Its {len(sources)} "
                    f"snapshots stay as they are."
                )
                return
            by_snapshot: dict[str, list[str]] = {}
            for key, entry in registry.items():
                if entry.get("snapshot_id") in sizes:
                    by_snapshot.setdefault(entry["snapshot_id"], []).append(key)
            self.log.log.info(
                f"Batch {batch_id} finished: merging its {len(sources)} "
                f"snapshots ({sum(sizes.values()):.0f} GB) into one"
            )
            try:
                merged = merge_snapshots(
                    self._storage_api,
                    _get_instance_id(),
                    _DictRegistry(registry),
                    by_snapshot,
                    sources,
                    self.log,
                    cap_bytes=_MAX_VOLUME_BYTES,
                    name_prefix=f"pype-batch-{self._run_fingerprint}",
                    billed_per_snapshot={
                        s: int(gb * 1e9) for s, gb in sizes.items()
                    },
                    protected=self._build_snapshot_ids,
                )
            except Exception as e:
                # The registry is rewritten only after every source is in
                # hand, so the originals are still what it names.
                self.log.log.warning(
                    f"Merging batch {batch_id} failed, leaving its snapshots "
                    f"as they are: {e}"
                )
                return
            if not merged:
                return
            self._save_working_registry()

    def _get_ready_jobs_queue_specific(self) -> list[tuple[str, dict[str, Any]]]:
        """Single jobs before batch iterations.

        A batch always has its lanes to make progress on, while a single job is
        usually what the rest of the DAG is waiting for.
        """
        return sorted(
            super()._get_ready_jobs_queue_specific(),
            key=lambda item: bool(item[1].get("batch_id")),
        )

    # --- Storage ledger -----------------------------------------------------
    # The project quota is on provisioned volume GB, and a worker that finds it
    # full has already booted and is billing.  So the coordinator decides: a job
    # is admitted only if the volumes it will create fit beside every live
    # volume and beside what already-admitted jobs have yet to create.

    def _snapshot_gb(self, snap_id: str) -> float:
        """Size of the volume restoring this snapshot creates."""
        if snap_id not in self._snapshot_gb_cache:
            try:
                size = int(
                    self._storage_api.get_snapshot(snap_id).get("size") or 0
                )
            except Exception as e:
                # Not cached, so the next cycle asks again.
                self.log.log.warning(
                    f"Could not size snapshot {snap_id} for the storage "
                    f"ledger, counting it as empty: {e}"
                )
                return 0.0
            self._snapshot_gb_cache[snap_id] = size / 1e9
        return self._snapshot_gb_cache[snap_id]

    def _job_storage_gb(self, job_data: dict[str, Any]) -> float:
        """Upper estimate of the volume GB one job holds at its peak.

        Inputs are resolved the way the worker's `prepare_inputs` resolves
        them, against every path on the command line, since the coordinator
        cannot tell an input from an output. The whole profile is counted
        because which reference files a snippet reads is known only to the
        snippet. Scratch counts twice: `harvest` copies the outputs to a
        staging volume while the scratch volume still holds them.
        """
        command = job_data.get("command", "")
        try:
            tokens = shlex.split(command)
        except ValueError:
            tokens = command.split()
        paths = [t.rstrip("/") for t in tokens if t.startswith("/") and len(t) > 1]
        snaps = set(self._build_snapshot_ids)
        for key, entry in self._working_registry.items():
            snap_id = entry.get("snapshot_id") if isinstance(entry, dict) else None
            if snap_id and any(
                key == p or key.startswith(p + ".") or key.startswith(p + "/")
                for p in paths
            ):
                snaps.add(snap_id)
        requirements = job_data.get("requirements") or {}
        scratch = float(requirements.get("scratch_gb") or _DEFAULT_SCRATCH_SIZE_GB)
        return (
            _WORKER_ROOT_GB
            + sum(self._snapshot_gb(s) for s in snaps)
            + 2 * scratch
        )

    def _storage_committed_gb(self) -> Optional[float]:
        """Quota GB spoken for, or None when the project cannot be listed.

        Every live volume in the zone, whoever made it, plus the part of each
        admitted job's estimate its instance has not provisioned yet. One
        listing per poll cycle serves every job considered in it.
        """
        fetched_at, live, per_server = self._volumes_seen
        if time.time() - fetched_at > POLL_INTERVAL:
            try:
                volumes = self._storage_api.list_volumes()
            except Exception as e:
                self.log.log.warning(
                    f"Could not list volumes for the storage ledger: {e}"
                )
                return None
            live, per_server = 0.0, defaultdict(float)
            for vol in volumes:
                gb = int(vol.get("size") or 0) / 1e9
                live += gb
                for ref in vol.get("references") or []:
                    per_server[ref.get("product_resource_id")] += gb
            self._volumes_seen = (time.time(), live, per_server)
        pending = sum(
            max(0.0, info.get("storage_gb", 0.0) - per_server.get(info["server_id"], 0.0))
            for info in self._instance_info.values()
        )
        return live + pending

    def _storage_admits(self, run_id: str, need_gb: float) -> bool:
        """Whether a job's volumes fit under the project quota right now."""
        committed = self._storage_committed_gb()
        if committed is None:
            return True  # blind: the worker's own quota wait is the backstop
        budget = _VOLUME_QUOTA_GB - _VOLUME_QUOTA_RESERVE_GB
        if committed + need_gb <= budget:
            self._storage_deferred.discard(run_id)
            return True
        if not self._instance_info:
            # Nothing of this run will ever free storage, so waiting is a
            # deadlock. Said every cycle it happens: it means the estimate, the
            # quota setting or someone else's volumes need looking at.
            self.log.log.warning(
                f"{run_id} needs about {need_gb:.0f} GB of volumes with "
                f"{committed:.0f} of {budget:.0f} GB committed and no job of "
                f"this run running to release any; submitting anyway"
            )
            return True
        if run_id not in self._storage_deferred:
            self._storage_deferred.add(run_id)
            self.log.log.info(
                f"Holding {run_id}: it needs about {need_gb:.0f} GB of volumes "
                f"and {committed:.0f} of {budget:.0f} GB are committed; it "
                f"starts when running jobs release storage"
            )
        return False

    def _scale_command(
        self, command: str, requirements: dict, server_type: str
    ) -> str:
        """Give the job the instance's cores and RAM, not just what it asked.

        Only the command handed to the worker changes: the runtime keeps the
        registered requirements, so resubmitting or editing resources behaves
        as before.
        """
        specs = self._server_types.get(server_type)
        if not specs:
            return command
        scaled = _scaled_requirements(requirements, specs)
        self.log.log.info(
            f"Running on {server_type} with ncpu={scaled['ncpu']} "
            f"mem={scaled['mem']}"
        )
        return _update_command_requirements(command, scaled)

    @staticmethod
    def _paid_left(info: dict) -> float:
        """Seconds of the first, always-billed hour an instance has left.

        Past it Scaleway bills per minute, so nothing is gained by holding on.
        """
        return info["created_at"] + _INSTANCE_REUSE_TTL_S - time.time()

    def _claim_idle(
        self, requirements: dict, batch_id: Optional[str] = None
    ) -> Optional[dict]:
        """Take the smallest idle instance that can run the job, or None.

        A GPU job only goes to a GPU instance and a CPU job never takes one, so
        an expensive tier is not treated as a universal spare.

        A lane serves only its own batch, which takes it before anything else
        and whatever is left of its paid hour: it already holds the inputs.
        """
        wants_gpu = int(requirements.get("gpu", 0)) > 0
        best = None
        for info in self._idle_instances.values():
            specs = self._server_types.get(info["server_type"])
            left = self._paid_left(info)
            lane = info.get("lane")
            if lane and lane != batch_id:
                continue
            if (
                not specs
                or (left < _REUSE_MIN_REMAINING_S and not lane)
                or not _type_fits(specs, requirements)
                or (int(specs.get("gpu", 0)) > 0) != wants_gpu
            ):
                continue
            key = (not lane, float(specs.get("hourly_price", 0) or 0), left)
            if best is None or key < best[0]:
                best = (key, info)
        if best is None:
            return None
        return self._idle_instances.pop(best[1]["server_id"])

    def _evict_idle(self) -> bool:
        """Terminate the idle instance closest to expiry to free a quota slot."""
        if not self._idle_instances:
            return False
        # A lane last: it holds restored inputs its batch would pay for again.
        info = min(
            self._idle_instances.values(),
            key=lambda i: (bool(i.get("lane")), self._paid_left(i)),
        )
        self._idle_instances.pop(info["server_id"])
        self._terminate_server(info["server_id"], "making room")
        self.handler.quota_mgr.release()
        return True

    def _start_reused(
        self,
        run_id: str,
        idle: dict,
        command: str,
        requirements: dict,
        local_log_dir: Optional[str],
        step_label: str,
        profile_slug: str,
        keep_inputs: bool = False,
    ) -> str:
        command = self._scale_command(
            command, requirements, idle["server_type"]
        )
        info = {
            "server_id": idle["server_id"],
            "server_type": idle["server_type"],
            "ip": idle["ip"],
            "created_at": idle["created_at"],
            "carbon_pushed_at": idle.get("carbon_pushed_at", 0.0),
            "log_path": local_log_dir,
            "local_log_dir": local_log_dir,
            "submitted_at": time.time(),
            "seeded": False,
            "seeded_at": None,
            "provision_error": None,
            "abandoned": False,
        }
        self._instance_info[run_id] = info
        script = self._job_script(
            command, local_log_dir, step_label, profile_slug, keep_inputs
        )
        threading.Thread(
            target=self._reuse_instance,
            args=(run_id, info, script),
            daemon=True,
            name=f"scw-reuse-{run_id}",
        ).start()
        self.log.log.info(
            f"Reusing instance {info['server_id']} for {run_id} "
            f"({self._paid_left(info) / 60:.0f} min of its paid hour left)"
        )
        return info["server_id"]

    def _reuse_instance(self, run_id: str, info: dict, script: str) -> None:
        """Hand a new job to an instance that is already up.

        Same contract as `_provision_instance`: mutates only *info*, and a
        failure becomes `provision_error`, which the loop turns into a failed
        job.  The previous job's markers go first, or the poll would read its
        exit code as this job's result.  The script gets a new name, because
        bash reads a script as it runs and overwriting a live one corrupts it.
        """
        ip = info["ip"]
        name = f"{_WORKER_STATE_DIR}/run_job_{int(time.time())}.sh"
        steps = (
            # `[r]un_job` so the pattern does not match this very command line.
            (
                f"pkill -f '[r]un_job'; rm -f {_MARKER_EXIT_CODE} "
                f"{_MARKER_JOB_STARTED}; cat > {shlex.quote(self._registry_path())}",
                json.dumps(self._working_registry, indent=2),
            ),
            (
                f"cat > {name} && chmod +x {name} && "
                f"(setsid nohup {name} >{_WORKER_STATE_DIR}/job.log 2>&1 "
                f"</dev/null &)",
                script,
            ),
        )
        try:
            for remote, payload in steps:
                result = _ssh_run(
                    ip, remote, self._ssh_key_path, input=payload, timeout=30
                )
                if _ssh_transport_failed(result) or result.returncode != 0:
                    raise PypeError(
                        result.stderr.strip() or f"exit {result.returncode}"
                    )
        except Exception as e:
            info["provision_error"] = (
                f"Reusing {info['server_id']} failed: {e}"
            )
            self.log.log.warning(info["provision_error"])
            return
        info["seeded_at"] = time.time()
        info["last_ssh_ok_at"] = info["seeded_at"]
        info["seeded"] = True

    def _get_allocation_unit(self, run_id: str) -> Optional[str]:
        return self._instance_info.get(run_id, {}).get("server_type")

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
            # Answering ssh once is not the same as being ready: cloud-init
            # restarts sshd later in its run, and a seed landing in that
            # restart is reset mid-handshake. Waiting here removes the race
            # rather than retrying through it. On a base OS image this also
            # covers the init script, since it runs from runcmd.
            if not self._wait_cloud_init(ip):
                info["provision_error"] = (
                    f"cloud-init did not finish on {ip} within "
                    f"{_PROVISION_TIMEOUT_S // 60} minutes"
                )
                return
            if info["abandoned"]:
                return

            # Sample the mtime *before* the rsync that ships it. Reading it
            # after records anything written in between as already pushed, and
            # an hour's value is written once, so the catch-up push never fires
            # and the worker runs the hour on the flat fallback.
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

    # Where the `spawn` helper tells a person to point their own shell.  A job
    # is not configured from here; see `_registry_path`.
    _WORKER_SNAPSHOT_REGISTRY = _DEFAULT_SNAPSHOT_REGISTRY
    # SIF cache path used during pype profiles build on the worker instance.
    # restore_program bind-mounts it from /mnt/merged back to this real path,
    # so singularity finds SIFs here without any path substitution.
    _WORKER_SIF_CACHE = "/opt/sif"

    @staticmethod
    def _registry_path() -> str:
        """The snapshot registry path, resolved as pype resolves it.

        `PYPE_SNAPSHOT_REGISTRY` from `__config__`, so a value set in the config
        file counts exactly as an exported one, and the default when neither is
        set.  Coordinator and worker are the same image and the same user, so
        this one path serves both and nothing has to be translated between them.
        """
        return PYPE_SNAPSHOT_REGISTRY or _DEFAULT_SNAPSHOT_REGISTRY

    def _job_script(
        self,
        command: str,
        log_dir: Optional[str],
        step_label: str = "step",
        profile_slug: str = "unknown",
        keep_inputs: bool = False,
    ) -> str:
        """The script that runs one job on a worker.

        Shared by cloud-init, which bakes it into a new instance, and by reuse,
        which writes it to one that is already up.
        """
        # Only what the command itself cannot carry.  `SnippetRuntime.get_runtime`
        # packs every non-default PYPE_* setting into the command as `VAR=value`
        # tokens, and an inline assignment beats an exported one, so anything
        # named in both is decided by the command and this block is its
        # fallback, not its override.  Adding a name here that pype resolves
        # itself only makes the effective value harder to predict.
        env_vars: dict[str, str] = {
            # Not PYPE_*, so the command's prefix filter excludes them.  That
            # filter is what keeps COMPUTE_BIO_TOKEN and the carbon API keys off
            # a command line stored in pipeline_runtime.yaml and uploaded to
            # compute.bio, and the same reasoning keeps the secret key here.
            "SCW_SECRET_KEY": self._secret_key,
            "SCW_DEFAULT_ZONE": self._zone,
            # Not __config__ settings: this job's naming context for the
            # worker's StorageBackend.
            "PYPE_SCW_WORKFLOW_SLUG": self._workflow_slug,
            "PYPE_SCW_PROFILE_SLUG": profile_slug,
            "PYPE_SCW_STEP_LABEL": step_label,
            "PYPE_SCW_RUN_FINGERPRINT": self._run_fingerprint,
            # The coordinator leaves this at its default, so nothing travels in
            # the command.  The instance's cache is local to it, so the
            # fetch-lock there is uncontended and would shed nothing: every
            # instance would call the carbon API for itself.  A follower never
            # calls it and reads only what _seed_worker_home and
            # _refresh_carbon_cache put there.
            "PYPE_CARBON_ROLE": "follower",
            # Not in __config__'s env_vars, so never in the command.
            "PYPE_HOME": self._WORKER_PYPE_HOME,
            # Properties of the image rather than of the run, and cheap
            # insurance if a coordinator is configured differently.
            "PYPE_OVERLAY_MODE": "scaleway",
            "PYPE_SINGULARITY_CACHE": self._WORKER_SIF_CACHE,
        }
        if self._project_id:
            env_vars["SCW_DEFAULT_PROJECT_ID"] = self._project_id
        if keep_inputs:
            # A batch lane: the backend leaves restored inputs attached for the
            # next iteration. Per job, so a later job on the same instance that
            # is not of a batch does not inherit it.
            env_vars["PYPE_SCW_KEEP_INPUTS"] = "1"
        # SCW_* cannot travel in the command at all, and the scratch volume is
        # created worker-side by _provision_scratch, so this is the only route
        # for a coordinator's setting to reach the instance that acts on it.
        scratch_size = os.environ.get("SCW_SCRATCH_SIZE_GB")
        if scratch_size:
            env_vars["SCW_SCRATCH_SIZE_GB"] = scratch_size

        env_block = "\n".join(f"export {k}='{v}'" for k, v in env_vars.items())

        # Send the job's output to the two files every reader expects, as
        # parallel.py's _run_command does. job.log keeps only the wrapper's own
        # output, and is never collected.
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
        ]
        job_script_lines.append("while true; do sleep 60; done")
        job_script = "\n".join(job_script_lines)
        return job_script

    def _build_cloud_init(
        self,
        command: str,
        log_dir: Optional[str],
        step_label: str = "step",
        profile_slug: str = "unknown",
        keep_inputs: bool = False,
    ) -> str:
        registry_json = json.dumps(self._working_registry, indent=2)

        job_script = self._job_script(
            command, log_dir, step_label, profile_slug, keep_inputs
        )

        parts = [
            "#cloud-config",
            "ssh_authorized_keys:",
            f"  - {self._ssh_pub_key}",
            "",
            "write_files:",
            # At the coordinator's own path, not a translated one: the command
            # carries PYPE_SNAPSHOT_REGISTRY and wins over any export, so the
            # worker must find the file where the command says it is.
            f"  - path: {self._registry_path()}",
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
                result = _ssh_run(
                    ip, self._poll_script(info), self._ssh_key_path
                )
            except (subprocess.TimeoutExpired, subprocess.SubprocessError) as e:
                self.log.log.warning(
                    f"SSH status check failed for {server_id}: {e}"
                )
                result = None
            if _ssh_transport_failed(result):
                # ssh could not carry the command, so this says nothing about
                # the job: not that it is silent, and above all not that the
                # instance answered.  Recording it as an answer is what used to
                # exempt an unreachable instance from the timeout below.  Drop
                # the multiplexed connection so the next cycle rebuilds it.
                self.log.log.warning(
                    f"SSH transport failure for {server_id} ({ip}): "
                    f"{result.stderr.strip() or 'exit status 255'}"
                )
                _ssh_drop_master(ip, self._ssh_key_path)
                result = None
            if result is not None:
                info["last_ssh_ok_at"] = time.time()
                result = self._split_poll_output(result, info)
                # Cheap: a local walk every poll, an rsync only when the
                # coordinator's cache actually gained a new value.
                self._refresh_carbon_cache(info)
                if result.returncode == 0 and result.stdout.strip():
                    code = result.stdout.strip()
                    info["exit_code"] = code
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

        # SSH did not answer this cycle.  Ask Scaleway what the instance is
        # doing before deciding anything: its own verdict is definite where
        # silence is not, and it names the cause in the message a person reads.
        state = None
        try:
            state = self._compute_api.get_server(server_id).get("state", "")
        except Exception as e:
            self.log.log.warning(
                f"Scaleway state fallback failed for {server_id}: {e}"
            )
        if state == "error":
            return (JobStatus.FAILED, "Instance error state")
        if state == "stopped":
            return (JobStatus.FAILED, "Instance stopped unexpectedly")

        # Only after at least one successful connection: an instance that was
        # never reachable is handled by the provisioning timeout, which names
        # that cause instead.  The job is failed even when the instance is still
        # running, because its exit code is only readable over SSH, so a lasting
        # silence means the outcome is unobtainable and a resume has to re-run
        # it.  Which of the two it is decides only the message.
        last_ok = info.get("last_ssh_ok_at")
        if last_ok and (time.time() - last_ok) > _UNRESPONSIVE_TIMEOUT_S:
            mins = _UNRESPONSIVE_TIMEOUT_S // 60
            detail = (
                "instance still reports running, so this is an sshd or "
                "network fault"
                if state == "running"
                else f"instance state {state or 'unknown'}"
            )
            return (
                JobStatus.FAILED,
                f"Instance unresponsive for >{mins}min ({detail})",
            )

        if state == "running":
            return (JobStatus.RUNNING, None)
        return (JobStatus.PENDING, None)

    def _collect_job_artifacts(
        self, run_id: str, job_data: dict[str, Any]
    ) -> None:
        """Bring the finished job's logs over before its status is written.

        Not in _on_job_terminal: Runtime attaches resource_consumption,
        data_sizes and snapshot_registry to the job entry as it records the
        terminal status, and that is the only time it looks.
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

        if status == JobStatus.COMPLETED:
            problem = self._unusable_outputs(snippet_log, snap_reg)
            if problem:
                status = self._reject_completion(run_id, snap_reg, problem)
        if status == JobStatus.COMPLETED and info.get("batch_id"):
            self._batch_durations.setdefault(info["batch_id"], []).append(
                time.time() - info["submitted_at"]
            )
            if snap_reg:
                self._batch_outputs.setdefault(info["batch_id"], set()).update(
                    snap_reg
                )

        self._cleanup_stranded_volumes(info, snippet_log)
        self._finalize_instance(run_id, info, status)

    def _unusable_outputs(self, snippet_log, snap_reg) -> Optional[str]:
        """Why a job reported complete cannot be trusted, or None.

        On this backend a registry entry *is* the output's address: the file
        lives in a snapshot and nothing can reach it by path. A job whose
        entries never arrived has therefore produced nothing usable, however
        cleanly it exited, and every step downstream fails later on a missing
        file with no hint of the real cause.

        Emptiness is deliberately not a symptom. A snippet may legitimately
        produce a zero-byte output, and steps in real pipelines do.
        """
        if snippet_log is None:
            # No snippet log directory at all: the rsync never brought the
            # worker's evidence back, so its snapshot id was never learned.
            # That snapshot is also leaked, since nothing can now name it.
            return (
                "its logs never came back from the worker, so any output it "
                "produced is unregistered and unreachable"
            )
        if not snap_reg:
            # Logs arrived and hold no registry: the snippet harvested
            # nothing, which is a legitimate thing for a step to do.
            return None

        for snap_id in {
            entry.get("snapshot_id")
            for entry in snap_reg.values()
            if entry.get("snapshot_id")
        }:
            try:
                self._storage_api.get_snapshot(snap_id)
            except Exception as e:
                return (
                    f"it registered snapshot {snap_id}, which cannot be read "
                    f"back ({e})"
                )
        return None

    def _reject_completion(self, run_id: str, snap_reg, reason: str) -> str:
        """Demote a job that exited cleanly but left nothing usable behind.

        Failing it is what lets the run recover: the existing cascade cancels
        the steps that would have consumed the missing outputs, and a resume or
        a resubmission re-runs this one. Leaving it complete instead strands
        the DAG in a state where an arbitrary later step fails on a missing
        file, and no number of resumes repairs it because nothing ever
        re-produces the output.

        Runs on the loop thread, from _monitor_job_completion, so writing the
        runtime here keeps the single-writer rule.
        """
        # Drop the lines naming data nobody can reach, so a resume re-runs the
        # job instead of trusting an address that does not resolve.
        removed = [key for key in (snap_reg or {}) if key in self._working_registry]
        for key in removed:
            del self._working_registry[key]
        if removed:
            self._save_working_registry()

        self.log.log.error(
            f"[FAILED] {run_id}: reported complete, but {reason}. "
            f"Marking it failed so a resume re-runs it"
            + (f"; dropped {len(removed)} registry entr(y/ies)" if removed else "")
        )
        self.runtime.update(
            run_id,
            JobStatus.FAILED.value,
            error_msg=f"Outputs unusable: {reason}",
        )
        self._cascade_cancel_on_failure(run_id)
        return JobStatus.FAILED

    def _cleanup_stranded_volumes(self, info: dict, snippet_log) -> None:
        """Read the worker's volume manifest and delete any volumes left
        behind. The manifest lives in the snippet's own log subdirectory
        (snippet_log, resolved by the caller via find_snippet_log)."""
        if snippet_log is None:
            self.log.log.warning(
                f"No resolvable snippet log directory, so its volume "
                f"manifest cannot be read: any volume it left behind will "
                f"not be reclaimed"
            )
            return
        # Unreadable means any volume this worker left attached is never
        # reclaimed, and the only symptom is the bill; read_json says so.
        manifest = read_json(
            Path(snippet_log.path) / "volume_manifest.json",
            self.log,
            "volume manifest",
        )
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
        missing = [
            name
            for name, value in (
                ("ip", ip),
                ("log_path", log_path),
                ("local_log_dir", local_log_dir),
                ("ssh key", self._ssh_key_path),
            )
            if not value
        ]
        if missing:
            # This is the only path that brings a job's evidence back before
            # the instance is destroyed, so declining to run it must be said.
            self.log.log.warning(
                f"Not collecting logs for instance "
                f"{info.get('server_id', '?')}: no {', '.join(missing)}"
            )
            return
        try:
            os.makedirs(local_log_dir, exist_ok=True)
            # Retried like every other rsync here: this one carries both a
            # job's evidence and the registry entries that make its outputs
            # reachable, and _on_job_terminal fails the job if it never
            # arrives, so a single reset connection would cost a completed
            # step.
            ok = _rsync_retrying(
                [
                    "rsync",
                    "-a",
                    "-e",
                    _ssh_rsh(self._ssh_key_path),
                    f"ubuntu@{ip}:{log_path}/",
                    f"{local_log_dir}/",
                ],
                f"Log from {ip}:{log_path}",
                self.log,
            )
        except Exception as e:
            self.log.log.warning(f"Log rsync failed for {ip}: {e}")
            return
        if ok:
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
        self._instance_info.pop(run_id, None)
        # Only the job's own nonzero exit: a rejected completion read exit 0,
        # and an unresponsive or errored instance never read one.
        job_failed = (
            status == JobStatus.FAILED
            and _REUSE_AFTER_FAILURE
            and info.get("exit_code") not in (None, "0")
        )
        batch_id = info.get("batch_id")
        # A lane stays for its batch whatever is left of its hour and whatever
        # it has attached: the next iteration is why both are there.
        lane = (
            batch_id
            if status == JobStatus.COMPLETED
            and not self.shutdown_pending
            and self._batch_pending(batch_id) > 0
            else None
        ) if batch_id else None
        if batch_id and not lane and status == JobStatus.COMPLETED:
            # The batch's last iteration here; hand it on as a plain instance.
            self._release_lane(info)
        if lane or (
            (status == JobStatus.COMPLETED or job_failed)
            and self._worth_keeping(info)
        ):
            # Billed for the hour either way: keep it for the next job.  The
            # quota slot stays taken, the instance is still there.
            info["abandoned"] = False
            info["lane"] = lane
            info["idle_since"] = time.time()
            self._idle_instances[info["server_id"]] = info
            self.log.log.info(
                f"Keeping instance {info['server_id']} idle "
                f"({self._paid_left(info) / 60:.0f} min of its paid hour left)"
            )
            return
        self._terminate_server(info["server_id"], "job finished")
        self.handler.quota_mgr.release()

    def _worth_keeping(self, info: dict) -> bool:
        """Whether a finished worker can safely take another job.

        Only a clean one: a volume the job left attached would be billed and
        would count against the instance's attach ceiling for the next job.
        """
        if _INSTANCE_REUSE_TTL_S <= 0 or self.shutdown_pending:
            return False
        if self._paid_left(info) < _REUSE_MIN_REMAINING_S:
            return False
        try:
            return (
                self._storage_api.count_attached_volumes(info["server_id"])
                == 1
            )
        except Exception as e:
            self.log.log.warning(
                f"Could not check volumes on {info['server_id']}, "
                f"not reusing it: {e}"
            )
            return False

    def _monitor_job_completion(self) -> None:
        super()._monitor_job_completion()
        # Every cycle, shutdown included: an idle instance past its hour is
        # billed by the minute for nothing.
        for info in list(self._idle_instances.values()):
            lane = info.get("lane")
            if lane and self._batch_pending(lane) == 0:
                # Nothing left for it: a plain idle instance if it comes clean.
                info["lane"] = lane = None
                reason = (
                    None
                    if self._release_lane(info) and self._worth_keeping(info)
                    else "batch finished"
                )
            elif self._paid_left(info) >= _REUSE_MIN_REMAINING_S:
                reason = None
            elif lane and (
                time.time() - info.get("idle_since", 0) <= _LANE_IDLE_GRACE_S
            ):
                reason = None  # its next iteration is claimed within a cycle
            else:
                reason = "paid hour over"
            if reason:
                self._idle_instances.pop(info["server_id"])
                self._terminate_server(info["server_id"], reason)
                self.handler.quota_mgr.release()
        self._merge_finished_batches()

    def _wait_ssh(self, ip: str, timeout: int = 180) -> bool:
        """Poll until SSH accepts connections. Returns True if reachable within timeout."""
        return wait_ssh(ip, self._ssh_key_path, timeout, self.log.log)

    def _wait_cloud_init(self, ip: str) -> bool:
        """Poll until cloud-init has finished. See wait_cloud_init."""
        return wait_cloud_init(
            ip, self._ssh_key_path, _PROVISION_TIMEOUT_S, self.log.log
        )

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
        if _rsync_retrying(cmd, f"{label} to {ip}", self.log):
            self.log.log.info(f"{label} synced to {ip}:{dest}")
            return True
        return False

    def _seed_worker_home(self, ip: str) -> None:
        """Seed a fresh instance and signal that its job may start.

        Two rsyncs: PYPE_MODULES for the workflow, PYPE_HOME for the registry
        and the carbon cache a follower reads instead of calling the API.
        `logs` is excluded (PYPE_LOGDIR lives inside and grows per run), and
        PYPE_HOME takes no --delete since a pre-built image may carry config
        this coordinator does not have.
        """
        pype_home = os.environ.get("PYPE_HOME") or os.path.join(
            os.path.expanduser("~"), ".bio_pype"
        )
        if os.path.isdir(pype_home) and not self._rsync_to_instance(
            ip,
            pype_home.rstrip("/"),
            self._WORKER_PYPE_HOME,
            delete=False,
            label="PYPE_HOME",
            excludes=("logs",),
        ):
            # Raising is the point.  This used to warn and carry on, so the
            # modules-ready marker was touched on an instance holding neither
            # the workflow nor the snapshot registry, and its job sat in
            # `running` for the lifetime of the pipeline. Failing provisioning
            # instead lets the loop retry the job on a fresh instance.
            raise PypeError(
                f"Could not seed PYPE_HOME on {ip}; the worker would have no "
                f"snapshot registry and no profile"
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
        newest = self._carbon_cache_mtime()
        if newest <= info.get("carbon_pushed_at", 0.0):
            return
        if self._push_carbon_cache(ip):
            info["carbon_pushed_at"] = newest

    def _mkdir_on_instance(self, ip: str, path: str) -> None:
        """Create *path* on the instance as ubuntu, reporting a refusal.

        Not fatal on its own: the rsync that follows says whether the
        destination is usable, and this only removes the common reason it
        would not be.
        """
        if not path or path == "/":
            return
        try:
            result = _ssh_run(
                ip, f"mkdir -p {shlex.quote(path)}", self._ssh_key_path
            )
        except Exception as e:
            self.log.log.warning(f"Could not create {path} on {ip}: {e}")
            return
        if result.returncode != 0:
            self.log.log.warning(
                f"Could not create {path} on {ip}: "
                f"{result.stderr.strip()}. A path outside /home/ubuntu needs "
                f"root, and the job runs as ubuntu."
            )

    def _sync_pype_modules(self, ip: str) -> None:
        """Rsync PYPE_MODULES to the worker, then signal that its job may start.

        **To the same absolute path**, because the job's command carries
        `PYPE_MODULES` as an inline assignment and that beats anything exported:
        a copy left at some other address is a copy nothing names.  Coordinator
        and worker are the same image and the same user, so the path is
        reproducible verbatim and there is nothing to translate.

        The value comes from `__config__`'s resolved settings rather than
        `os.environ`, matching how the command's own prefix is built
        (`pype/utils/queues.py:479`).  Read from the environment alone, a
        `PYPE_MODULES` set only in the config file made this a no-op while the
        command still named it, so the job started on an instance with no
        workflow.

        The marker is touched only once the modules are actually there. It used
        to be touched unconditionally, so a failed rsync started a job on an
        instance with no workflow to run, which then failed deep inside the
        snippet or hung, far from the rsync warning that explained it.
        """
        pype_modules = (PYPE_ENV_DICT.get("PYPE_MODULES") or "").rstrip("/")
        if pype_modules and os.path.isdir(pype_modules):
            # rsync creates the last component only, so the parent has to exist.
            self._mkdir_on_instance(ip, os.path.dirname(pype_modules))
            if not self._rsync_to_instance(
                ip,
                pype_modules,
                pype_modules,
                delete=True,
                label="PYPE_MODULES",
            ):
                raise PypeError(
                    f"Could not sync PYPE_MODULES to {ip}; the worker would "
                    f"have no workflow to run"
                )
        elif pype_modules:
            # Named but absent: the command will carry it and nothing will be
            # there, which is worth saying before the job fails looking for it.
            self.log.log.warning(
                f"PYPE_MODULES={pype_modules} is not a directory on the "
                f"coordinator, so nothing was synced to {ip}"
            )
        try:
            result = _ssh_run(
                ip,
                f"mkdir -p {_WORKER_STATE_DIR} && "
                f"touch {_MARKER_MODULES_READY}",
                self._ssh_key_path,
                timeout=10,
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

    def _admits_another_job(self) -> bool:
        """Stop launching once the instance cap is full; retried next cycle.

        slurm and lsf have always overridden this and scaleway never did, so
        the quota manager counted instances without anything consulting it:
        `allocate` and `release` kept a tally that nothing read, and the
        progress display reported `available_slots: -6` while 14 instances ran
        against a cap of 8.

        Enforcing it here is also what keeps the run inside the *provider's*
        quota, which is the harder limit. Submitting past the local cap meant
        Scaleway refusing the surplus with `quotas_exceeded`, once per job per
        poll cycle, which read like a provider problem and was ours.
        """
        # An idle worker can be reused or evicted, so it never blocks a job.
        if self.handler.quota_mgr.can_allocate(1) or self._idle_instances:
            return True
        stats = self.handler.quota_mgr.get_stats()
        self.log.log.debug(
            f"Instance cap full ({stats['current_jobs']}/"
            f"{stats['max_jobs']}), deferring remaining submissions."
        )
        return False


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


class ScalewayHelpFormatter(SubcommandHelpFormatter):
    """Separates the scaleway verbs into what they are for.

    The flat list had grown past a dozen entries with bootstrap, storage,
    inspection and deletion all mixed together. The split mirrors the section
    comments in QueueAdmin, and keeps looking apart from deleting: listing
    says what exists and never decides what is safe to remove, which is easy
    to forget when both appear in one alphabetical run.
    """

    CATEGORIES: ClassVar[dict[str, list[str]]] = {
        "Setting up": ["spawn", "save-image"],
        "Results and storage": ["harvest-results", "compact"],
        "Profile registry": [
            "save-registry",
            "restore-registry",
            "check-registry",
        ],
        "Inspecting (read-only)": ["instances", "volumes", "snapshots"],
        "Reclaiming (destructive)": [
            "terminate",
            "delete-volume",
            "delete-snapshot",
        ],
    }


class _DictRegistry:
    """get/put over a plain dict, so merge_snapshots serves both callers.

    The profile build keeps a `SnapshotRegistry` backed by its own file; the
    queue keeps this run's entries in memory and flushes them itself. The merge
    needs only these two operations, so this is the whole adapter rather than a
    second copy of the merge.

    Unlike `SnapshotRegistry.put` it merges into the existing entry, so fields
    the merge does not know about survive a rewrite.
    """

    def __init__(self, data: dict):
        self._data = data

    def get(self, key: str) -> Optional[dict]:
        return self._data.get(key)

    def put(
        self,
        key: str,
        snapshot_id: str,
        in_snapshot_path: str,
        bind_path: Optional[str] = None,
        size_bytes: Optional[int] = None,
    ) -> None:
        entry = dict(self._data.get(key) or {})
        entry["snapshot_id"] = snapshot_id
        entry["in_snapshot_path"] = in_snapshot_path
        if bind_path:
            entry["bind_path"] = bind_path
        if size_bytes is not None:
            entry["size_bytes"] = size_bytes
        self._data[key] = entry


def merge_snapshots(
    storage,
    server_id,
    registry,
    by_snapshot,
    wasteful,
    log,
    cap_bytes: int,
    name_prefix: str,
    keep_originals: bool = False,
    billed_per_snapshot: Optional[dict[str, int]] = None,
    protected: Optional[set] = None,
) -> int:
    """Restore, pack into capped volumes, snapshot each, rewrite, delete.

    Returns how many source snapshots were merged, so a caller running passes
    until the backlog is gone can tell "merged some" from "found nothing worth
    merging" without inspecting the registry itself.

    Bins are capped so a step needing one small file does not restore the
    whole profile.

    Deletion order is forced by the API: DeleteSnapshot requires the
    snapshot "must not be in use", and a volume restored from one holds a
    reference, so every restored volume must be gone first.

    Every source is attached at once, plus the destination, so a pass is bounded
    by what this instance can still attach (`_attach_budget`) and by
    _MAX_COMPACT_SOURCES.  Sources arrive in priority order and the tail is
    dropped, never the head.  The remainder is left registered and is merged by
    the next call, which for the queue is another pass or the next drain point,
    and for the CLI is running `compact` again.
    """
    billed_per_snapshot = billed_per_snapshot or {}
    protected = protected or set()
    # A second lock on the door that cost a profile. Selection already excludes
    # these, so anything caught here is a bug upstream and says so: one
    # snapshot backing both `<profile>/programs/ffmpeg` and a path-keyed model
    # file was merged and deleted, and the machine level registry, which no
    # run rewrites, was left naming a snapshot that no longer existed.
    if protected:
        blocked = [s for s in wasteful if s in protected]
        if blocked:
            log.log.error(
                f"Refusing to merge {len(blocked)} snapshot(s) owned by the "
                f"profile build: {', '.join(blocked)}. Selection should have "
                f"excluded them; this is a bug, but nothing was touched."
            )
            wasteful = [s for s in wasteful if s not in protected]
        if len(wasteful) < 2:
            log.log.info("Nothing left to merge once protected snapshots are excluded")
            return 0
    limit = min(
        _MAX_COMPACT_SOURCES,
        _attach_budget(
            storage, server_id, _COMPACT_RESERVED_SLOTS, log
        ),
    )
    if limit < 2:
        log.log.info(
            f"Not merging now: this instance has room for {limit} more "
            f"attached volume(s) of the {_ATTACH_CEILING} it allows, and a "
            f"merge needs two sources plus a destination. The snapshots stay "
            f"registered and merge once something detaches."
        )
        return 0
    if len(wasteful) > limit:
        log.log.info(
            f"Merging {limit} of {len(wasteful)} snapshots this pass; an "
            f"instance takes only so many volumes at once. The remaining "
            f"{len(wasteful) - limit} are untouched and merge on the next pass."
        )
        wasteful = wasteful[:limit]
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
        packed = _pack_bins(measured, cap_bytes)
        bins = [b for b in packed if len(b) > 1]
        alone = [b[0] for b in packed if len(b) == 1]
        for snap_id, _vol, _mount, size, _e in alone:
            log.log.info(
                f"Leaving {snap_id} alone: nothing else fits beside its "
                f"{size / 1_000_000_000:.2f} GB within "
                f"{cap_bytes / 1_000_000_000:.1f} GB"
            )
        if not bins:
            log.log.info(
                f"Nothing to merge at a {cap_bytes / 1_000_000_000:.1f} GB "
                f"cap: no two snapshots fit in one volume. A larger cap merges "
                f"more, at the cost of a step restoring a bigger volume "
                f"for one small file."
            )
            raise _NothingToDo()
        log.log.info(
            f"Packing {sum(len(b) for b in bins)} snapshots into "
            f"{len(bins)} volume(s) of at most {cap_bytes / 1_000_000_000:.1f} GB"
        )

        for index, members in enumerate(bins):
            bin_bytes = sum(m[3] for m in members)
            bin_entries = sum(m[4] for m in members)
            dest_size = _volume_size(
                bin_bytes, bin_entries, buffer=_COMPACT_BUFFER
            )
            with staging_volume(
                storage,
                server_id,
                f"pype-tmp-compact-dest-{_pype_ts()}",
                f"{name_prefix}-{index}-{_pype_ts()}",
                bin_bytes,
                bin_entries,
                log=log,
                buffer=_COMPACT_BUFFER,
                prefix="cow-compact-dest-",
            ) as staged:
                for _snap, _vol, mountpoint, _s, _e in members:
                    # Files are stored at their full path relative to
                    # root, so merging is a plain overlay of one tree onto
                    # another and in_snapshot_path stays valid unchanged.
                    shutil.copytree(
                        str(mountpoint),
                        str(staged.mount),
                        symlinks=True,
                        dirs_exist_ok=True,
                        # mkfs.ext4 puts a root-owned 0700 lost+found at
                        # the root of every volume. Reading it as ubuntu
                        # raises, and it is filesystem bookkeeping rather
                        # than anything staged.
                        ignore=shutil.ignore_patterns("lost+found"),
                    )
            new_total += dest_size
            for snap_id, _vol, _mount, _s, _e in members:
                snapshot_map[snap_id] = staged.snapshot_id
            log.log.info(
                f"Bin {index}: {len(members)} snapshot(s), "
                f"{bin_bytes / 1_000_000_000:.2f} GB of data into a "
                f"{dest_size / 1_000_000_000:.1f} GB volume -> "
                f"{staged.snapshot_id}"
            )
    except _NothingToDo:
        _release_sources(storage, server_id, measured, log)
        return 0
    except Exception:
        log.log.error(
            "Compaction failed before the registry was touched; the "
            "original snapshots are untouched and still authoritative"
        )
        _release_sources(storage, server_id, measured, log)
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
        _release_sources(storage, server_id, measured, log)
        for new_snap_id in set(snapshot_map.values()):
            try:
                storage.delete_snapshot(new_snap_id)
                log.log.info(f"Discarded unused snapshot {new_snap_id}")
            except Exception as e:
                log.log.warning(
                    f"Could not discard {new_snap_id}: {e}. Remove it with "
                    f"'pype queues scaleway delete-snapshot {new_snap_id}'."
                )
        return 0

    # Sources are still attached; release them before deleting anything.
    _release_sources(storage, server_id, measured, log)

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
                size_bytes=entry.get("size_bytes"),
            )
            rewritten += 1
    log.log.info(f"Rewrote {rewritten} registry entries")

    if keep_originals:
        log.log.info(
            "Keeping the original snapshots (--keep-originals). Delete "
            "them with 'pype queues scaleway delete-snapshot <id>...' once "
            "you are satisfied."
        )
        for snap_id in snapshot_map:
            log.log.info(f"  superseded: {snap_id}")
        return len(snapshot_map)

    for snap_id in snapshot_map:
        if snap_id in protected:
            log.log.error(f"Not deleting {snap_id}: the profile build owns it")
            continue
        try:
            snapshot = storage.get_snapshot(snap_id)
            if snapshot.get("references"):
                log.log.warning(
                    f"Not deleting {snap_id}: still referenced by "
                    f"{len(snapshot['references'])} resource(s)"
                )
                continue
            # Checked here rather than only at selection because this is the
            # irreversible step, and a saved registry bundle is the one thing
            # that can rebuild a coordinator's profile from nothing. It is not
            # named by any registry, so it cannot be excluded by id: the tag
            # is the only thing that identifies it.
            if _REGISTRY_KIND_TAG in (snapshot.get("tags") or []):
                log.log.error(
                    f"Not deleting {snap_id}: it is a saved profile registry "
                    f"bundle, which nothing else can reconstruct"
                )
                continue
            storage.delete_snapshot(snap_id)
            log.log.info(f"Deleted superseded snapshot {snap_id}")
        except Exception as e:
            log.log.warning(f"Could not delete {snap_id}: {e}")
    return len(snapshot_map)


def _release_sources(storage, server_id, measured, log) -> None:
    """Detach and delete every restored source volume.

    Every exit from _merge_snapshots runs this, the success path
    included: the API refuses to delete a snapshot while a volume
    restored from it holds a reference, so the sources have to be gone
    before anything else happens.  Clearing the list makes a second call
    a no-op, so the exit paths do not have to reason about each other.
    """
    for _snap, vol_id, mountpoint, _s, _e in measured:
        _discard_mounted_volume(
            storage, server_id, vol_id, mountpoint, log, "compaction"
        )
    measured.clear()

def _pack_bins(measured: list[tuple], cap_bytes: int) -> list[list[tuple]]:
    """Group sources into bins no larger than one volume's worth.

    First fit decreasing: largest first, each into the first open bin it
    fits.  Next fit considered only the bin currently open, so a large
    source between two small ones stopped them ever meeting.

    Sorting is separate from placing on purpose: a future grouping strategy
    replaces the sort and leaves the packer alone.

    A source too big for an empty bin gets one of its own.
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


class QueueAdmin:
    """Scaleway cli helpers, for everything the queue does not do itself.

    It started as bootstrap work that has to happen *before* a run, since the
    queue creates and destroys its own workers but nothing creates the
    coordinator instance or the pre-built worker image it looks for. It has
    since grown the other things nothing else owns: taking results out of a
    run, keeping the profile registry, and saying what exists in the project
    so an operator can reclaim it. See ScalewayHelpFormatter.CATEGORIES.
    """

    def __init__(self):
        self.name = "scaleway"
        self.description = "Companion scripts for the Scaleway queue"

    def add_parser(self, subparsers: Any) -> Any:
        """Add argument parser for this queue admin."""
        return subparsers.add_parser(
            self.name,
            help=self.description,
            description=self.description,
            formatter_class=ScalewayHelpFormatter,
            add_help=False,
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
        elif args.action == "harvest-results":
            self._harvest_results(args, log)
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

    # --- registry durability ---------------------------------------------
    # A separate snapshot holding the registry file verbatim, so a fresh
    # coordinator can adopt an existing profile.  See CLAUDE.md, "The registry
    # is saved in a snapshot of its own".

    _REGISTRY_KIND_TAG = _REGISTRY_KIND_TAG
    _REGISTRY_IN_SNAPSHOT_NAME = "snapshot_registry.json"
    # The workflow travels with the registry: the registry names snapshots,
    # but the built profile YAML and the snippets live in PYPE_MODULES, so a
    # coordinator holding only the registry has nothing to run.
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

        with staging_volume(
            storage,
            server_id,
            f"pype-tmp-registry-{_pype_ts()}",
            f"pype-registry"
            f"{self._name_suffix(args, 'workflow', 'profile', 'version')}"
            f"-{_pype_ts()}",
            data_bytes,
            entry_count,
            log=log,
            tags=tags,
            prefix="cow-registry-",
        ) as staged:
            shutil.copy2(
                str(registry_path),
                str(staged.mount / self._REGISTRY_IN_SNAPSHOT_NAME),
            )
            if modules_path:
                shutil.copytree(
                    str(modules_path),
                    str(staged.mount / self._MODULES_IN_SNAPSHOT_NAME),
                    symlinks=True,
                )
            (staged.mount / self._BUNDLE_MANIFEST_NAME).write_text(
                json.dumps(
                    {
                        "registry_path": str(registry_path),
                        "modules_path": (
                            str(modules_path) if modules_path else None
                        ),
                        "saved_at": _dt.datetime.now(
                            _dt.timezone.utc
                        ).isoformat(),
                        "tags": tags,
                    },
                    indent=2,
                )
            )

        log.log.info(
            f"Saved {len(entries)} registry entries"
            + (f" and {modules_path}" if modules_path else "")
            + f" to snapshot {staged.snapshot_id} [{', '.join(tags)}]"
        )

    def _check_registry(self, args, log) -> None:
        """Report registry entries whose snapshot no longer exists.

        A dangling entry otherwise fails only when a worker tries to restore
        it, minutes in and once per job in parallel.

        One directional on purpose: reporting snapshots that nothing
        references would flag the worker image's backing snapshot and the
        registry bundles, which are unreferenced by design.

        Needs no volumes, so it runs anywhere the registry file is readable.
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
            _discard_mounted_volume(
                storage, server_id, vol_id, mount, log, "registry restore"
            )
        log.log.info(
            f"Restored {len(entries)} registry entries from "
            f"{snapshot['id']} to {registry_path}"
        )
        if restored_modules:
            self._set_modules_path(restored_modules, args, log)

    def _set_modules_path(self, modules: Path, args, log) -> None:
        """Point PYPE_MODULES at the restored tree, in pype's config file.

        `__config__.py` reads that file for any setting absent from the
        environment, so one line there holds for every shell, every non-login
        `ssh host pype ...` and every resume submitted as a job, where an export
        has to be repeated in each new session.  The registry's `pype-activate`
        cannot serve here: it resolves a path through `installed.db`, which a
        restored coordinator has no row in, and `PYPE_MODULES` is frequently not
        a registry path at all.

        Written unasked because a coordinator serves one workflow by
        construction: the snapshot registry has a single location and names the
        profile this bundle built, so there is no second workflow whose setting
        this could be trampling.
        """
        previous = _set_config_setting("PYPE_MODULES", str(modules))
        if previous and os.path.abspath(previous) != os.path.abspath(str(modules)):
            log.log.warning(
                f"Restored workflow modules to {modules}; replaced "
                f"PYPE_MODULES={previous} in {pype_config}"
            )
        else:
            log.log.info(
                f"Restored workflow modules to {modules} and set "
                f"PYPE_MODULES there in {pype_config}"
            )
        exported = os.environ.get("PYPE_MODULES")
        if exported and os.path.abspath(exported) != os.path.abspath(str(modules)):
            # The one case where writing the file changes nothing: the
            # environment wins, so this shell would still use the old tree.
            log.log.warning(
                f"PYPE_MODULES={exported} is exported in this shell and "
                f"overrides the config file: export PYPE_MODULES={modules}"
            )
        if getattr(args, "print_modules_path", False):
            # stdout carries the path alone; every log line goes to stderr.
            print(modules)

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

        recorded = read_json(
            mount / self._BUNDLE_MANIFEST_NAME, log, "bundle manifest"
        ).get("modules_path")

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
        """Merge the profile registry's sub-floor snapshots and rewrite it.

        Scaleway's minimum snapshot is 1 GB and most artifacts are smaller, so
        each wastes most of a gigabyte.  Snapshots at or above the floor waste
        nothing and are left alone.  Selection reads sizes from the API, so
        nothing is restored to decide.  Must run on the coordinator, where the
        volumes attach and the registry lives.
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

        if args.single:
            # Every snapshot is a candidate and the bin has no practical cap.
            args.max_size_gb = args.bin_size_gb = _MAX_VOLUME_BYTES / 1e9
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

        merge_snapshots(
            storage,
            server_id,
            registry,
            by_snapshot,
            wasteful,
            log,
            cap_bytes=int(args.bin_size_gb * 1_000_000_000),
            name_prefix=f"pype-prof-compact-{self._profiles_label(entries)}",
            keep_originals=args.keep_originals,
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

    # --- results harvest ---------------------------------------------------

    def _harvest_results(self, args, log) -> None:
        """Upload a run's declared final outputs to Scaleway Object Storage.

        Deliberately manual, so it can be run against an unfinished run and
        collect the finals of the steps that succeeded so far.  It is named for
        where results *go*, not where they come from: a path is read out of a
        snapshot when the registry names one and off the filesystem otherwise,
        so an HPC run harvests through the same verb with nothing to mount.
        """
        runtime_yaml = os.path.abspath(args.runtime_yaml)
        run_dir = os.path.dirname(runtime_yaml)
        log_dir = PipelineLogDir(run_dir)

        with open(runtime_yaml, "rt") as f:
            runtime_data = yaml.safe_load(f) or {}
        metadata = runtime_data.get("__pipeline_metadata__", {})

        bucket = args.bucket or os.environ.get("SCW_OBJECT_BUCKET")
        if not bucket:
            raise PypeError(
                "No bucket given: pass --bucket or set SCW_OBJECT_BUCKET."
            )
        # md5 of the run directory, the same fingerprint the queue names its
        # instances and snapshots with, so a bucket entry traces back to them.
        fingerprint = hashlib.md5(run_dir.encode()).hexdigest()[:6]
        prefix = args.prefix or (
            f"{_slug(metadata.get('run_name') or 'run', 40)}-{fingerprint}"
        )

        plan = self._plan_harvest(log_dir, runtime_data, log)
        if not plan:
            return

        snapshots = sorted(
            {p["snapshot_id"] for p in plan if p["snapshot_id"]}
        )
        local = [p for p in plan if p["state"] == "local"]
        missing = [p for p in plan if p["state"] == "missing"]

        log.log.info(
            f"{len(plan) - len(missing)} final output(s) to upload to "
            f"{bucket}/{prefix} ({len(snapshots)} snapshot(s), "
            f"{len(local)} local file(s)); {len(missing)} not produced yet"
        )
        if args.dry_run:
            for item in plan:
                target = (
                    "not produced yet"
                    if item["state"] == "missing"
                    else f"-> {prefix}/{item['path'].lstrip('/')}"
                )
                log.log.info(f"  {item['state']:8} {item['path']} {target}")
            if args.purge:
                self._report_purge_dry_run(plan, log_dir, runtime_data, log)
            return

        _require_rclone()
        remote = _rclone_remote_env()
        # Before the lock and before any attach: a mistyped bucket is the most
        # likely mistake here, and finding it on the first PUT would mean
        # unwinding a held lock and a restored volume to report it.
        _rclone_check_bucket(bucket, remote, log)

        # The lock exists only because mounting a snapshot races the
        # coordinator's compaction. Nothing to mount, nothing to serialise, so
        # an HPC run harvests while it is still going.
        lock = None
        if snapshots and not args.force:
            lock = CoordinatorLock(
                log_dir.coordinator_lock, log=log, override_flag="--force"
            )
            lock.acquire()
        elif snapshots and args.force:
            log.log.warning(
                "--force: not taking the coordinator lock. If a compaction "
                "deletes a snapshot before this reaches it the harvest fails "
                "partway; re-running it resolves against the rewritten "
                "registry."
            )

        # One failing source must not abandon the others: this verb exists to
        # collect what is available, so every failure is logged, the rest are
        # attempted, and the summary raises at the end so the exit code still
        # says the harvest was incomplete.
        uploaded = 0
        failures: list[str] = []
        try:
            if local:
                # Every local final shares one root, so they are one
                # invocation, exactly like a snapshot's members.
                try:
                    _rclone_copy(
                        "/",
                        [item["path"].lstrip("/") for item in local],
                        bucket,
                        prefix,
                        remote,
                        log,
                    )
                    uploaded += len(local)
                except Exception as e:
                    log.log.error(f"Local files failed to upload: {e}")
                    failures.append(f"{len(local)} local file(s)")
            count, snapshot_failures = self._harvest_from_snapshots(
                plan, snapshots, bucket, prefix, remote, log
            )
            uploaded += count
            failures.extend(snapshot_failures)
            # Inside the lock: deleting a snapshot races the coordinator's
            # compaction the same way mounting one does.
            if args.purge:
                self._purge_snapshots(
                    plan,
                    log_dir,
                    runtime_data,
                    failures,
                    bucket,
                    prefix,
                    remote,
                    log,
                )
        finally:
            if lock is not None:
                lock.release()

        self._report_harvest(plan, uploaded, bucket, prefix, log)
        if failures:
            sources = len(snapshots) + (1 if local else 0)
            raise PypeError(
                f"Harvest incomplete: {len(failures)} of {sources} source(s) "
                f"failed ({', '.join(failures)}). Everything else was "
                f"uploaded; re-run to retry, already-uploaded objects are "
                f"skipped."
            )

    def _purge_snapshots(
        self, plan, log_dir, runtime_data, failures, bucket, prefix, remote, log
    ) -> None:
        """Delete this run's snapshots, once the bucket demonstrably has the
        results.

        At this moment the snapshots are the only copy of everything this run
        produced, so the order is not negotiable: upload, confirm by *reading
        the bucket back*, and only then delete.  rclone verifies a checksum as
        it copies, but that says the transfer it made was sound, not that an
        object is there now; the one thing worth checking before an
        irreversible delete is the state of the destination itself.

        It refuses on anything less than a finished run, because a snapshot
        holds more than the finals: after compaction one bin carries several
        steps' outputs, intermediates included, and those are what a resume
        needs.  Purging an unfinished run would leave it unable to continue and
        with no way back.
        """
        refusals = self._purge_refusals(plan, runtime_data, failures)
        if refusals:
            log.log.warning(
                "Not purging: " + "; ".join(refusals) + ". The snapshots are "
                "left as they are; re-run with --purge once the run is "
                "complete."
            )
            return

        absent = self._unverified_uploads(plan, bucket, prefix, remote, log)
        if absent:
            log.log.error(
                f"Not purging: {len(absent)} final output(s) are not in "
                f"{bucket}/{prefix} after the upload reported success "
                f"({', '.join(absent[:5])}"
                f"{', ...' if len(absent) > 5 else ''}). This is the check "
                f"that exists to stop a delete from being the last word."
            )
            return

        storage = self._storage_api()
        purgeable, kept = self._purgeable_snapshots(log_dir, storage, log)
        for snapshot_id, reason in kept:
            log.log.info(f"Keeping snapshot {snapshot_id}: {reason}")
        if not purgeable:
            log.log.info("Nothing to purge: this run owns no snapshots")
            return

        log.log.info(
            f"Every final output is in {bucket}/{prefix}; deleting "
            f"{len(purgeable)} snapshot(s) of this run"
        )
        self._delete_resources(
            purgeable, storage.delete_snapshot, "snapshot", log
        )

    def _report_purge_dry_run(self, plan, log_dir, runtime_data, log) -> None:
        """What --purge would do, minus the one thing a dry run cannot do.

        The refusals are all knowable now; whether the bucket holds the results
        is not, since nothing has been uploaded.
        """
        refusals = self._purge_refusals(plan, runtime_data, failures=[])
        if refusals:
            log.log.info("Would not purge: " + "; ".join(refusals))
            return
        purgeable, kept = self._purgeable_snapshots(
            log_dir, self._storage_api(), log
        )
        for snapshot_id, reason in kept:
            log.log.info(f"  keep   {snapshot_id} ({reason})")
        for snapshot_id in purgeable:
            log.log.info(f"  purge  {snapshot_id}")
        log.log.info(
            f"Would delete {len(purgeable)} snapshot(s), but only after "
            f"confirming every final output is in the bucket, which a dry run "
            f"cannot do because it uploads nothing"
        )

    @staticmethod
    def _purge_refusals(plan, runtime_data, failures) -> list[str]:
        """Every reason not to delete anything, so one message names them all."""
        refusals = []
        if failures:
            refusals.append(f"{len(failures)} source(s) failed to upload")
        missing = [p for p in plan if p["state"] == "missing"]
        if missing:
            refusals.append(
                f"{len(missing)} declared final output(s) were never produced"
            )
        failed_steps = sorted(
            {
                p["step"]
                for p in plan
                if p["step_status"] == JobStatus.FAILED.value
            }
        )
        if failed_steps:
            refusals.append(
                f"final outputs come from failed step(s) "
                f"{', '.join(failed_steps)}"
            )
        unfinished = sorted(
            {
                job.get("name") or run_id
                for run_id, job in runtime_data.items()
                if isinstance(job, dict)
                and not run_id.startswith("__")
                and job.get("status")
                and job["status"] != JobStatus.COMPLETED.value
            }
        )
        if unfinished:
            # A snapshot holds intermediates too, and those are what a resume
            # reads.  Deleting them is what makes an unfinished run
            # unfinishable.
            refusals.append(
                f"{len(unfinished)} job(s) have not completed "
                f"({', '.join(unfinished[:5])}"
                f"{', ...' if len(unfinished) > 5 else ''})"
            )
        return refusals

    @staticmethod
    def _unverified_uploads(plan, bucket, prefix, remote, log) -> list[str]:
        """Which planned outputs cannot be found in the bucket.

        One recursive listing rather than a call per file.  A directory output
        counts as present when anything was written beneath it, and an empty
        file counts as present: a 0-byte final is legitimate here (a scene list
        with no scenes), so size is never the test.
        """
        result = subprocess.run(
            [
                "rclone",
                "lsjson",
                "--recursive",
                "--files-only",
                f"scw:{bucket}/{prefix}",
            ],
            env=remote,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            # Unverifiable is not verified: refuse rather than delete.
            log.log.error(
                f"Could not list {bucket}/{prefix} to confirm the upload: "
                f"{result.stderr.strip()}"
            )
            return [p["path"] for p in plan if p["state"] != "missing"]
        try:
            listed = {item["Path"] for item in json.loads(result.stdout)}
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            log.log.error(f"Could not read the listing of {bucket}/{prefix}: {e}")
            return [p["path"] for p in plan if p["state"] != "missing"]

        absent = []
        for item in plan:
            if item["state"] == "missing":
                continue
            key = item["path"].lstrip("/")
            if key in listed:
                continue
            # A directory output: anything under it is enough.
            if any(entry.startswith(key.rstrip("/") + "/") for entry in listed):
                continue
            absent.append(item["path"])
        return absent

    @staticmethod
    def _purgeable_snapshots(log_dir, storage, log) -> tuple[list, list]:
        """This run's snapshots, and the ones deliberately left behind.

        The run's saved registry is the *merged* view, so it names the profile
        build's snapshots too, and a program is indistinguishable from an output
        by key. Excluding them by id is what keeps this from deleting the
        coordinator's profile, which no run rewrites and which would then point
        at snapshots that no longer exist.
        """
        registry = read_json(
            Path(log_dir.path) / "snapshot_registry.json",
            log,
            "working registry",
        )
        owned_by_build = _build_registry_snapshots(log)
        named = {
            entry["snapshot_id"]
            for entry in registry.values()
            if isinstance(entry, dict) and entry.get("snapshot_id")
        }
        candidates = sorted(named - owned_by_build)

        purgeable = []
        kept = [
            (snapshot_id, "the profile build owns it")
            for snapshot_id in sorted(named & owned_by_build)
        ]
        for snapshot_id in candidates:
            try:
                snapshot = storage.get_snapshot(snapshot_id)
            except Exception as e:
                kept.append((snapshot_id, f"could not be read ({e})"))
                continue
            if snapshot.get("references"):
                kept.append(
                    (
                        snapshot_id,
                        f"still referenced by "
                        f"{len(snapshot['references'])} resource(s)",
                    )
                )
                continue
            if _REGISTRY_KIND_TAG in (snapshot.get("tags") or []):
                # The one thing that can rebuild a coordinator's profile from
                # nothing, and no registry names it.
                kept.append((snapshot_id, "it is a saved profile registry"))
                continue
            purgeable.append(snapshot_id)
        return purgeable, kept

    def _plan_harvest(self, log_dir, runtime_data: dict, log) -> list[dict]:
        """Resolve each declared final output to where its bytes are.

        Three states: `snapshot` (the working registry names one), `local` (a
        plain file, which is every non-Scaleway queue), `missing` (the step has
        not produced it).  A step still running is `missing` for free: the
        registry only gains entries when _on_job_terminal merges a finished
        job's record, and process.py harvests only on returncode 0.
        """
        manifest = log_dir.pipeline_outputs_tsv
        if not os.path.isfile(manifest):
            log.log.warning(
                f"No {os.path.basename(manifest)} in {log_dir.path}: this run "
                f"declared no outputs, so there is nothing to harvest."
            )
            return []

        import csv as _csv

        with open(manifest, newline="") as f:
            rows = [
                r
                for r in _csv.DictReader(f, delimiter="\t")
                if (r.get("final") or "").lower() == "true"
            ]
        if not rows:
            log.log.warning(
                "No step in this pipeline declares final_outputs, so there is "
                "nothing to harvest. Declare them in the pipeline YAML."
            )
            return []

        registry = read_json(
            Path(log_dir.path) / "snapshot_registry.json", log, "working registry"
        )
        # Same name-to-status join check_final_outputs makes, so a deliverable
        # written by a command that succeeded inside a step that later failed
        # is reported rather than passed off as a clean result.
        status_by_step = {
            job["name"]: job.get("status", "")
            for job in runtime_data.values()
            if isinstance(job, dict) and job.get("name")
        }

        plan: list[dict] = []
        seen: set = set()
        for row in rows:
            path = row.get("path", "")
            if not path or path in seen:
                continue
            seen.add(path)
            entry = registry.get(path) or {}
            if entry.get("snapshot_id"):
                state, snapshot = "snapshot", entry["snapshot_id"]
            elif os.path.isfile(path):
                state, snapshot = "local", None
            else:
                state, snapshot = "missing", None
            plan.append(
                {
                    "path": path,
                    "step": row.get("step_name", ""),
                    "state": state,
                    "snapshot_id": snapshot,
                    "in_snapshot_path": entry.get("in_snapshot_path"),
                    "step_status": status_by_step.get(row.get("step_name", "")),
                }
            )
        return plan

    def _harvest_from_snapshots(
        self, plan, snapshots, bucket, prefix, remote, log
    ) -> tuple[int, list[str]]:
        """Restore, mount and upload one snapshot at a time.

        Sequential on purpose: an instance takes a limited number of attached
        volumes, and holding a dozen mounts to save a few minutes on a verb
        that runs once is not a trade worth making.

        A snapshot that cannot be restored or read is reported and skipped
        rather than ending the harvest: under --force a compaction may have
        just replaced it, and the remaining results are still worth having.
        Returns what was uploaded and what failed, so the caller can exit
        non-zero without pretending the run was clean.
        """
        if not snapshots:
            return 0, []
        storage = self._storage_api()
        server_id = _get_instance_id()
        uploaded = 0
        failures: list[str] = []
        for snap_id in snapshots:
            members = [p for p in plan if p["snapshot_id"] == snap_id]
            mountpoint = Path(tempfile.mkdtemp(prefix="cow-harvest-"))
            vol_id = None
            try:
                vol_id, _ = _restore_and_mount(
                    storage,
                    server_id,
                    snap_id,
                    f"pype-tmp-harvest-{_pype_ts()}",
                    mountpoint,
                )
                _rclone_copy(
                    str(mountpoint),
                    [m["in_snapshot_path"] for m in members],
                    bucket,
                    prefix,
                    remote,
                    log,
                )
                uploaded += len(members)
            except Exception as e:
                log.log.error(
                    f"Snapshot {snap_id} failed, holding "
                    f"{len(members)} final output(s): {e}"
                )
                for member in members:
                    log.log.error(f"  not uploaded: {member['path']}")
                failures.append(f"snapshot {snap_id}")
            finally:
                if vol_id is not None:
                    _discard_mounted_volume(
                        storage, server_id, vol_id, mountpoint, log, "harvest"
                    )
                else:
                    shutil.rmtree(str(mountpoint), ignore_errors=True)
        return uploaded, failures

    @staticmethod
    def _report_harvest(plan, uploaded, bucket, prefix, log) -> None:
        log.log.info(
            f"Uploaded {uploaded} final output(s) to {bucket}/{prefix}"
        )
        for item in plan:
            if item["state"] == "missing":
                log.log.warning(
                    f"Not produced yet, skipped: {item['path']} "
                    f"(step {item['step']}, {item['step_status'] or 'unknown'})"
                )
            elif item["step_status"] == JobStatus.FAILED.value:
                log.log.warning(
                    f"Uploaded from a step that later failed: {item['path']} "
                    f"(step {item['step']}). It is a complete file, but the "
                    f"step did not finish, so treat it as partial."
                )

    # --- listing -----------------------------------------------------------
    # Read-only, deliberately: these say what exists and never decide what is
    # safe to remove.  See CLAUDE.md, "Listing never decides what to delete".

    @staticmethod
    def _age(created: Optional[str]) -> str:
        when = _parse_scw_time(created)
        if when is None:
            return "?"
        hours = (_dt.datetime.now(_dt.timezone.utc) - when).total_seconds() / 3600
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
                when = _parse_scw_time(server.get("creation_date"))
                if when is None:
                    # Age is the only thing --older-than-hours can judge on,
                    # so an instance with no readable date silently escapes it.
                    log.log.warning(
                        f"Cannot read the creation date of {server['id']} "
                        f"({server.get('creation_date')!r}); not considering "
                        f"it for --older-than-hours"
                    )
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
        spawn.add_argument(
            "--root-gb",
            dest="root_gb",
            type=int,
            default=None,
            help="Root volume size in GB. Default: the image's (~10 GB), "
            "too small for a profile build",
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
            help="Override the name; default pype-worker-<version>-<label>",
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
                "PYPE_SNAPSHOT_REGISTRY, with the workflow modules it "
                "carries, and point PYPE_MODULES at them in pype's config "
                "file. Run on a fresh coordinator.",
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
                    "Workflow version. Including it makes the saved bundle "
                    "immutable: a new version saves a new snapshot."
                ),
            )
            registry_parser.add_argument(
                "--modules-dir",
                default=None,
                help=(
                    "Modules to bundle, or where to restore them. Defaults to "
                    "PYPE_MODULES, or on restore the path recorded at save."
                ),
            )
            if verb == "save-registry":
                registry_parser.add_argument(
                    "--no-modules",
                    action="store_true",
                    help=(
                        "Save the registry alone; a fresh coordinator will "
                        "then need 'pype registry install'."
                    ),
                )
            else:
                registry_parser.add_argument(
                    "--force",
                    action="store_true",
                    help="Replace a non-empty modules directory",
                )
                registry_parser.add_argument(
                    "--print-modules-path",
                    action="store_true",
                    help=(
                        "Print the restored modules path on stdout, for "
                        "PYPE_MODULES=$(pype queues scaleway restore-registry "
                        "... --print-modules-path)"
                    ),
                )

        check_registry = actions.add_parser(
            "check-registry",
            help=(
                "Report registry entries whose snapshot is gone. Exits "
                "non-zero if a program is missing."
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
                "Merge the registry's sub-floor snapshots, recovering the "
                "minimum-snapshot-size waste. Run on the coordinator."
            ),
        )
        compact.add_argument(
            "--max-size-gb",
            type=float,
            default=1.0,
            help=(
                "Merge snapshots at or below this size; larger ones waste "
                "nothing and are left alone. Default: %(default)s"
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
            "--single",
            action="store_true",
            help=(
                "Merge the whole registry into one snapshot, whatever the "
                "sizes: every job then attaches one profile volume instead of "
                "one per program and reference file, at the cost of restoring "
                "all of it each time. Overrides --max-size-gb and "
                "--bin-size-gb. Run it again if more snapshots exist than one "
                "instance can attach at once."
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

        harvest = actions.add_parser(
            "harvest-results",
            help=(
                "Upload a run's declared final outputs to Object Storage. "
                "Safe to run on an unfinished run: it collects the finals of "
                "the steps that succeeded so far."
            ),
        )
        harvest.add_argument(
            "runtime_yaml",
            help="pipeline_runtime.yaml of the run to harvest",
        )
        harvest.add_argument(
            "--bucket",
            default=None,
            help="Destination bucket. Default: SCW_OBJECT_BUCKET",
        )
        harvest.add_argument(
            "--prefix",
            default=None,
            help=(
                "Key prefix inside the bucket. Default: the run name and the "
                "run fingerprint, so several runs share one bucket"
            ),
        )
        harvest.add_argument(
            "--force",
            action="store_true",
            help=(
                "Harvest a run whose coordinator is still up. A concurrent "
                "compaction can then delete a snapshot before this reaches "
                "it; the harvest fails partway and re-running it succeeds"
            ),
        )
        harvest.add_argument(
            "--purge",
            action="store_true",
            help=(
                "Delete this run's snapshots once every final output is "
                "confirmed present in the bucket. Refuses on an unfinished "
                "run, since a snapshot holds the intermediates a resume needs"
            ),
        )
        harvest.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would be uploaded, and to which keys, then stop",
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
                "step can legitimately run for hours; choose a larger value."
            ),
        )

        for kind in ("volume", "snapshot"):
            deleter = actions.add_parser(
                f"delete-{kind}", help=f"Delete {kind}s by id"
            )
            deleter.add_argument(
                "ids", nargs="+", help=f"{kind.capitalize()} ids to delete"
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
            # A label, not an id: the API then defaults the root to
            # sbs_volume on every type, so the saved image boots anywhere.
            image_id = image_label
            needs_init = True

        log.log.info(f"Creating {args.type} instance {args.name!r}")
        server = api.create_server(
            args.name,
            args.type,
            image_id,
            bootstrap_cloud_init(ssh_key, needs_init),
            args.root_gb,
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
        # The image sets PYPE_OVERLAY_MODE, PYPE_SINGULARITY_CACHE, PYPE_CONDA
        # and PYPE_DOCKER in /etc/profile.d/pype.sh, and links pype into
        # /usr/local/bin, so only what is specific to *this* operator is left to
        # set by hand.
        log.log.info(
            "On the instance, only the credentials are left to set: the "
            "SCW_* variables, and COMPUTE_BIO_TOKEN if you use the API. "
            "Everything else this image already sets (see "
            "/etc/profile.d/pype.sh); the snapshot registry defaults to %s."
            % ScalewayQueue._WORKER_SNAPSHOT_REGISTRY
        )
        log.log.info(
            f"Terminate with: pype queues scaleway terminate {server_id}"
        )
