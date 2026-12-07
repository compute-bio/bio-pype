"""Queue-agnostic partition/resource selection and matching.

This module provides a generic resource matching system that can be used
by any queue system (SLURM, PBS, LSF, etc.) to select the best partition
or queue based on job resource requirements.

Key features:
- Pre-parsed partition configurations for fast matching
- Caching of parsed values to avoid repeated string parsing
- Queue-agnostic interface that works with any partition/queue naming
- Support for YAML and TSV configuration formats

Classes:
    ComputeTargetConfig: Load and manage compute target configurations
    ResourceMatcher: Match job requirements to available compute targets

Example usage:
    # Load compute target config once at startup
    config = ComputeTargetConfig.from_file("/path/to/partitions.yaml")

    # Create matcher
    matcher = ResourceMatcher(config)

    # Match job requirements to best compute target
    requirements = {"ncpu": 8, "mem": "16G", "time": "2:00:00", "gpu": 0}
    target, adjusted = matcher.select_partition(requirements)
"""

import os
from dataclasses import dataclass, field
from typing import Any, Optional

import yaml


@dataclass
class ComputeTargetLimits:
    """Pre-parsed compute target resource limits.

    Represents the resource limits for a single compute target
    (SLURM partition, PBS queue, cloud instance type, etc.).

    All values are stored in canonical units to avoid repeated parsing:
    - CPUs: integer count
    - Memory: float in GB
    - Time: float in seconds
    - GPUs: integer count
    """

    name: str
    max_cpus: int
    max_mem_gb: float
    max_time_seconds: float
    max_gpus: int
    raw_max_time: str  # Original time string for display/sbatch
    accounts: list[str] = field(
        default_factory=list
    )  # Valid billing accounts for this target
    node_count: int = (
        0  # Number of nodes in this partition (used as availability tiebreaker)
    )
    nodes: list[str] = field(
        default_factory=list
    )  # Explicit host list; empty means "no restriction"
    extra: dict[str, Any] = field(default_factory=dict)  # Queue-specific extras


class ComputeTargetConfig:
    """Load and manage partition configurations with pre-parsing.

    Pre-parses all time and memory values at load time to avoid
    repeated parsing during job submission.

    Supports YAML and TSV configuration formats.
    """

    def __init__(
        self, partitions: Optional[dict[str, ComputeTargetLimits]] = None
    ):
        """Initialize partition config.

        Args:
            partitions: Dict mapping partition name to ComputeTargetLimits
        """
        self.partitions: dict[str, ComputeTargetLimits] = partitions or {}

    @classmethod
    def from_file(cls, config_path: Optional[str]) -> "ComputeTargetConfig":
        """Load partition configuration from a YAML or TSV file.

        Args:
            config_path: Path to config file, or None to return empty config

        Returns:
            ComputeTargetConfig instance (empty if path is None or file not found)

        YAML format example:
            normal_prio:
                max_cpus_per_node: 256
                max_gpus_per_node: 0
                max_mem_gb_per_node: 2200
                max_time: "1-00:00:00"
            gpu:
                max_cpus_per_node: 256
                max_gpus_per_node: 2
                max_mem_gb_per_node: 1000
                max_time: "1-00:00:00"

        TSV format example (header required):
            partition	max_cpus_per_node	max_gpus_per_node	max_mem_gb_per_node	max_time
            normal_prio	256	0	2200	1-00:00:00
            gpu	256	2	1000	1-00:00:00
        """
        if not config_path:
            return cls()

        if not os.path.exists(config_path):
            print(f"WARNING: Partition config file not found: {config_path}")
            return cls()

        try:
            if config_path.endswith((".yaml", ".yml")):
                config = cls._load_yaml(config_path)
            elif config_path.endswith(".tsv"):
                config = cls._load_tsv(config_path)
            else:
                print(
                    f"WARNING: Unsupported partition config format: {config_path}"
                )
                print("         Supported formats: .yaml, .yml, .tsv")
                return cls()
        except Exception as e:
            print(f"WARNING: Failed to load partition config: {e}")
            return cls()

        gpu_names = [n for n, p in config.items() if p.max_gpus > 0]
        cpu_names = [n for n, p in config.items() if p.max_gpus == 0]
        print(
            f"Loaded partition config: {len(config.partitions)} partitions "
            f"({len(gpu_names)} GPU: {gpu_names}, "
            f"{len(cpu_names)} CPU: {cpu_names})"
        )
        return config

    @classmethod
    def _load_yaml(cls, config_path: str) -> "ComputeTargetConfig":
        """Load partition config from YAML file."""
        with open(config_path, "r") as f:
            raw_config = yaml.safe_load(f) or {}

        return cls._parse_raw_config(raw_config)

    @classmethod
    def _load_tsv(cls, config_path: str) -> "ComputeTargetConfig":
        """Load partition config from TSV file."""
        with open(config_path, "r") as f:
            lines = [
                line.strip()
                for line in f
                if line.strip() and not line.startswith("#")
            ]

        if not lines:
            return cls()

        header = lines[0].split("	")
        raw_config = {}

        for line in lines[1:]:
            values = line.split("	")
            if len(values) < len(header):
                continue

            row = dict(zip(header, values))
            partition_name = row.pop("partition", None)
            if not partition_name:
                continue

            # Convert numeric fields
            for key in [
                "max_cpus_per_node",
                "max_gpus_per_node",
                "max_mem_gb_per_node",
            ]:
                if key in row:
                    try:
                        row[key] = int(row[key])
                    except ValueError:
                        pass

            raw_config[partition_name] = row

        return cls._parse_raw_config(raw_config)

    @classmethod
    def _parse_raw_config(
        cls, raw_config: dict[str, dict]
    ) -> "ComputeTargetConfig":
        """Parse raw config dict into ComputeTargetLimits objects.

        Pre-parses all time values to seconds for fast comparison.
        """
        partitions = {}

        for name, info in raw_config.items():
            raw_time = info.get("max_time", "1-00:00:00")

            _known_keys = {
                "max_cpus_per_node",
                "max_gpus_per_node",
                "max_mem_gb_per_node",
                "max_time",
                "nodes",
                "notes",
                "accounts",
            }
            nodes = info.get("nodes", [])
            # Each item is either a plain hostname string (auto-generated) or a
            # single-key dict (hostname -> metadata, e.g. manually-added power
            # profiles) - normalise to hostnames only for submission purposes.
            node_names = (
                [n if isinstance(n, str) else next(iter(n)) for n in nodes]
                if isinstance(nodes, list)
                else []
            )
            partitions[name] = ComputeTargetLimits(
                name=name,
                max_cpus=int(info.get("max_cpus_per_node", 1)),
                max_mem_gb=float(info.get("max_mem_gb_per_node", 1)),
                max_time_seconds=parse_time_to_seconds(raw_time),
                max_gpus=int(info.get("max_gpus_per_node", 0)),
                raw_max_time=raw_time,
                accounts=info.get("accounts", []),
                node_count=len(nodes) if isinstance(nodes, list) else 1,
                nodes=node_names,
                extra={k: v for k, v in info.items() if k not in _known_keys},
            )

        return cls(partitions)

    def is_empty(self) -> bool:
        """Check if config has no partitions."""
        return len(self.partitions) == 0

    def get(self, name: str) -> Optional[ComputeTargetLimits]:
        """Get partition limits by name."""
        return self.partitions.get(name)

    def __iter__(self):
        """Iterate over partition names."""
        return iter(self.partitions)

    def items(self):
        """Iterate over (name, limits) pairs."""
        return self.partitions.items()


class ResourceMatcher:
    """Queue-agnostic partition/resource selection.

    Matches job resource requirements to available partitions based on:
    - CPU requirements
    - Memory requirements
    - Time requirements
    - GPU requirements (separates GPU vs non-GPU partitions)

    Selection strategy:
    1. Filter partitions by GPU requirement (GPU jobs only go to GPU partitions)
    2. Partitions that hold the whole request always win; among them the
       queue score (e.g. fairshare) decides
    3. If none does, take the one that keeps most of the request and cap it;
       the queue score only breaks ties
    """

    def __init__(
        self,
        config: ComputeTargetConfig,
        default_partition: Optional[str] = None,
    ):
        """Initialize resource matcher.

        Args:
            config: Pre-loaded partition configuration
            default_partition: Fallback partition if selection fails
        """
        self.config = config
        self.default_partition = default_partition

        # Pre-compute GPU vs non-GPU partition lists for fast filtering
        self._gpu_partitions: list[str] = []
        self._cpu_partitions: list[str] = []

        for name, limits in config.items():
            if limits.max_gpus > 0:
                self._gpu_partitions.append(name)
            else:
                self._cpu_partitions.append(name)

    def select_partition(
        self,
        requirements: dict[str, Any],
    ) -> tuple[Optional[str], dict[str, Any]]:
        """Select best partition and adjust requirements if needed.

        Strategy:
        1. If no partition config, return default partition with unchanged requirements
        2. Filter by GPU requirement (GPU jobs -> GPU partitions only)
        3. Rank by fit, then by how much of the request is kept, then score
        4. If nothing fits, the top ranked one has its requirements capped

        Args:
            requirements: Job requirements dict with keys:
                - ncpu: int (CPU count)
                - mem: str (memory like "16G", "1024M")
                - time: str (time like "1-00:00:00", "24:00:00")
                - gpu: int (GPU count, 0 for CPU-only)

        Returns:
            Tuple of (partition_name, adjusted_requirements)
            partition_name may be None if no config is loaded
        """
        # No config - return default
        if self.config.is_empty():
            print(
                "INFO: No partition config loaded (PYPE_QUEUE_PARTITIONS_CONFIG not set); "
                "skipping partition selection"
            )
            req = ParsedRequirements.from_dict(requirements)
            if req.gpus > 0:
                print(
                    f"WARNING: No partition config loaded but job requests {req.gpus} GPU(s). "
                    f"Using default partition '{self.default_partition}' which may not have GPUs. "
                    f"Set PYPE_QUEUE_PARTITIONS_CONFIG to enable GPU-aware partition selection."
                )
            return (self.default_partition, requirements)

        # Parse requirements once
        req = ParsedRequirements.from_dict(requirements)

        # Filter partitions by GPU requirement
        candidate_names = (
            self._gpu_partitions if req.gpus > 0 else self._cpu_partitions
        )

        if not candidate_names:
            # No matching partition type - use fallback
            return self._fallback_selection(req, requirements)

        # Score and rank candidates
        scored = []
        for name in candidate_names:
            limits = self.config.get(name)
            if limits is None:
                continue

            fits = self._check_fit(req, limits)
            # Resources come first: a queue score (fairshare) must never pick
            # a partition that truncates the request over one that holds it.
            # A truncated walltime is a job killed at the limit.
            coverage = self._coverage(req, limits)
            hook_score = self._score_partition(name, limits)
            # Prefers the tightest time ceiling among equals (e.g. 'short'
            # over 'verylong' for a 1h job). Below any realistic fairshare gap.
            time_fit_score = self._time_fit_score(
                req.time_seconds, limits.max_time_seconds
            )
            # node_count as tiebreaker: more nodes = more availability
            node_score = limits.node_count / 100_000
            score = hook_score + time_fit_score + node_score
            scored.append((name, limits, fits, (fits, coverage, score)))

        if not scored:
            return self._fallback_selection(req, requirements)

        scored.sort(key=lambda x: x[3], reverse=True)

        best_name, best_limits, fits, _ = scored[0]

        # Adjust requirements if they exceed limits
        adjusted = self._adjust_requirements(req, best_limits, requirements)

        # Log selection
        if fits:
            print(
                f"Selected partition '{best_name}' - job requirements fit within limits"
            )
        else:
            print(
                f"WARNING: No partition fully accommodates requirements, using '{best_name}'"
            )
            print(
                f"  Required: cpus={req.cpus}, mem={req.mem_gb:.1f}GB, "
                f"time={requirements.get('time', 'N/A')}, gpu={req.gpus}"
            )

        return (best_name, adjusted)

    def validate_for_partition(
        self,
        partition: str,
        requirements: dict[str, Any],
    ) -> dict[str, Any]:
        """Validate and adjust requirements for a specific partition.

        Use this when the partition is already chosen (e.g., via env var)
        and you just need to ensure requirements dont exceed limits.

        Args:
            partition: Partition name
            requirements: Job requirements dict

        Returns:
            Adjusted requirements dict
        """
        limits = self.config.get(partition)
        if limits is None:
            return requirements

        req = ParsedRequirements.from_dict(requirements)
        return self._adjust_requirements(req, limits, requirements)

    def _score_partition(self, name: str, limits: ComputeTargetLimits) -> float:
        """Queue-specific partition score; override in subclasses.

        Returns a float where higher = more preferred. The default returns 0.0
        (neutral), leaving selection driven by fit and capacity alone.

        Example: a Slurm subclass can override this to return the user's
        fairshare score for the best available account on this partition.
        """
        return 0.0

    @staticmethod
    def _time_fit_score(
        req_seconds: float, max_time_seconds: float, scale: float = 0.04
    ) -> float:
        """Score how closely a partition's time ceiling matches the request.

        Peaks at `scale` when max_time_seconds == req_seconds, decaying
        symmetrically as they diverge in either direction: a queue with a
        much larger ceiling than requested scores low (avoids parking short
        jobs in long-running queues), and so does a queue whose ceiling
        falls short of the request (that case is still only reachable via
        the fallback path, since it fails `_check_fit`).
        """
        if req_seconds <= 0 or max_time_seconds <= 0:
            return 0.0
        return scale * (
            min(req_seconds, max_time_seconds)
            / max(req_seconds, max_time_seconds)
        )

    @staticmethod
    def _coverage(
        req: "ParsedRequirements", limits: ComputeTargetLimits
    ) -> float:
        """Fraction of the request a partition keeps after capping, in (0, 1].

        Product of min(1, limit / requested) over cpu, memory, time and gpu,
        so a partition cutting two resources ranks below one cutting one.
        """
        # ponytail: plain product weighs every resource equally; weight time
        # higher if memory cuts turn out to be the lesser evil in practice.
        coverage = 1.0
        for wanted, limit in (
            (req.cpus, limits.max_cpus),
            (req.mem_gb, limits.max_mem_gb),
            (req.time_seconds, limits.max_time_seconds),
            (req.gpus, limits.max_gpus),
        ):
            if wanted > 0 and limit < wanted:
                coverage *= max(limit, 0) / wanted
        return coverage

    def _check_fit(
        self, req: "ParsedRequirements", limits: ComputeTargetLimits
    ) -> bool:
        """Check if requirements fit within partition limits."""
        return (
            req.cpus <= limits.max_cpus
            and req.mem_gb <= limits.max_mem_gb
            and req.time_seconds <= limits.max_time_seconds
            and req.gpus <= limits.max_gpus
        )

    def _adjust_requirements(
        self,
        req: "ParsedRequirements",
        limits: ComputeTargetLimits,
        original: dict[str, Any],
    ) -> dict[str, Any]:
        """Adjust requirements to fit within partition limits.

        Returns a copy of the original requirements with capped values.
        """
        adjusted = dict(original)
        warnings = []

        if req.cpus > limits.max_cpus:
            adjusted["ncpu"] = limits.max_cpus
            warnings.append(f"CPU: {req.cpus} -> {limits.max_cpus}")

        if req.mem_gb > limits.max_mem_gb:
            adjusted["mem"] = f"{limits.max_mem_gb:.0f}G"
            warnings.append(
                f"Memory: {req.mem_gb:.1f}GB -> {limits.max_mem_gb:.0f}GB"
            )

        if req.gpus > limits.max_gpus:
            adjusted["gpu"] = limits.max_gpus
            if limits.max_gpus == 0:
                warnings.append(
                    f"GPU: {req.gpus} -> 0 (partition '{limits.name}' has no GPUs!)"
                )
            else:
                warnings.append(f"GPU: {req.gpus} -> {limits.max_gpus}")

        if req.time_seconds > limits.max_time_seconds:
            adjusted["time"] = limits.raw_max_time
            warnings.append(
                f"Time: {original.get('time', 'N/A')} -> {limits.raw_max_time}"
            )

        if warnings:
            print(f"Adjusted requirements for partition '{limits.name}':")
            for w in warnings:
                print(f"  - {w}")

        return adjusted

    def _fallback_selection(
        self,
        req: "ParsedRequirements",
        original: dict[str, Any],
    ) -> tuple[Optional[str], dict[str, Any]]:
        """Handle fallback when no compatible partitions found."""
        fallback = self.default_partition

        if fallback and self.config.get(fallback):
            print(
                f"WARNING: No compatible partitions, using fallback: {fallback}"
            )
            limits = self.config.get(fallback)
            adjusted = self._adjust_requirements(req, limits, original)
            return (fallback, adjusted)

        # No fallback available - return as-is
        print("WARNING: No partition config available, requirements unchanged")
        return (self.default_partition, original)


@dataclass
class ParsedRequirements:
    """Pre-parsed job requirements for fast comparison.

    Caches parsed values to avoid repeated parsing during matching.
    """

    cpus: int
    mem_gb: float
    time_seconds: float
    gpus: int

    @classmethod
    def from_dict(cls, requirements: dict[str, Any]) -> "ParsedRequirements":
        """Parse requirements dict into canonical values."""
        return cls(
            cpus=int(requirements.get("ncpu", 1)),
            mem_gb=parse_mem_to_gb(requirements.get("mem", "1G")),
            time_seconds=parse_time_to_seconds(
                requirements.get("time", "00:30:00")
            ),
            gpus=int(requirements.get("gpu", 0)),
        )


# =============================================================================
# Parsing utilities (optimized, standalone functions)
# =============================================================================


def parse_mem_to_gb(mem_str: str) -> float:
    """Parse memory string to GB.

    Args:
        mem_str: Memory string (e.g., '16G', '16GB', '1024M', '1024MB', '1024K', '16', '0')
                May include 'c' or 'n' suffix for per-CPU or per-node allocation

    Returns:
        Memory in GB
    """
    if not mem_str or mem_str == "0":
        return 0.0

    mem_str = str(mem_str).upper().strip()

    # Remove per-CPU ('c') or per-node ('n') suffix if present
    if mem_str.endswith(("C", "N")):
        mem_str = mem_str[:-1]

    # Remove trailing 'B' if present (e.g., 'GB' -> 'G', 'MB' -> 'M')
    if mem_str.endswith("B") and len(mem_str) > 1:
        mem_str = mem_str[:-1]

    try:
        if mem_str.endswith("K"):
            return float(mem_str[:-1]) / (1024 * 1024)
        elif mem_str.endswith("M"):
            return float(mem_str[:-1]) / 1024
        elif mem_str.endswith("T"):
            return float(mem_str[:-1]) * 1024
        elif mem_str.endswith("G"):
            return float(mem_str[:-1])
        else:
            # No unit: assume KB (common for sacct output)
            return float(mem_str) / (1024 * 1024)
    except ValueError:
        return 0.0


def parse_time_to_seconds(time_str: str) -> float:
    """Parse time string to seconds.

    Args:
        time_str: Time string in various formats:
            - SLURM: 'D-HH:MM:SS', 'HH:MM:SS', 'MM:SS'
            - Extended: 'D:HH:MM:SS' (4-colon format)
            - With fractions: '47:43.670'

    Returns:
        Time in seconds (float to handle fractional seconds)
    """
    if not time_str:
        return 1800.0  # 30 minutes default

    time_str = str(time_str).strip()

    # Handle SLURM format: D-HH:MM:SS
    if "-" in time_str:
        days_part, time_part = time_str.split("-", 1)
        days = int(days_part)
        time_str = time_part
    else:
        days = 0

    # Handle 4-colon format: D:HH:MM:SS
    parts = time_str.split(":")
    if len(parts) == 4:
        days = int(parts[0])
        parts = parts[1:]

    # Parse HH:MM:SS (with possible fractional seconds)
    try:
        if len(parts) == 3:
            hours, mins, secs = (
                float(parts[0]),
                float(parts[1]),
                float(parts[2]),
            )
        elif len(parts) == 2:
            hours = 0
            mins, secs = float(parts[0]), float(parts[1])
        else:
            hours = 0
            mins = float(parts[0])
            secs = 0
    except ValueError:
        return 1800.0  # Default on parse error

    return days * 86400 + hours * 3600 + mins * 60 + secs


# Backward-compatible aliases for existing code that imports the old names
PartitionLimits = ComputeTargetLimits
PartitionConfig = ComputeTargetConfig
