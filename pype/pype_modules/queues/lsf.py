"""LSF queue implementation.

All LSF-specific logic is self-contained here.
All orchestration logic is in BaseQueue (queue_base.py).

Mirrors the structure of queue_slurm.py. Where LSF lacks a clean
equivalent of a SLURM command, the difference is noted inline.

Validated against: IBM Spectrum LSF Standard 10.1.0.14 (GEL "doublehelix").
Probe findings folded in:
  - `bjobs -o "... delimiter='|'"` is accepted (RC 0). Field order still
    needs one live job to confirm population of exit_code/exit_reason.
  - `-gpu num=N` IS supported on 10.1 (the `bsub -h gpu` probe gave a false
    negative due to -h argument handling, not lack of support).
  - `lshosts` has NO ngpus column on GEL; GPU capacity, where present, lives
    in the RESOURCES column or a site resource name. Config-gen treats GPUs
    as 0 unless a RESOURCES token is recognised.
  - Queue HOSTS: values can be hostgroups (trailing '/', e.g.
    'interactive_hosts/'); these are emitted as a comment, not expanded.
  - Queues carry a DEFAULT LIMITS > MEMLIMIT and MAXIMUM LIMITS > RUNLIMIT.
  - `bhpart -r` => "No host partition defined": fairshare is a no-op here.
  - User groups (bugroup) and app profiles (bapp, e.g. 'dragen_cpu') exist;
    schema exposes optional user_group / app_profile.
"""

import os
import re
import subprocess
from typing import Any, Dict, List, Optional, Tuple

import yaml

from pype.__config__ import (
    PYPE_MAX_JOBS_IN_QUEUE,
    PYPE_QUEUE_ACCOUNT,
    PYPE_QUEUE_PARTITION,
    PYPE_QUEUE_PARTITIONS_CONFIG,
    PYPE_QUEUE_POLL_INTERVAL,
)
from pype.exceptions import PypeError
from pype.utils.logs import PipelineLogDir, QueueLogDir
from pype.utils.queue_base import BaseQueue
from pype.utils.queue_commands import QueueCommandHandler
from pype.utils.queues import register  # noqa: F401 — queue module entry point
from pype.utils.queues import ResourceManager, yaml_dump
from pype.utils.resource_matcher import PartitionConfig, ResourceMatcher
from pype.utils.runtime import JobStatus

MAX_JOBS_IN_QUEUE = PYPE_MAX_JOBS_IN_QUEUE if PYPE_MAX_JOBS_IN_QUEUE else 100

USER = os.environ.get("USER", "unknown")

# LSF state table — short codes (bjobs STAT) and long names (bjobs -o stat / bhist).
# Value: (pype_status, default_reason)
#
# LSF has fewer distinct states than SLURM. The granularity that SLURM expresses
# via state codes (boot fail, node fail, deadline, ...) LSF expresses as a reason
# string on PEND/EXIT, so most nuance is recovered from the reason column, not here.
LSF_STATES: Dict[str, Tuple[str, Optional[str]]] = {
    "PEND": ("pending", None),
    "PROV": ("pending", "Provisioning"),
    "WAIT": ("pending", "Waiting (chunk job)"),
    "PSUSP": ("pending", "Suspended while pending"),
    "RUN": ("running", None),
    "USUSP": ("running", "Suspended by user"),
    "SSUSP": ("running", "Suspended by system"),
    "DONE": ("completed", None),
    "EXIT": ("failed", None),
    "UNKWN": ("unknown", "Lost contact with sbatchd"),
    "ZOMBI": ("failed", "Zombie"),
}


_RESOURCE_MATCHER: Optional["LsfResourceMatcher"] = None

# Queue name -> its real current host set, queried once at queue init.
# Used to tell a hand-trimmed 'nodes:' list (submit with -m) apart from the
# untouched auto-generated full list (no -m; -q already covers it).
_LIVE_NODES: Dict[str, set] = {}


# ===== Queue (partition) config auto-generation =====


def _bhosts_resource(host_line_kv: Dict[str, str], key: str) -> int:
    try:
        return int(float(host_line_kv.get(key, 0)))
    except ValueError, TypeError:
        return 0


# GPU resource tokens that may appear in the lshosts RESOURCES column on
# sites that expose GPUs as boolean/numeric resources rather than via a
# dedicated ngpus column. Extend per-site as needed. GEL doublehelix exposes
# none of these (CPU cluster + DRAGEN), so GPUs default to 0 there.
_GPU_RESOURCE_TOKENS = ("gpu", "ngpus", "ngpus_physical", "cuda")


def _gpus_from_resources(resources: str) -> int:
    """Best-effort GPU count from an lshosts RESOURCES string.

    Handles patterns like 'gpu' (boolean -> assume >=1) and 'ngpus=4'.
    Returns 0 when no GPU token is present (the common case on CPU clusters).
    """
    if not resources or resources in ("-", "()"):
        return 0
    low = resources.lower()
    # Numeric form: ngpus=4 / gpu=2
    m = re.search(r"(?:ngpus(?:_physical)?|gpu)=(\d+)", low)
    if m:
        return int(m.group(1))
    # Boolean presence of any GPU token -> at least one
    if any(tok in low for tok in _GPU_RESOURCE_TOKENS):
        return 1
    return 0


def _query_live_partition_data() -> Optional[Dict[str, Any]]:
    """Query bqueues + lshosts, derive per-queue limits and real host sets.

    LSF model (vs SLURM): queues and hosts are decoupled. A queue's HOSTS:
    line (from `bqueues -l`) may name individual hosts, the word 'all', or a
    HOSTGROUP (trailing '/', e.g. 'interactive_hosts/'). Hostgroups are
    expanded via `bmgroup`; unresolvable ones are recorded verbatim as a
    comment for the user to resolve.

    Per-host resources come from `lshosts -w`: ncpus, maxmem. GEL's lshosts
    has NO ngpus column, so GPU capacity is inferred from the RESOURCES column
    via _gpus_from_resources (yields 0 on CPU-only clusters).

    Per-queue ceilings (RUNLIMIT, MEMLIMIT) come from `bqueues -l <q>`.

    Returns None on query failure, else a dict with keys "config" (the
    per-queue limits dict, same shape written to lsf_queues.yaml) and
    "comments" (queue -> raw pre-expansion HOSTS: string, for the yaml
    header). Used both to write the auto-generated yaml and, independently,
    to build a live reference of each queue's real current host set (for
    detecting a hand-trimmed 'nodes:' list at submission time).
    """
    try:
        queues_raw = subprocess.check_output(
            ["bqueues", "-w"],
            text=True,
            timeout=15,
            stderr=subprocess.DEVNULL,
        )
        # lshosts: static host resources. -w = wide, no truncation.
        hosts_raw = subprocess.check_output(
            ["lshosts", "-w"],
            text=True,
            timeout=15,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.SubprocessError, FileNotFoundError:
        return None

    # Parse lshosts. Confirmed GEL header:
    #   HOST_NAME type model cpuf ncpus maxmem maxswp server RESOURCES
    host_limits: Dict[str, Dict] = {}
    lines = hosts_raw.strip().splitlines()
    if not lines:
        return None
    header = lines[0].split()

    def col(name: str) -> Optional[int]:
        try:
            return header.index(name)
        except ValueError:
            return None

    i_host = col("HOST_NAME")
    i_cpus = col("ncpus")
    i_mem = col("maxmem")  # e.g. "92.7G"
    i_ngpus = col("ngpus")  # absent on GEL -> None
    i_res = col("RESOURCES")

    for line in lines[1:]:
        parts = line.split()
        if i_host is None or len(parts) <= i_host:
            continue
        name = parts[i_host]
        cpus = 0
        mem_gb = 0
        gpus = 0
        if i_cpus is not None and len(parts) > i_cpus:
            try:
                cpus = int(parts[i_cpus])
            except ValueError:
                cpus = 0
        if i_mem is not None and len(parts) > i_mem:
            mem_gb = _parse_lsf_mem_to_gb(parts[i_mem])
        # GPU detection: prefer a real ngpus column, else sniff RESOURCES.
        if i_ngpus is not None and len(parts) > i_ngpus:
            try:
                gpus = int(parts[i_ngpus])
            except ValueError:
                gpus = 0
        elif i_res is not None and len(parts) > i_res:
            # RESOURCES may contain spaces inside (); rejoin the tail.
            gpus = _gpus_from_resources(" ".join(parts[i_res:]))
        host_limits[name] = {"cpus": cpus, "mem_gb": mem_gb, "gpus": gpus}

    if not host_limits:
        return None

    # Cluster-wide maxima as a safe-but-loose ceiling. Per-queue host subsets
    # would tighten this; see HOSTS: comment emitted per queue below.
    cluster_max_cpus = max((h["cpus"] for h in host_limits.values()), default=0)
    cluster_max_mem = max(
        (h["mem_gb"] for h in host_limits.values()), default=0
    )
    cluster_max_gpus = max((h["gpus"] for h in host_limits.values()), default=0)
    all_hosts = sorted(host_limits.keys())

    # Parse bqueues for queue names; pull limits per queue from bqueues -l.
    config: Dict[str, Any] = {}
    comments: Dict[str, str] = {}  # queue -> HOSTS: raw, for the file header
    qlines = queues_raw.strip().splitlines()
    if not qlines:
        return None
    qheader = qlines[0].split()
    try:
        i_qname = qheader.index("QUEUE_NAME")
    except ValueError:
        i_qname = 0

    for line in qlines[1:]:
        parts = line.split()
        if len(parts) <= i_qname:
            continue
        qname = parts[i_qname]
        details = _queue_details(qname)
        run_limit = details.get("runlimit")
        mem_ceiling = details.get("memlimit_gb")
        hosts_raw_str = details.get("hosts", "")

        # Resolve the queue's real host subset. Expand hostgroups via bmgroup;
        # fall back to the cluster-wide list for 'all' or on expansion failure.
        queue_hosts = (
            _expand_hostgroup(hosts_raw_str) if hosts_raw_str else None
        )
        # Keep only hosts we have lshosts data for (drops stale/unknown names).
        queue_hosts = [h for h in (queue_hosts or []) if h in host_limits]
        if queue_hosts:
            nodes = sorted(set(queue_hosts))
            q_cpus = max(host_limits[h]["cpus"] for h in nodes)
            q_mem = max(host_limits[h]["mem_gb"] for h in nodes)
            q_gpus = max(host_limits[h]["gpus"] for h in nodes)
        else:
            # Couldn't resolve subset -> cluster-wide ceilings (loose).
            nodes = all_hosts
            q_cpus, q_mem, q_gpus = (
                cluster_max_cpus,
                cluster_max_mem,
                cluster_max_gpus,
            )

        # If the queue's MEMLIMIT is tighter than the host ceiling, honour it.
        max_mem = q_mem
        if mem_ceiling and 0 < mem_ceiling < max_mem:
            max_mem = mem_ceiling

        notes = (
            "Auto-generated. 'nodes' is the expanded queue host set. Set "
            "'accounts' to a valid LSF project (run `bugroup` to list them) "
            "- REQUIRED here, jobs without -P are rejected. Set "
            "lsf.user_group/app_profile only if your site also requires them."
        )
        if "gpu" in qname.lower():
            notes += (
                " GPU count cannot be reliably auto-detected on this site - "
                "verify 'max_gpus_per_node' manually."
            )

        config[qname] = {
            "nodes": nodes,
            "max_cpus_per_node": q_cpus,
            "max_gpus_per_node": q_gpus,
            "max_mem_gb_per_node": round(max_mem, 1),
            "max_time": run_limit or "30-00:00:00",
            "accounts": [],  # LSF projects (-P). REQUIRED if require_project=true.
            "lsf": {
                "require_project": True,  # GEL enforces -P; jobs without it bounce
                "user_group": None,  # bsub -G  (GEL: same names as projects)
                "app_profile": None,  # bsub -app (GEL has 'dragen_cpu')
            },
            "notes": notes,
        }
        if hosts_raw_str:
            comments[qname] = hosts_raw_str

    if not config:
        return None

    return {"config": config, "comments": comments}


def _generate_partition_config(log_dir: str) -> Optional[str]:
    """Query live cluster state and write it out as lsf_queues.yaml.

    Thin wrapper around _query_live_partition_data() - see that function for
    what's queried and how. This just handles the yaml serialisation.
    """
    live = _query_live_partition_data()
    if live is None:
        return None
    return _write_partition_yaml(log_dir, live)


def _write_partition_yaml(log_dir: str, live: Dict[str, Any]) -> str:
    """Serialise a _query_live_partition_data() result to lsf_queues.yaml."""
    config = live["config"]
    comments = live["comments"]

    out_path = os.path.join(log_dir, "lsf_queues.yaml")
    header_lines = [
        "# Auto-generated LSF queue config (IBM Spectrum LSF).",
        "# 'nodes:' is the queue's real host set, expanded from its HOSTS: value",
        "# via `bmgroup` where that value is a hostgroup (trailing '/'). Ceilings",
        "# (max_cpus/mem/gpus_per_node) are the max over that host set. If a queue",
        "# fell back to the cluster-wide host list, its HOSTS: value is shown below",
        "# and you should trim 'nodes:' by hand.",
        "# GPUs default to 0 unless detected in lshosts RESOURCES (GEL has none).",
        "# Add 'accounts: [proj1, ...]' for LSF projects (-P). Set",
        "# lsf.user_group (-G) and lsf.app_profile (-app) only if required.",
        f"# To reuse: export PYPE_QUEUE_PARTITIONS_CONFIG={out_path}",
        "#",
        "# Per-queue HOSTS: (from `bqueues -l`, pre-expansion):",
    ]
    for q, h in comments.items():
        header_lines.append(f"#   {q}: {h}")
    header_txt = "\n".join(header_lines) + "\n\n"

    with open(out_path, "w") as f:
        f.write(header_txt)
        yaml.dump(config, f, default_flow_style=False, sort_keys=False)
    return out_path


def _queue_details(qname: str) -> Dict[str, Any]:
    """Pull RUNLIMIT, MEMLIMIT and HOSTS from `bqueues -l <q>`.

    Confirmed GEL layout (only DEFAULT LIMITS carries a MEMLIMIT):
        DEFAULT LIMITS:
          MEMLIMIT
           244.1 G
        MAXIMUM LIMITS: RUNLIMIT
          20160.0 min
        HOSTS:  interactive_hosts/

    Confirmed DKFZ layout (both sections carry a MEMLIMIT - DEFAULT LIMITS
    is only the value silently applied when a job omits -M, MAXIMUM LIMITS
    is the real hard cap and is always the larger of the two):
        DEFAULT LIMITS:
         MEMLIMIT
             10 G

        MAXIMUM LIMITS: RUNLIMIT
         10.0 min

         MEMLIMIT
            200 G

    Returns {} on failure; individual keys may be missing.
    """
    out: Dict[str, Any] = {}
    try:
        raw = subprocess.check_output(
            ["bqueues", "-l", qname],
            text=True,
            timeout=10,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.SubprocessError, FileNotFoundError:
        return out

    # RUNLIMIT: "<n> min" possibly on the line after the RUNLIMIT label.
    m = re.search(r"RUNLIMIT\s*\n?\s*([\d.]+)\s*min", raw)
    if m:
        minutes = int(float(m.group(1)))
        days, rem = divmod(minutes, 1440)
        hours, mins = divmod(rem, 60)
        out["runlimit"] = f"{days}-{hours:02d}:{mins:02d}:00"

    # MEMLIMIT: "<n> [KMGT]" possibly on the line after the MEMLIMIT label.
    # Some sites (e.g. DKFZ) print it twice - once under DEFAULT LIMITS
    # (only applied when a job omits -M, which pype jobs never do) and once
    # under MAXIMUM LIMITS (the real hard cap). Take the largest value seen
    # so the soft default never masks the true ceiling.
    mem_matches = re.findall(r"MEMLIMIT\s*\n?\s*([\d.]+)\s*([KMGT])", raw)
    if mem_matches:
        out["memlimit_gb"] = max(
            _parse_lsf_mem_to_gb(num + unit) for num, unit in mem_matches
        )

    # HOSTS: rest of the line; may be hosts, 'all', or 'group/'.
    hm = re.search(r"HOSTS:\s*(.+)", raw)
    if hm:
        out["hosts"] = hm.group(1).strip()

    return out


def _expand_hostgroup(token: str) -> Optional[List[str]]:
    """Expand an LSF HOSTS token into concrete host names.

    Handles the forms seen on GEL doublehelix and DKFZ:
      - 'all'               -> None (caller uses cluster-wide list)
      - 'groupname/'        -> bmgroup expansion (slash = hostgroup)
      - 'groupname/+9'      -> bmgroup expansion; '+9' is a per-queue
                                job-slot count on the group, not part of
                                its name, and is discarded (DKFZ)
      - 'hostA hostB ...'   -> the literal hosts, returned as-is
      - 'hostA+2 ...'       -> the '+N' job-slot suffix is stripped

    Returns a list of host names, or None when expansion isn't possible
    (e.g. 'all', or bmgroup unavailable) so the caller falls back to the
    cluster-wide host set.
    """
    token = token.strip()
    if not token or token.lower() == "all":
        return None

    names: List[str] = []
    for piece in token.split():
        piece = piece.strip()
        if not piece:
            continue
        if "/" in piece:
            # Hostgroup: everything before the slash is the group name; a
            # trailing '+N' after the slash (if present) is a job-slot
            # count, not part of the name. Expand via bmgroup.
            group = piece.split("/", 1)[0]
            expanded = _bmgroup_members(group)
            if expanded:
                names.extend(expanded)
            # If bmgroup fails, skip silently; caller falls back if names empty.
        else:
            # Literal host, possibly with a '+N' slot suffix.
            names.append(piece.split("+", 1)[0])

    return names or None


def _bmgroup_members(group: str) -> List[str]:
    """Return the host members of an LSF hostgroup via `bmgroup <group>`.

    bmgroup output: 'GROUP_NAME  HOSTS' with hosts space-separated on the
    same line, e.g.:
        interactive_hosts  hpc-...-worker-def-040e8bc1 hpc-...-0b1e9a26 ...
    Nested groups (trailing '/') are expanded one level recursively.
    """
    try:
        raw = subprocess.check_output(
            ["bmgroup", group],
            text=True,
            timeout=10,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.SubprocessError, FileNotFoundError:
        return []

    members: List[str] = []
    for line in raw.strip().splitlines():
        parts = line.split()
        if not parts or parts[0] == "GROUP_NAME":
            continue
        # First token is the group name; the rest are hosts (or nested groups).
        for host in parts[1:]:
            host = host.split("+", 1)[0]  # strip slot suffix
            if host.endswith("/"):
                members.extend(_bmgroup_members(host.rstrip("/")))
            elif host.lower() != "all":
                members.append(host)
    return members


def _parse_lsf_mem_to_gb(val: str) -> float:
    """Convert LSF memory strings like '256G', '92.7G', '257870M' to GB (float).

    Kept as float so fractional host memory (92.7G) survives; callers round
    for display. Returns 0.0 on parse failure.
    """
    if not val:
        return 0.0
    m = re.match(r"([\d.]+)\s*([KMGTP]?)", str(val).strip(), re.IGNORECASE)
    if not m:
        return 0.0
    num = float(m.group(1))
    unit = m.group(2).upper()
    factor = {
        "K": 1 / 1024 / 1024,
        "M": 1 / 1024,
        "G": 1.0,
        "T": 1024.0,
        "P": 1024.0 * 1024,
        "": 1.0,
    }
    return num * factor.get(unit, 1.0)


# ===== Resource management =====


class LsfResourceMatcher(ResourceMatcher):
    """ResourceMatcher for LSF queues — capacity/fit-based selection only.

    LSF fairshare is intentionally NOT wired in. It keys on host partitions
    rather than queues/projects, so it doesn't map cleanly onto the queue
    selection done here (and on sites without host-partition fairshare it is a
    pure no-op). Queue selection is therefore driven entirely by fit + capacity
    via the base `_score_partition` (which returns 0.0).

    The `accounts` list is reused to mean LSF projects for the -P flag; see
    `get_best_account`. It does not influence scoring.

    `username` is accepted for signature parity with SlurmResourceMatcher and
    possible future use, but is currently unused.
    """

    def __init__(self, config, default_partition=None, username=None):
        super().__init__(config, default_partition)
        self.username = username

    def get_best_account(self, partition_name: str) -> Optional[str]:
        """Return the first configured project for this queue (LSF -P), or None.

        LSF has no fairshare-by-project query, so unlike SLURM we can't rank
        projects by score. We return the first configured project.
        """
        limits = self.config.get(partition_name)
        if not limits or not limits.accounts:
            return None
        return limits.accounts[0]


class LsfQuotaManager(ResourceManager):
    """Enforce a maximum number of concurrent jobs in the LSF queue."""

    def __init__(self, max_jobs: int, username: str):
        self.max_jobs = max_jobs
        self.username = username

    def get_current_queue_count(self) -> int:
        try:
            # bjobs default shows PEND+RUN for the user. -u <user>, no header.
            result = subprocess.run(
                ["bjobs", "-u", self.username, "-noheader", "-o", "jobid"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            # "No unfinished job found" goes to stderr; stdout is empty then.
            return len([l for l in result.stdout.split("\n") if l.strip()])
        except subprocess.TimeoutExpired, FileNotFoundError:
            return self.max_jobs  # fail-safe: assume at quota

    def can_allocate(self, job_count: int = 1) -> bool:
        return (self.max_jobs - self.get_current_queue_count()) >= job_count

    def allocate(self, *args, **kwargs) -> None:
        pass

    def release(self, *args, **kwargs) -> None:
        pass

    def get_stats(self) -> Dict[str, Any]:
        current = self.get_current_queue_count()
        return {
            "current_jobs": current,
            "max_jobs": self.max_jobs,
            "available_slots": self.max_jobs - current,
            "pct_full": (
                100.0 * current / self.max_jobs if self.max_jobs > 0 else 0
            ),
        }


def get_resource_matcher(
    default_partition: Optional[str] = None,
) -> LsfResourceMatcher:
    """Return (lazily initialised) global LsfResourceMatcher."""
    global _RESOURCE_MATCHER
    if _RESOURCE_MATCHER is None:
        config = PartitionConfig.from_file(PYPE_QUEUE_PARTITIONS_CONFIG)
        _RESOURCE_MATCHER = LsfResourceMatcher(
            config,
            default_partition=default_partition,
            username=USER,
        )
    return _RESOURCE_MATCHER


# ===== LSF command handler =====


class LsfCommandHandler(QueueCommandHandler):
    """LSF-specific queue operations: submit, status, cancel."""

    JOB_ID_ENV_VARS = ("LSB_JOBID",)

    def __init__(
        self,
        username: str,
        account: Optional[str] = None,
        partition: Optional[str] = None,
        max_jobs: int = 100,
        log: Any = None,
    ):
        self.username = username
        self.account = account  # LSF project (-P)
        self.partition = partition  # LSF queue (-q)
        self.quota_mgr = LsfQuotaManager(max_jobs, username)
        self.log = log

    def submit_job(
        self,
        command: str,
        requirements: Dict[str, Any],
        run_id: Optional[str] = None,
        queue_deps: Optional[List[str]] = None,
    ) -> Optional[str]:
        requirements = dict(requirements)
        if "name" not in requirements:
            requirements["name"] = run_id or "job"
        bsub_cmd, script = self._build_bsub_command(
            command, requirements, queue_deps
        )
        return self._submit_to_lsf(bsub_cmd, script)

    def check_job_status(self, queue_id: str) -> Tuple[str, Optional[str]]:
        return self.get_all_job_states([queue_id]).get(
            queue_id, ("unknown", None)
        )

    def get_all_job_states(
        self, queue_ids: List[str]
    ) -> Dict[str, Tuple[str, Optional[str]]]:
        """Query all tracked jobs.

        bjobs -a shows active + recently-finished jobs (the live + short-term
        historic layer). Jobs that have aged out of bjobs memory are recovered
        from bhist (durable history). bjobs takes priority where both have data.

        Only jobs whose IDs appear in queue_ids are returned.
        """
        if not queue_ids:
            return {}

        tracked = set(queue_ids)
        states: Dict[str, Tuple[str, Optional[str]]] = {}

        # 1. bjobs -a — active + recently completed, with exit code and reason.
        try:
            result = subprocess.run(
                [
                    "bjobs",
                    "-a",
                    "-noheader",
                    "-o",
                    "jobid stat exit_code exit_reason pend_reason delimiter='|'",
                ]
                + queue_ids,
                capture_output=True,
                text=True,
                timeout=15,
            )
            for line in result.stdout.strip().splitlines():
                parts = line.split("|")
                if len(parts) < 2:
                    continue
                job_id = parts[0].strip()
                if job_id not in tracked:
                    continue
                raw_state = parts[1].strip()
                exit_code = parts[2].strip() if len(parts) > 2 else "-"
                exit_reason = parts[3].strip() if len(parts) > 3 else "-"
                pend_reason = parts[4].strip() if len(parts) > 4 else "-"

                pype_status, default_reason = LSF_STATES.get(
                    raw_state, ("unknown", raw_state)
                )

                reason = default_reason
                if pype_status == "pending" and pend_reason not in ("-", ""):
                    reason = pend_reason
                elif pype_status == "failed":
                    if exit_reason not in ("-", ""):
                        reason = exit_reason
                    elif exit_code not in ("-", "", "0"):
                        reason = f"Exit code: {exit_code}"

                states[job_id] = (pype_status, reason)
        except (subprocess.TimeoutExpired, FileNotFoundError) as e:
            self.log.log.warning(f"bjobs query failed: {e}")

        # 2. bhist — durable history fallback for IDs bjobs no longer knows.
        missing = [j for j in queue_ids if j not in states]
        if missing:
            for job_id in missing:
                state = self._bhist_state(job_id)
                if state:
                    states[job_id] = state

        return states

    def _bhist_state(self, job_id: str) -> Optional[Tuple[str, Optional[str]]]:
        """Resolve a single job's terminal state from bhist -l."""
        try:
            raw = subprocess.run(
                ["bhist", "-l", job_id],
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout
        except subprocess.TimeoutExpired, FileNotFoundError:
            return None
        if not raw.strip():
            return None
        # bhist phrasing: "Done successfully", "Completed <exit>", "Exited with exit code N"
        if "Done successfully" in raw:
            return ("completed", None)
        m = re.search(r"Exited with exit code (\d+)", raw)
        if m:
            return ("failed", f"Exit code: {m.group(1)}")
        if "Exited" in raw:
            return ("failed", None)
        if re.search(r"\bDone\b", raw):
            return ("completed", None)
        return ("unknown", None)

    def _cancel_job_impl(self, queue_id: str) -> bool:
        try:
            result = subprocess.run(
                ["bkill", queue_id],
                capture_output=True,
                timeout=5,
            )
            return result.returncode == 0
        except subprocess.TimeoutExpired, FileNotFoundError:
            return False

    def cancel_jobs(self, queue_ids: List[str]) -> bool:
        if not queue_ids:
            return True
        try:
            result = subprocess.run(
                ["bkill"] + queue_ids,
                capture_output=True,
                timeout=5,
            )
            return result.returncode == 0
        except subprocess.TimeoutExpired, FileNotFoundError:
            return False

    def get_queue_load(self) -> int:
        return self.quota_mgr.get_current_queue_count()

    # ===== Private helpers =====

    def _build_bsub_command(
        self,
        command: str,
        requirements: Dict[str, Any],
        queue_deps: Optional[List[str]] = None,
    ) -> Tuple[List[str], str]:
        resource_matcher = get_resource_matcher(self.partition)
        if self.partition:
            selected_partition = self.partition
            adjusted = resource_matcher.validate_for_partition(
                self.partition, requirements
            )
        else:
            selected_partition, adjusted = resource_matcher.select_partition(
                requirements
            )
            if selected_partition:
                adjusted = resource_matcher.validate_for_partition(
                    selected_partition, adjusted
                )

        gpu_requested = int(adjusted.get("gpu", 0))
        if gpu_requested > 0 and selected_partition:
            partition_limits = resource_matcher.config.get(selected_partition)
            if partition_limits and partition_limits.max_gpus == 0:
                raise RuntimeError(
                    f"GPU job requires {gpu_requested} GPU(s) but queue "
                    f"'{selected_partition}' has no GPUs. Check PYPE_QUEUE_PARTITIONS_CONFIG."
                )

        args = ["bsub", "-J", adjusted.get("name", "job")[:50]]

        # Build a single combined -R resource requirement string. LSF ANDs
        # multiple -R flags, but one string is clearer and matches the common
        # idiom (cf. gwf's LSF backend):
        #   select[mem>N]   -> only hosts that HAVE at least N MB free
        #   rusage[mem=N]   -> reserve N MB (total job memory) for the scheduler
        #   span[hosts=1]   -> keep all slots on one host (single-node)
        select_clauses: List[str] = []
        rusage_clauses: List[str] = []
        span_clauses: List[str] = []

        ncpu = int(adjusted.get("ncpu", 0)) if "ncpu" in adjusted else 0
        if ncpu > 0:
            args.extend(["-n", str(ncpu)])
            span_clauses.append("hosts=1")

        if "mem" in adjusted:
            mem_mb = self._mem_to_mb(adjusted["mem"])
            if mem_mb:
                # `mem` is total job memory (matches SLURM --mem semantics,
                # see _mem_to_mb), not per-core. Some LSF sites (confirmed at
                # DKFZ via bhist: "memory/swap limit enforced per-job/per-host")
                # enforce MEMLIMIT from rusage[mem=], not from -M - dividing
                # this by ncpu silently halved (or worse) the real cap for any
                # multi-slot job, so select/rusage must carry the full total,
                # same as -M.
                args.extend(["-M", str(mem_mb)])
                select_clauses.append(f"mem>{mem_mb}")
                rusage_clauses.append(f"mem={mem_mb}")

        if "time" in adjusted:
            args.extend(["-W", self._format_time(adjusted["time"])])

        # LSF-specific settings live in the queue config's 'lsf:' block, which
        # the (queue-agnostic) ResourceMatcher carries verbatim in limits.extra.
        # We read it here, at the LSF layer, because knowledge of LSF-specific
        # key names belongs in the LSF backend — not in the shared matcher.
        # Looked up here (before the GPU block) so gpu_mode/gpu_job_exclusive
        # below can use it.
        limits = resource_matcher.config.get(selected_partition)
        lsf_opts = limits.extra.get("lsf", {}) if limits else {}

        if gpu_requested > 0:
            # Modern LSF (10.1+) GPU syntax. Older sites may need -R "rusage[ngpus_physical=N]".
            #
            # j_exclusive=yes reserves the allocated GPU(s) for this job alone,
            # so no other job can share the device. Scoped to the GPU resource
            # only — it does NOT reserve the whole host (that's -x, separate,
            # below); other jobs can still land on the same node and use other
            # GPUs or CPU-only resources. Default on: sharing a GPU device
            # across jobs silently starves both of memory (observed as a CUDA
            # OOM in one of them well below its actual usage).
            #
            # NOTE: "mode=exclusive_process" was tried first and rejected by
            # bsub ("not an allowed submission option") on at least one site
            # even though num=N alone and j_exclusive=yes are both accepted —
            # -gpu sub-option support is inconsistent across LSF
            # versions/configs, so stick to j_exclusive=yes only, and let a
            # site override the whole suffix (or disable it) via the queue
            # config's 'lsf:' block: 'gpu_exclusive: false' to turn it off, or
            # 'gpu_exclusive_opts: "<custom suffix>"' to use different syntax.
            gpu_spec = f"num={gpu_requested}"
            if lsf_opts.get("gpu_exclusive", True):
                gpu_spec += ":" + lsf_opts.get(
                    "gpu_exclusive_opts", "j_exclusive=yes"
                )
            args.extend(["-gpu", gpu_spec])

        # Assemble the -R string from whatever clauses apply.
        r_parts: List[str] = []
        if select_clauses:
            r_parts.append("select[" + " ".join(select_clauses) + "]")
        if rusage_clauses:
            r_parts.append("rusage[" + " ".join(rusage_clauses) + "]")
        if span_clauses:
            r_parts.append("span[" + " ".join(span_clauses) + "]")
        if r_parts:
            args.extend(["-R", " ".join(r_parts)])

        if adjusted.get("type") == "exclusive":
            args.append("-x")

        if queue_deps:
            dep_expr = " && ".join(f"done({d})" for d in queue_deps)
            args.extend(["-w", dep_expr])

        project = self.account or resource_matcher.get_best_account(
            selected_partition
        )
        if project:
            args.extend(["-P", project])
        elif lsf_opts.get("require_project"):
            # Many LSF sites (e.g. GEL doublehelix) reject jobs submitted
            # without -P. Fail at build time with an actionable message rather
            # than letting LSF bounce the job with "<x> is not a valid project".
            raise RuntimeError(
                f"Queue '{selected_partition}' requires an LSF project (-P) "
                f"but none is configured. Set PYPE_QUEUE_ACCOUNT, or add "
                f"'accounts: [<project>]' to this queue in "
                f"PYPE_QUEUE_PARTITIONS_CONFIG. Valid projects: run `bugroup -w`."
            )

        if selected_partition:
            args.extend(["-q", selected_partition])

        # If 'nodes:' was hand-trimmed below the queue's real current host
        # set (queried once at queue init, see _LIVE_NODES), restrict the
        # job to just those hosts. An untouched/full list is left alone -
        # it's redundant with -q and we don't want to freeze in a snapshot
        # that could go stale relative to the live cluster.
        if selected_partition and limits and limits.nodes:
            live = _LIVE_NODES.get(selected_partition)
            if live is not None and set(limits.nodes) != live:
                args.extend(["-m", " ".join(limits.nodes)])

        # Optional LSF-specific organizational levels, emitted only when the
        # queue config sets them. -G (user group) and -app (application profile)
        # have no SLURM analogue and are left unset unless a site requires them.
        user_group = lsf_opts.get("user_group")
        if user_group:
            args.extend(["-G", user_group])
        app_profile = lsf_opts.get("app_profile")
        if app_profile:
            args.extend(["-app", app_profile])

        # Stdout/stderr handling.
        #
        # LSF (like PBS/Torque) spools the job's stdout/stderr on the execution
        # host and only copies them to the -o/-e paths when the job FINISHES.
        # The framework reads these files mid-run (to stream to the web client),
        # so we cannot rely on -o/-e for the real output.
        #
        # Bypass: redirect the shell's own fd 1/2 to the predictable shared-FS
        # paths with `exec 1>`/`exec 2>` at the top of the script. Every command
        # that follows inherits those descriptors, so output is written live as
        # the job runs. This works for any command shape — single process,
        # pipelines (Dorado | minimap2 | samtools), multi-line, etc. — because
        # we do NOT exec the command itself (which would break pipelines, as
        # exec only replaces the shell with the first process).
        #
        # -o/-e are kept but pointed at .lsf sidecars in the same predictable
        # path; they capture only LSF's accounting banner (resource usage,
        # completion status) — useful for debugging, never the program output.
        #
        # NOTE: the redirect targets MUST be on the shared filesystem visible to
        # the execution host (the log dir), never node-local /tmp.
        wrapped = command
        log_dir = LsfCommandHandler.extract_log_path(command)
        if log_dir:
            qlog = QueueLogDir(log_dir)
            # Banner sidecars — same predictable path, .lsf suffix, no collision
            # with the real stdout/stderr the framework reads. -oo/-eo (overwrite)
            # rather than -o/-e (append) so reruns get a clean banner file.
            args.extend(["-oo", qlog.stdout + ".lsf"])
            args.extend(["-eo", qlog.stderr + ".lsf"])
            # Redirect fd 1/2 for the whole script; inherited by all commands.
            wrapped = (
                "#!/bin/bash\n"
                f"exec 1>{qlog.stdout}\n"
                f"exec 2>{qlog.stderr}\n"
                f"{command}\n"
            )

        # bsub reads a multi-line job script from STDIN when no command is given
        # on the argv. We return the script separately so _submit_to_lsf can feed
        # it via stdin; a trailing-arg command would not honour the shebang/exec.
        return args, wrapped

    def _submit_to_lsf(
        self, bsub_cmd: List[str], script: str = ""
    ) -> Optional[str]:
        try:
            result = subprocess.run(
                bsub_cmd,
                input=script if script else None,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode != 0:
                self.log.log.warning(
                    f"bsub rejected the job (exit {result.returncode}): "
                    f"{' '.join(bsub_cmd)}\nstderr: {result.stderr.strip()}"
                )
                return None
            # "Job <12345> is submitted to queue <normal>."
            m = re.search(r"Job <(\d+)>", result.stdout)
            return m.group(1) if m else None
        except (subprocess.TimeoutExpired, FileNotFoundError) as e:
            self.log.log.warning(f"bsub submission error: {e}")
            return None

    def _mem_to_mb(self, mem: Any) -> int:
        """Normalise a SLURM-style mem value to MB for LSF.

        Accepts ints (assumed MB, matching SLURM --mem default) or strings with
        optional K/M/G/T suffix.
        """
        if isinstance(mem, (int, float)):
            return int(mem)
        s = str(mem).strip()
        m = re.match(r"([\d.]+)\s*([KMGT]?)", s, re.IGNORECASE)
        if not m:
            return 0
        num = float(m.group(1))
        unit = m.group(2).upper()
        factor = {"K": 1 / 1024, "M": 1, "G": 1024, "T": 1024 * 1024, "": 1}
        return int(num * factor.get(unit, 1))

    def _format_time(self, time_str: str) -> str:
        """LSF -W takes [hours:]minutes. Convert SLURM-style D-HH:MM:SS or HH:MM:SS.

        SLURM accepts several formats; here we map the common ones to LSF's
        HH:MM. Seconds are dropped (LSF -W has minute granularity).
        """
        if not time_str:
            return "1:00"  # 1 hour default
        s = time_str.strip()
        days = 0
        if "-" in s:
            d, s = s.split("-", 1)
            try:
                days = int(d)
            except ValueError:
                days = 0
        parts = s.split(":")
        try:
            nums = [int(p) for p in parts]
        except ValueError:
            return "1:00"
        # Normalise to (hours, minutes)
        if len(nums) == 3:  # HH:MM:SS
            hours, minutes = nums[0], nums[1]
        elif len(nums) == 2:  # HH:MM  (SLURM) or MM:SS — assume HH:MM
            hours, minutes = nums[0], nums[1]
        elif len(nums) == 1:  # minutes
            hours, minutes = 0, nums[0]
        else:
            hours, minutes = 1, 0
        hours += days * 24
        return f"{hours}:{minutes:02d}"


# ===== Queue orchestrator =====


class LsfQueue(BaseQueue):
    """LSF queue: quota-managed submission, bulk status polling."""

    def __init__(self, log: Any):
        root_dir = os.path.dirname(log.__path__)
        runtime_file = PipelineLogDir(root_dir).runtime_yaml
        handler = LsfCommandHandler(
            username=USER,
            account=PYPE_QUEUE_ACCOUNT,
            partition=PYPE_QUEUE_PARTITION,
            max_jobs=MAX_JOBS_IN_QUEUE,
            log=log,
        )
        super().__init__(
            log,
            runtime_file,
            handler=handler,
            poll_interval=PYPE_QUEUE_POLL_INTERVAL,
        )

    def _initialize_queue(self) -> None:
        self.log.log.info(f"Max jobs in queue: {PYPE_MAX_JOBS_IN_QUEUE}")
        self.log.log.info(f"LSF User: {USER}")
        self.log.log.info(f"LSF Project: {PYPE_QUEUE_ACCOUNT}")
        self.log.log.info(f"LSF Queue: {PYPE_QUEUE_PARTITION}")
        self._save_queue_config_to_metadata(
            {
                "username": USER,
                "account": PYPE_QUEUE_ACCOUNT,
                "partition": PYPE_QUEUE_PARTITION,
                "max_jobs": PYPE_MAX_JOBS_IN_QUEUE,
            }
        )
        global _RESOURCE_MATCHER, _LIVE_NODES
        config = None
        live = None
        if PYPE_QUEUE_PARTITIONS_CONFIG:
            loaded = PartitionConfig.from_file(PYPE_QUEUE_PARTITIONS_CONFIG)
            if not loaded.is_empty():
                config = loaded
            else:
                self.log.log.warning(
                    f"Queue config unreadable or empty: {PYPE_QUEUE_PARTITIONS_CONFIG}"
                    " — falling back to auto-generation"
                )
        if config is None:
            log_dir = os.path.dirname(self.runtime_file)
            try:
                live = _query_live_partition_data()
            except Exception as e:
                self.log.log.warning(
                    f"Failed to query live LSF partition data: {e}"
                )
                live = None
            if live:
                try:
                    generated = _write_partition_yaml(log_dir, live)
                    config = PartitionConfig.from_file(generated)
                    self.log.log.info(
                        f"Auto-generated queue config: {generated}"
                    )
                    if not PYPE_QUEUE_PARTITIONS_CONFIG:
                        self.log.log.info(
                            f"Review it, then: export PYPE_QUEUE_PARTITIONS_CONFIG={generated}"
                        )
                except Exception as e:
                    self.log.log.warning(
                        f"Failed to write auto-generated queue config: {e}"
                    )
        if config is not None:
            _RESOURCE_MATCHER = LsfResourceMatcher(
                config,
                default_partition=PYPE_QUEUE_PARTITION,
                username=USER,
            )

        # Live host-set reference for -m trim-detection (see _LIVE_NODES).
        # Reuse the query above when we just auto-generated; otherwise (a
        # static PYPE_QUEUE_PARTITIONS_CONFIG was loaded) query once here.
        if live is None:
            try:
                live = _query_live_partition_data()
            except Exception as e:
                self.log.log.warning(
                    f"Failed to query live LSF partition data: {e}"
                )
                live = None
        _LIVE_NODES = (
            {
                qname: set(qcfg.get("nodes", []))
                for qname, qcfg in live["config"].items()
            }
            if live
            else {}
        )

        # Warn once per queue (not per-job) about configured nodes that no
        # longer show up live - likely decommissioned/renamed hosts sitting
        # stale in a hand-edited or previously-generated yaml.
        if config is not None and _LIVE_NODES:
            for qname, qlimits in config.items():
                if not qlimits.nodes:
                    continue
                live_set = _LIVE_NODES.get(qname)
                if live_set is None:
                    continue
                unknown = sorted(set(qlimits.nodes) - live_set)
                if unknown:
                    self.log.log.warning(
                        f"Queue '{qname}': {len(unknown)} configured node(s) not found "
                        f"in the live LSF host list (stale/decommissioned?): "
                        f"{', '.join(unknown)}"
                    )

        self._initialize_api_watchers()

    def _cleanup_queue(self) -> None:
        self._cleanup_api_watchers()

    def _submit_job(
        self, run_id: str, job_data: Dict[str, Any]
    ) -> Optional[str]:
        """Translate pype dep run_ids → LSF job IDs for -w 'done(...)'."""
        command = job_data.get("command")
        requirements = dict(job_data.get("requirements", {}))
        if "name" not in requirements:
            requirements["name"] = job_data.get("name", run_id)

        queue_deps = []
        for dep_id in job_data.get("dependencies", []):
            dep = self.scheduler.snap.get(dep_id, {})
            if dep.get("status") in ("submitted", "running") and dep.get(
                "queue_id"
            ):
                queue_deps.append(dep["queue_id"])

        return self.handler.submit_job(
            command, requirements, queue_deps=queue_deps
        )

    def _get_ready_jobs_queue_specific(
        self,
    ) -> List[Tuple[str, Dict[str, Any]]]:
        """Jobs are ready when all deps are submitted, running, or completed.

        LSF enforces ordering natively via -w 'done(<id>)', so a dependent can
        be submitted as soon as its upstream jobs have a queue_id — it will not
        start until they finish.
        """
        ready = []
        for run_id, job_data in self.scheduler.get_pending_jobs():
            deps = job_data.get("dependencies", [])
            if all(
                dep_id in self.scheduler.snap
                and self.scheduler.snap[dep_id].get("status", "pending")
                in ("submitted", "completed", "running")
                for dep_id in deps
            ):
                ready.append((run_id, job_data))
        return ready

    def _get_all_job_statuses(
        self, jobs: List[Tuple[str, Dict[str, Any]]]
    ) -> Dict[str, Tuple[str, Optional[str]]]:
        """Bulk LSF status query: one bjobs call (+ bhist fallback) for all jobs."""
        queue_id_to_run_id = {
            job_data["queue_id"]: run_id
            for run_id, job_data in jobs
            if job_data.get("queue_id")
        }
        if not queue_id_to_run_id:
            return {}
        lsf_states = self.handler.get_all_job_states(
            list(queue_id_to_run_id.keys())
        )
        return {
            run_id: lsf_states.get(queue_id, ("unknown", None))
            for queue_id, run_id in queue_id_to_run_id.items()
        }

    def _get_resource_manager(self):
        return self.handler.quota_mgr

    def _admits_another_job(self) -> bool:
        """Stop submitting once the LSF quota is full; retried next cycle."""
        if self.handler.quota_mgr.can_allocate(1):
            return True
        stats = self.handler.quota_mgr.get_stats()
        self.log.log.debug(
            f"Quota full ({stats['current_jobs']}/{stats['max_jobs']}), "
            "deferring remaining submissions."
        )
        return False


def get_handler(
    runtime_data: Optional[Dict[str, Any]] = None,
) -> LsfCommandHandler:
    """Get a configured LsfCommandHandler, optionally restoring settings from metadata."""
    if runtime_data:
        config = runtime_data.get("__pipeline_metadata__", {}).get(
            "queue_config", {}
        )
        username = config.get("username", USER)
        account = config.get("account", PYPE_QUEUE_ACCOUNT)
        partition = config.get("partition", PYPE_QUEUE_PARTITION)
        max_jobs = config.get("max_jobs", PYPE_MAX_JOBS_IN_QUEUE)
    else:
        username, account, partition, max_jobs = (
            USER,
            PYPE_QUEUE_ACCOUNT,
            PYPE_QUEUE_PARTITION,
            PYPE_MAX_JOBS_IN_QUEUE,
        )
    return LsfCommandHandler(
        username=username,
        account=account,
        partition=partition,
        max_jobs=max_jobs,
    )


def execute(log: Any) -> None:
    """Execute all registered jobs via LSF."""
    log.add_log("lsf_submission")
    queuelog = log.programs_logs["lsf_submission"]
    queuelog.log.info("=" * 80)
    queuelog.log.info("LSF Queue with Quota Management")
    queuelog.log.info("=" * 80)
    LsfQueue(queuelog).execute()


class QueueAdmin:
    """LSF cli helpers."""

    def __init__(self):
        self.name = "lsf"
        self.description = "Companion scripts for the LSF queue"

    def add_parser(self, subparsers: Any) -> Any:
        """Add argument parser for this queue admin."""
        return subparsers.add_parser(
            self.name, help=self.description, add_help=False
        )

    def queue_admin(self, subparser, module_name, argv, log):
        parser = self.add_parser(subparser)
        actions = parser.add_subparsers(dest="action")
        config = actions.add_parser(
            "partition-config",
            help="Write the live queue table to lsf_queues.yaml",
        )
        config.add_argument(
            "-o",
            "--output",
            dest="output",
            default=os.getcwd(),
            help="Directory to write the config into. Default: the current directory",
        )
        args = parser.parse_args(argv)
        if getattr(args, "action", None) is None:
            parser.print_help()
            return

        out_path = _generate_partition_config(args.output)
        if out_path is None:
            raise PypeError(
                "Could not read the live LSF configuration. `bqueues` has to be "
                "available on this host, so run this on a submission node."
            )
        log.log.info(f"Wrote {out_path}")
        log.log.info(
            "Check the per-queue HOSTS: comments and trim `nodes:` by hand, then: "
            f"export PYPE_QUEUE_PARTITIONS_CONFIG={out_path}"
        )
