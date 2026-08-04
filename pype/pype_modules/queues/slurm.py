"""SLURM queue implementation.

All SLURM-specific logic is self-contained here.
All orchestration logic is in BaseQueue (queue_base.py).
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

# Exhaustive SLURM state table — short codes (squeue %t) and long names (sacct State).
# Value: (pype_status, default_reason)
SLURM_STATES: Dict[str, Tuple[str, Optional[str]]] = {
    # Short codes
    "BF": ("failed", "Boot fail"),
    "CA": ("cancelled", None),
    "CD": ("completed", None),
    "CF": ("pending", "Configuring"),
    "CG": ("running", "Completing"),
    "DL": ("failed", "Deadline"),
    "F": ("failed", None),
    "NF": ("failed", "Node fail"),
    "OOM": ("failed", "Out of memory"),
    "PD": ("pending", None),
    "PR": ("cancelled", "Preempted"),
    "R": ("running", None),
    "RD": ("pending", None),
    "RF": ("pending", None),
    "RH": ("pending", None),
    "RQ": ("pending", None),
    "RS": ("running", None),
    "RV": ("pending", None),
    "SE": ("pending", None),
    "SO": ("pending", None),
    "ST": ("running", None),
    "S": ("running", "Suspended"),
    "TO": ("failed", "Timeout"),
    # Long names (sacct)
    "BOOT_FAIL": ("failed", "Boot fail"),
    "CANCELLED": ("cancelled", None),
    "COMPLETED": ("completed", None),
    "CONFIGURING": ("pending", "Configuring"),
    "COMPLETING": ("running", "Completing"),
    "DEADLINE": ("failed", "Deadline"),
    "FAILED": ("failed", None),
    "NODE_FAIL": ("failed", "Node fail"),
    "OUT_OF_MEMORY": ("failed", "Out of memory"),
    "PENDING": ("pending", None),
    "PREEMPTED": ("cancelled", "Preempted"),
    "RUNNING": ("running", None),
    "REQUEUED": ("pending", None),
    "RESIZING": ("running", None),
    "REVOKED": ("pending", None),
    "SUSPENDED": ("running", "Suspended"),
    "TIMEOUT": ("failed", "Timeout"),
}

_RESOURCE_MATCHER: Optional["SlurmResourceMatcher"] = None

# Partition name -> its real current node set, queried once at queue init.
# Used to tell a hand-trimmed 'nodes:' list (submit with --nodelist) apart
# from the untouched auto-generated full list (no --nodelist; --partition
# already covers it). Mirrors LSF's _LIVE_NODES (see queue_lsf.py).
_LIVE_NODES: Dict[str, set] = {}


# ===== Partition config auto-generation =====


def _parse_scontrol_kv(line: str) -> Dict[str, str]:
    result = {}
    for m in re.finditer(r"(\w+)=(\S*)", line):
        result[m.group(1)] = m.group(2)
    return result


def _gres_gpu_count(gres: str) -> int:
    if not gres or gres in ("(null)", "N/A"):
        return 0
    count = 0
    for entry in gres.split(","):
        if entry.startswith("gpu:"):
            # strip any trailing socket/core spec, e.g. "gpu:A100:2(S:0-1)" -> "gpu:A100:2"
            count += int(entry.split("(")[0].split(":")[-1])
    return count


def _query_live_partition_data() -> Optional[Dict[str, Any]]:
    """Query scontrol, derive per-partition limits and real node sets.

    Returns None on query failure, else a dict with key "config" (the
    per-partition limits dict, same shape written to slurm_partitions.yaml).
    Used both to write the auto-generated yaml and, independently, to build
    a live reference of each partition's real current node set (for
    detecting a hand-trimmed 'nodes:' list at submission time).
    """
    try:
        parts_raw = subprocess.check_output(
            ["scontrol", "show", "partition", "--oneliner"],
            text=True,
            timeout=15,
            stderr=subprocess.DEVNULL,
        )
        nodes_raw = subprocess.check_output(
            ["scontrol", "show", "node", "--oneliner"],
            text=True,
            timeout=15,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.SubprocessError, FileNotFoundError:
        return None

    # Build node limits and partition membership from node records
    node_limits: Dict[str, Dict] = {}
    partition_nodes: Dict[str, List[str]] = {}
    for line in nodes_raw.strip().splitlines():
        kv = _parse_scontrol_kv(line)
        name = kv.get("NodeName")
        if not name:
            continue
        try:
            cpus = int(kv.get("CPUTot", 0))
        except ValueError:
            cpus = 0
        try:
            mem_gb = int(kv.get("RealMemory", 0)) // 1024
        except ValueError:
            mem_gb = 0
        node_limits[name] = {
            "cpus": cpus,
            "mem_gb": mem_gb,
            "gpus": _gres_gpu_count(kv.get("Gres", "")),
        }
        for part in kv.get("Partitions", "").split(","):
            if part:
                partition_nodes.setdefault(part, []).append(name)

    config: Dict[str, Any] = {}
    for line in parts_raw.strip().splitlines():
        kv = _parse_scontrol_kv(line)
        part_name = kv.get("PartitionName")
        if not part_name:
            continue
        nodes = partition_nodes.get(part_name, [])
        nl = [node_limits[n] for n in nodes if n in node_limits]
        if not nl:
            continue

        max_time = kv.get("MaxTime", "UNLIMITED")
        if max_time in ("UNLIMITED", "NONE", "N/A", ""):
            max_time = "30-00:00:00"

        max_cpus = max(n["cpus"] for n in nl)
        max_mem_gb = max(n["mem_gb"] for n in nl)
        max_gpus = max(n["gpus"] for n in nl)

        # Honour explicit partition memory ceiling when lower than node maximum
        for key, scale in [("MaxMemPerNode", 1), ("MaxMemPerCPU", max_cpus)]:
            val = kv.get(key, "UNLIMITED")
            if val not in ("UNLIMITED", "N/A", ""):
                max_mem_gb = min(max_mem_gb, int(val) * scale // 1024)

        config[part_name] = {
            "nodes": nodes,
            "max_cpus_per_node": max_cpus,
            "max_gpus_per_node": max_gpus,
            "max_mem_gb_per_node": max_mem_gb,
            "max_time": max_time,
            "notes": "Auto-generated — edit accounts and remove unwanted partitions before reusing",
        }

    if not config:
        return None

    return {"config": config}


def _generate_partition_config(log_dir: str) -> Optional[str]:
    """Query live cluster state and write it out as slurm_partitions.yaml.

    Thin wrapper around _query_live_partition_data() - see that function for
    what's queried and how. This just handles the yaml serialisation.
    """
    live = _query_live_partition_data()
    if live is None:
        return None
    return _write_partition_yaml(log_dir, live)


def _write_partition_yaml(log_dir: str, live: Dict[str, Any]) -> str:
    """Serialise a _query_live_partition_data() result to slurm_partitions.yaml."""
    config = live["config"]
    out_path = os.path.join(log_dir, "slurm_partitions.yaml")
    header = (
        "# Auto-generated SLURM partition config\n"
        "# Remove partitions you don't want used (e.g. low-priority/preemptible).\n"
        "# Add 'accounts: [acc1, acc2]' per partition for fairshare-based selection.\n"
        "# Trim 'nodes:' by hand to restrict a partition to a subset of hosts\n"
        "# (e.g. only the newer-generation GPUs) - jobs will be submitted with\n"
        "# --nodelist restricting them to just that subset.\n"
        f"# To reuse: export PYPE_QUEUE_PARTITIONS_CONFIG={out_path}\n\n"
    )
    with open(out_path, "w") as f:
        f.write(header)
        yaml.dump(config, f, default_flow_style=False, sort_keys=False)
    return out_path


# ===== Resource management =====


def get_user_fairshare(username: str) -> Dict[str, float]:
    """Query sshare for per-account fairshare scores. Returns {} if unavailable."""
    try:
        result = subprocess.run(
            ["sshare", "-u", username, "--parsable2", "--noheader"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        scores = {}
        for line in result.stdout.strip().splitlines():
            parts = line.split("|")
            # columns: Account|User|RawShares|NormShares|RawUsage|EffectvUsage|FairShare
            if len(parts) >= 7 and parts[1].strip() == username:
                try:
                    scores[parts[0].strip()] = float(parts[6].strip())
                except ValueError:
                    pass
        return scores
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        import logging

        logging.getLogger(__name__).warning(f"get_user_fairshare failed: {e}")
        return {}


class SlurmResourceMatcher(ResourceMatcher):
    """ResourceMatcher with fairshare-aware partition scoring.

    When a partition's YAML entry includes an `accounts` list, queries sshare
    at init time and uses the best available account fairshare score to
    influence partition selection. Falls back to fit+capacity scoring otherwise.
    """

    def __init__(self, config, default_partition=None, username=None):
        super().__init__(config, default_partition)
        self._fairshare: Dict[str, float] = (
            get_user_fairshare(username) if username else {}
        )

    def _score_partition(self, name: str, limits) -> float:
        if not limits.accounts or not self._fairshare:
            return 0.0
        return max(self._fairshare.get(acc, 0.0) for acc in limits.accounts)

    def get_best_account(self, partition_name: str) -> Optional[str]:
        """Return highest-fairshare account for this partition, or None if unconfigured."""
        limits = self.config.get(partition_name)
        if not limits or not limits.accounts:
            return None
        if not self._fairshare:
            return limits.accounts[0]
        return max(limits.accounts, key=lambda a: self._fairshare.get(a, 0.0))


class SlurmQuotaManager(ResourceManager):
    """Enforce a maximum number of concurrent jobs in the SLURM queue."""

    def __init__(self, max_jobs: int, username: str):
        self.max_jobs = max_jobs
        self.username = username

    def get_current_queue_count(self) -> int:
        try:
            result = subprocess.run(
                ["squeue", "-u", self.username, "--noheader"],
                capture_output=True,
                text=True,
                timeout=5,
            )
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
) -> SlurmResourceMatcher:
    """Return (lazily initialised) global SlurmResourceMatcher."""
    global _RESOURCE_MATCHER
    if _RESOURCE_MATCHER is None:
        config = PartitionConfig.from_file(PYPE_QUEUE_PARTITIONS_CONFIG)
        _RESOURCE_MATCHER = SlurmResourceMatcher(
            config,
            default_partition=default_partition,
            username=USER,
        )
    return _RESOURCE_MATCHER


# ===== SLURM command handler =====


class SlurmCommandHandler(QueueCommandHandler):
    """SLURM-specific queue operations: submit, status, cancel."""

    # SLURM_JOBID is the legacy spelling, still exported by older versions.
    JOB_ID_ENV_VARS = ("SLURM_JOB_ID", "SLURM_JOBID")

    def __init__(
        self,
        username: str,
        account: Optional[str] = None,
        partition: Optional[str] = None,
        max_jobs: int = 100,
        log: Any = None,
    ):
        self.username = username
        self.account = account
        self.partition = partition
        self.quota_mgr = SlurmQuotaManager(max_jobs, username)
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
        sbatch_cmd = self._build_sbatch_command(
            command, requirements, queue_deps
        )
        return self._submit_to_slurm(sbatch_cmd)

    def check_job_status(self, queue_id: str) -> Tuple[str, Optional[str]]:
        return self.get_all_job_states([queue_id]).get(
            queue_id, ("unknown", None)
        )

    def get_all_job_states(
        self, queue_ids: List[str]
    ) -> Dict[str, Tuple[str, Optional[str]]]:
        """Query all tracked jobs in one sacct + squeue call.

        sacct provides terminal/historic states (base layer).
        squeue overlays live states and takes priority for active jobs.
        Only jobs whose IDs appear in queue_ids are returned.
        """
        if not queue_ids:
            return {}

        tracked = set(queue_ids)
        states: Dict[str, Tuple[str, Optional[str]]] = {}

        # 1. sacct — terminal/historic states
        try:
            result = subprocess.run(
                [
                    "sacct",
                    "--noheader",
                    "--parsable2",
                    "--format=JobID,State,ExitCode",
                    "--allocations",
                    "--jobs",
                    ",".join(queue_ids),
                ],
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
                # sacct can return "CANCELLED by 1234" — take first word
                raw_state = parts[1].strip().split()[0]
                exit_code_str = parts[2].strip() if len(parts) > 2 else "0:0"

                pype_status, reason = SLURM_STATES.get(
                    raw_state, ("unknown", raw_state)
                )

                # COMPLETED with non-zero exit code is a failure
                if pype_status == "completed":
                    if int(exit_code_str.split(":")[0]) != 0:
                        pype_status = "failed"
                        reason = f"Exit code: {exit_code_str.split(':')[0]}"

                states[job_id] = (pype_status, reason)
        except (subprocess.TimeoutExpired, FileNotFoundError) as e:
            self.log.log.warning(f"sacct query failed: {e}")

        # 2. squeue — live states overlay (wins over sacct for active jobs)
        try:
            result = subprocess.run(
                [
                    "squeue",
                    "--user",
                    self.username,
                    "--noheader",
                    "--format=%i;%t;%r",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            for line in result.stdout.strip().splitlines():
                parts = line.strip().split(";", 2)
                if len(parts) < 2:
                    continue
                job_id, state_code = parts[0], parts[1]
                if job_id not in tracked:
                    continue
                reason = parts[2] if len(parts) > 2 else None
                pype_status, default_reason = SLURM_STATES.get(
                    state_code, ("unknown", None)
                )
                # DependencyNeverSatisfied: upstream dep was cancelled; fire scancel
                # so SLURM cleans up the job and sacct reflects it next cycle.
                if (
                    pype_status == "pending"
                    and reason
                    and "DependencyNeverSatisfied" in reason
                ):
                    self._cancel_job_impl(job_id)
                states[job_id] = (pype_status, reason or default_reason)
        except (subprocess.TimeoutExpired, FileNotFoundError) as e:
            self.log.log.warning(f"squeue query failed: {e}")

        return states

    def _cancel_job_impl(self, queue_id: str) -> bool:
        try:
            result = subprocess.run(
                ["scancel", queue_id],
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
                ["scancel"] + queue_ids,
                capture_output=True,
                timeout=5,
            )
            return result.returncode == 0
        except subprocess.TimeoutExpired, FileNotFoundError:
            return False

    def get_queue_load(self) -> int:
        return self.quota_mgr.get_current_queue_count()

    # ===== Private helpers =====

    def _build_sbatch_command(
        self,
        command: str,
        requirements: Dict[str, Any],
        queue_deps: Optional[List[str]] = None,
    ) -> List[str]:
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
                    f"GPU job requires {gpu_requested} GPU(s) but partition "
                    f"'{selected_partition}' has no GPUs. Check PYPE_QUEUE_PARTITIONS_CONFIG."
                )

        args = ["sbatch", "--job-name", adjusted.get("name", "job")[:50]]

        if "ncpu" in adjusted:
            args.extend(["--cpus-per-task", str(adjusted["ncpu"])])
        if "mem" in adjusted:
            args.extend(["--mem", str(adjusted["mem"])])
        if "time" in adjusted:
            args.extend(["--time", self._format_time(adjusted["time"])])
        if gpu_requested > 0:
            args.append(f"--gres=gpu:{gpu_requested}")
        if adjusted.get("type") == "exclusive":
            args.append("--exclusive")
        if queue_deps:
            args.extend(["--dependency", "afterok:" + ",".join(queue_deps)])

        account = self.account or resource_matcher.get_best_account(
            selected_partition
        )
        if account:
            args.extend(["--account", account])

        args.append("--no-requeue")

        if selected_partition:
            args.extend(["--partition", selected_partition])

        # If 'nodes:' was hand-trimmed below the partition's real current node
        # set (queried once at queue init, see _LIVE_NODES), restrict the job
        # to just those hosts. An untouched/full list is left alone - it's
        # redundant with --partition and we don't want to freeze in a
        # snapshot that could go stale relative to the live cluster.
        partition_limits = resource_matcher.config.get(selected_partition)
        if selected_partition and partition_limits and partition_limits.nodes:
            live = _LIVE_NODES.get(selected_partition)
            if live is not None and set(partition_limits.nodes) != live:
                args.extend(["--nodelist", ",".join(partition_limits.nodes)])

        log_dir = SlurmCommandHandler.extract_log_path(command)
        if log_dir:
            qlog = QueueLogDir(log_dir)
            args.extend(["--output", qlog.stdout])
            args.extend(["--error", qlog.stderr])

        args.extend(["--wrap", command])
        return args

    def _submit_to_slurm(self, sbatch_cmd: List[str]) -> Optional[str]:
        try:
            result = subprocess.run(
                sbatch_cmd,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode != 0:
                return None
            output = result.stdout.strip()
            if "Submitted batch job" in output:
                parts = output.split()
                if len(parts) >= 4:
                    return parts[3]
            return None
        except subprocess.TimeoutExpired, FileNotFoundError:
            return None

    def _format_time(self, time_str: str) -> str:
        if not time_str:
            return "00:60:00"
        parts = time_str.strip().split(":")
        if len(parts) == 4:
            return f"{parts[0]}-{parts[1]}:{parts[2]}:{parts[3]}"
        return time_str


# ===== Queue orchestrator =====


class SlurmQueue(BaseQueue):
    """SLURM queue: quota-managed submission, bulk status polling."""

    def __init__(self, log: Any):
        root_dir = os.path.dirname(log.__path__)
        runtime_file = PipelineLogDir(root_dir).runtime_yaml
        handler = SlurmCommandHandler(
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
        self.log.log.info(f"SLURM User: {USER}")
        self.log.log.info(f"SLURM Account: {PYPE_QUEUE_ACCOUNT}")
        self.log.log.info(f"SLURM Partition: {PYPE_QUEUE_PARTITION}")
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
                    f"Partition config unreadable or empty: {PYPE_QUEUE_PARTITIONS_CONFIG}"
                    " — falling back to auto-generation"
                )
        if config is None:
            log_dir = os.path.dirname(self.runtime_file)
            try:
                live = _query_live_partition_data()
            except Exception as e:
                self.log.log.warning(
                    f"Failed to query live SLURM partition data: {e}"
                )
                live = None
            if live:
                try:
                    generated = _write_partition_yaml(log_dir, live)
                    config = PartitionConfig.from_file(generated)
                    self.log.log.info(
                        f"Auto-generated partition config: {generated}"
                    )
                    if not PYPE_QUEUE_PARTITIONS_CONFIG:
                        self.log.log.info(
                            f"Review it, then: export PYPE_QUEUE_PARTITIONS_CONFIG={generated}"
                        )
                except Exception as e:
                    self.log.log.warning(
                        f"Failed to write auto-generated partition config: {e}"
                    )
        if config is not None:
            _RESOURCE_MATCHER = SlurmResourceMatcher(
                config,
                default_partition=PYPE_QUEUE_PARTITION,
                username=USER,
            )

        # Live node-set reference for --nodelist trim-detection (see _LIVE_NODES).
        # Reuse the query above when we just auto-generated; otherwise (a
        # static PYPE_QUEUE_PARTITIONS_CONFIG was loaded) query once here.
        if live is None:
            try:
                live = _query_live_partition_data()
            except Exception as e:
                self.log.log.warning(
                    f"Failed to query live SLURM partition data: {e}"
                )
                live = None
        _LIVE_NODES = (
            {
                pname: set(pcfg.get("nodes", []))
                for pname, pcfg in live["config"].items()
            }
            if live
            else {}
        )

        # Warn once per partition (not per-job) about configured nodes that no
        # longer show up live - likely decommissioned/renamed hosts sitting
        # stale in a hand-edited or previously-generated yaml.
        if config is not None and _LIVE_NODES:
            for pname, plimits in config.items():
                if not plimits.nodes:
                    continue
                live_set = _LIVE_NODES.get(pname)
                if live_set is None:
                    continue
                unknown = sorted(set(plimits.nodes) - live_set)
                if unknown:
                    self.log.log.warning(
                        f"Partition '{pname}': {len(unknown)} configured node(s) not found "
                        f"in the live SLURM node list (stale/decommissioned?): "
                        f"{', '.join(unknown)}"
                    )

        self._initialize_api_watchers()

    def _cleanup_queue(self) -> None:
        self._cleanup_api_watchers()

    def _submit_job(
        self, run_id: str, job_data: Dict[str, Any]
    ) -> Optional[str]:
        """Translate pype dep run_ids → SLURM job IDs for --dependency=afterok:."""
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
        """Jobs are ready when all deps are submitted, running, or completed."""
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
        """Bulk SLURM status query: one sacct + one squeue call for all tracked jobs."""
        queue_id_to_run_id = {
            job_data["queue_id"]: run_id
            for run_id, job_data in jobs
            if job_data.get("queue_id")
        }
        if not queue_id_to_run_id:
            return {}
        slurm_states = self.handler.get_all_job_states(
            list(queue_id_to_run_id.keys())
        )
        return {
            run_id: slurm_states.get(queue_id, ("unknown", None))
            for queue_id, run_id in queue_id_to_run_id.items()
        }

    def _get_resource_manager(self):
        return self.handler.quota_mgr

    def _admits_another_job(self) -> bool:
        """Stop submitting once the SLURM quota is full; retried next cycle."""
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
) -> SlurmCommandHandler:
    """Get a configured SlurmCommandHandler, optionally restoring settings from metadata."""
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
    return SlurmCommandHandler(
        username=username,
        account=account,
        partition=partition,
        max_jobs=max_jobs,
    )


def execute(log: Any) -> None:
    """Execute all registered jobs via SLURM."""
    log.add_log("slurm_submission")
    queuelog = log.programs_logs["slurm_submission"]
    queuelog.log.info("=" * 80)
    queuelog.log.info("SLURM Queue with Quota Management")
    queuelog.log.info("=" * 80)
    SlurmQueue(queuelog).execute()


class QueueAdmin:
    """SLURM cli helpers."""

    def __init__(self):
        self.name = "slurm"
        self.description = "Companion scripts for the SLURM queue"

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
            help="Write the live partition table to slurm_partitions.yaml",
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
                "Could not read the live SLURM configuration. `scontrol` has to "
                "be available on this host, so run this on a login or compute node."
            )
        log.log.info(f"Wrote {out_path}")
        log.log.info(
            "Edit it (drop partitions, add accounts, trim nodes), then: "
            f"export PYPE_QUEUE_PARTITIONS_CONFIG={out_path}"
        )
