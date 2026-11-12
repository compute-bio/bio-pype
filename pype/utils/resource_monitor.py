"""Resource monitoring for snippet execution.

This module provides real-time CPU/memory/GPU monitoring at the snippet level,
independent of queue systems. Monitors the full process tree to capture resource
usage of all child processes spawned by snippet wrappers.

Classes:
    ProcessTreeTracker: Track CPU/memory via /proc filesystem
    GPUMonitor: Monitor GPU utilization (NVIDIA/AMD)
    ResourceMonitor: Main coordinator for resource sampling

Example:
    monitor = ResourceMonitor(enable_gpu=True)
    monitor.start(os.getpid(), interval=1.0)
    # ... run snippet ...
    stats, samples = monitor.stop()
"""

import json
import os
import subprocess
import threading
import time
from typing import Any, Optional

import pynvml

from pype.__config__ import (
    ELECTRICITY_MAPS_API_KEY,
    ENTSOE_API_KEY,
    PYPE_CARBON_CACHE,
    PYPE_CARBON_COUNTRY,
    PYPE_CARBON_ROLE,
    PYPE_CO2EQ_SRC,
)
from pype.__config__ import PYPE_MONITOR_INTERVAL as _DEFAULT_MONITOR_INTERVAL
from pype.utils.carbon import CarbonCache

# ---------------------------------------------------------------------------
# Stall detection thresholds
# ---------------------------------------------------------------------------
# A sample interval is considered "stalled" when ALL applicable conditions hold:
#   - RSS change across the window < _STALL_MEMORY_DELTA_MB  (primary signal)
#   - CPU utilisation < _STALL_CPU_PCT                        (confirming)
#   - GPU utilisation < _STALL_GPU_PCT  (only when GPU data present)
# A stall episode must last at least _STALL_MIN_SECONDS to be counted.
_STALL_MEMORY_DELTA_MB: float = 50.0
_STALL_CPU_PCT: float = 2.0
_STALL_GPU_PCT: float = 5.0
_STALL_MIN_SECONDS: float = 30.0

# Package name: nvidia-ml-py (replaces deprecated pynvml)
# Import name is still 'pynvml' for backward compatibility


class ProcessTreeTracker:
    """Track CPU and memory usage for a process tree via /proc filesystem.

    Recursively traverses the process tree starting from a root PID and aggregates
    CPU/memory metrics across all descendants. This captures the full resource
    footprint of snippet wrappers that spawn child processes.
    """

    def __init__(self, log=None):
        """Initialize process tree tracker.

        Args:
            log: Optional Python logger for debug output
        """
        self.log = log
        self._last_cpu_time = {}
        self._last_io_bytes = {}  # root_pid -> (read_bytes, write_bytes)
        self._last_sample_time = {}
        try:
            self._cpu_count = os.cpu_count() or 1
        except (AttributeError, OSError) as e:
            if self.log:
                self.log.debug(
                    f"ProcessTreeTracker: could not determine CPU count: {e}, defaulting to 1"
                )
            self._cpu_count = 1

    def get_process_tree(self, root_pid: int) -> list[int]:
        """Recursively get all PIDs in the process tree.

        Args:
            root_pid: Root process ID

        Returns:
            List of all PIDs in the tree (includes root)
        """
        pids = [root_pid]
        try:
            children = self._read_children(root_pid)
            for child_pid in children:
                pids.extend(self.get_process_tree(child_pid))
        except (FileNotFoundError, PermissionError, ProcessLookupError) as e:
            if self.log:
                self.log.debug(
                    f"ProcessTreeTracker: could not traverse children of pid {root_pid}: {type(e).__name__}: {e}"
                )
        return pids

    @staticmethod
    def process_exists(pid: int) -> bool:
        """True while /proc still has an entry for pid.

        get_process_tree() always returns at least the root pid, so it cannot
        be used to tell a live root from a dead one.
        """
        return os.path.isdir(f"/proc/{pid}")

    def _read_children(self, pid: int) -> list[int]:
        """Read child PIDs from /proc/<pid>/task/*/children."""
        children = []
        try:
            task_dir = f"/proc/{pid}/task"
            if not os.path.isdir(task_dir):
                return children
            for tid in os.listdir(task_dir):
                children_file = os.path.join(task_dir, tid, "children")
                if os.path.isfile(children_file):
                    with open(children_file, "r") as f:
                        content = f.read().strip()
                        if content:
                            child_pids = [int(p) for p in content.split()]
                            children.extend(child_pids)
            children = list(set(children))
        except (FileNotFoundError, PermissionError, ValueError, OSError) as e:
            if self.log:
                self.log.debug(
                    f"ProcessTreeTracker: error reading children of pid {pid}: {type(e).__name__}: {e}"
                )
        return children

    def get_cpu_stats(
        self, pid: int, include_children_time: bool = False
    ) -> Optional[dict[str, float]]:
        """Get CPU time statistics for a single process.

        include_children_time: if True, also add cutime/cstime (CPU time of
        waited-for children). This is what captures short-lived forked workers
        (e.g. R mclapply) that exit between samples, and what keeps a tree's
        total from losing a process's CPU time when that process exits.
        """
        try:
            with open(f"/proc/{pid}/stat", "r") as f:
                stat = f.read().split()
            clk = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
            utime = int(stat[13]) / clk
            stime = int(stat[14]) / clk
            total = utime + stime
            if include_children_time:
                cutime = int(stat[15]) / clk
                cstime = int(stat[16]) / clk
                total += cutime + cstime
            return {
                "user_time": utime,
                "system_time": stime,
                "total_time": total,
            }
        except (FileNotFoundError, PermissionError) as e:
            if self.log:
                self.log.debug(
                    f"ProcessTreeTracker: cannot read /proc/{pid}/stat: {type(e).__name__}: {e}"
                )
            return None
        except (IndexError, ValueError, OSError) as e:
            if self.log:
                self.log.debug(
                    f"ProcessTreeTracker: error parsing cpu stats for pid {pid}: {type(e).__name__}: {e}"
                )
            return None

    def get_io_stats(self, pid: int) -> Optional[dict[str, int]]:
        """Get cumulative I/O byte counters for a single process via /proc/<pid>/io."""
        try:
            with open(f"/proc/{pid}/io", "r") as f:
                content = f.read()
            read_bytes = write_bytes = 0
            for line in content.splitlines():
                if line.startswith("read_bytes:"):
                    read_bytes = int(line.split()[1])
                elif line.startswith("write_bytes:"):
                    write_bytes = int(line.split()[1])
            return {"read_bytes": read_bytes, "write_bytes": write_bytes}
        except (FileNotFoundError, PermissionError) as e:
            if self.log:
                self.log.debug(
                    f"ProcessTreeTracker: cannot read /proc/{pid}/io: {type(e).__name__}: {e}"
                )
            return None
        except (ValueError, OSError) as e:
            if self.log:
                self.log.debug(
                    f"ProcessTreeTracker: error parsing io stats for pid {pid}: {type(e).__name__}: {e}"
                )
            return None

    def get_memory_stats(self, pid: int) -> Optional[dict[str, int]]:
        """Get memory statistics for a single process."""
        try:
            with open(f"/proc/{pid}/status", "r") as f:
                status = f.read()
            rss_kb = 0
            vms_kb = 0
            for line in status.splitlines():
                if line.startswith("VmRSS:"):
                    rss_kb = int(line.split()[1])
                elif line.startswith("VmSize:"):
                    vms_kb = int(line.split()[1])
            return {"rss_bytes": rss_kb * 1024, "vms_bytes": vms_kb * 1024}
        except (FileNotFoundError, PermissionError) as e:
            if self.log:
                self.log.debug(
                    f"ProcessTreeTracker: cannot read /proc/{pid}/status: {type(e).__name__}: {e}"
                )
            return None
        except (ValueError, OSError) as e:
            if self.log:
                self.log.debug(
                    f"ProcessTreeTracker: error parsing memory stats for pid {pid}: {type(e).__name__}: {e}"
                )
            return None

    def aggregate_tree_stats(
        self, pids: list[int], include_children_time: bool = True
    ) -> dict[str, Any]:
        """Aggregate CPU, memory, and I/O stats across process tree.

        include_children_time: fold every process's cutime/cstime (CPU time
        of its already-reaped children) into the total. Right when the tree
        *is* the unit of work, wrong when monitoring a process whose children
        are separately accounted for, such as a coordinator that spawns
        snippets.

        The rates are differences of cumulative counters, so the total has to
        stay cumulative as processes come and go. When a process exits, the
        kernel moves its CPU time into its parent's cutime/cstime; counting
        that for the root only meant a grandchild's time vanished from the
        total when it exited and came back all at once when its parent did,
        which showed up as one sample of thousands of percent CPU. Counting it
        for every process keeps the time in the total throughout.

        ``pids`` must list parents before their children, as
        get_process_tree() does: read in that order, a child reaped mid-pass
        is at worst missed for one sample, never counted twice.
        """
        current_time = time.time()
        total_cpu_time = 0
        total_rss = 0
        total_vms = 0
        total_read_bytes = 0
        total_write_bytes = 0
        active_pids = 0

        root_pid = pids[0] if pids else None
        for pid in pids:
            cpu_stats = self.get_cpu_stats(
                pid,
                include_children_time=include_children_time,
            )
            if cpu_stats:
                total_cpu_time += cpu_stats["total_time"]
                active_pids += 1
            mem_stats = self.get_memory_stats(pid)
            if mem_stats:
                total_rss += mem_stats["rss_bytes"]
                total_vms += mem_stats["vms_bytes"]
            io_stats = self.get_io_stats(pid)
            if io_stats:
                total_read_bytes += io_stats["read_bytes"]
                total_write_bytes += io_stats["write_bytes"]

        cpu_percent = 0.0
        io_read_mb_s = 0.0
        io_write_mb_s = 0.0
        if pids and pids[0] in self._last_sample_time:
            time_delta = current_time - self._last_sample_time[pids[0]]
            if time_delta > 0:
                cpu_delta = total_cpu_time - self._last_cpu_time.get(
                    pids[0], total_cpu_time
                )
                if cpu_delta > 0:
                    cpu_percent = (cpu_delta / time_delta) * 100.0
                last_read, last_write = self._last_io_bytes.get(
                    pids[0], (total_read_bytes, total_write_bytes)
                )
                io_read_mb_s = max(
                    0.0, (total_read_bytes - last_read) / time_delta
                ) / (1024**2)
                io_write_mb_s = max(
                    0.0, (total_write_bytes - last_write) / time_delta
                ) / (1024**2)

        if pids:
            # The baselines only ever move up. A total can still dip for one
            # sample (a process that exited but is not reaped yet, or one that
            # went away mid-pass); lowering the baseline to follow it would
            # report the recovery as a burst of work that never happened.
            last_read, last_write = self._last_io_bytes.get(pids[0], (0, 0))
            self._last_cpu_time[pids[0]] = max(
                total_cpu_time, self._last_cpu_time.get(pids[0], 0)
            )
            self._last_io_bytes[pids[0]] = (
                max(total_read_bytes, last_read),
                max(total_write_bytes, last_write),
            )
            self._last_sample_time[pids[0]] = current_time

        return {
            "cpu_percent": cpu_percent,
            "memory_rss_mb": total_rss / (1024**2),
            "memory_vms_mb": total_vms / (1024**2),
            "io_read_mb_s": io_read_mb_s,
            "io_write_mb_s": io_write_mb_s,
            "process_count": active_pids,
        }


class GPUMonitor:
    """Monitor GPU utilization, memory, and power.

    Supports NVIDIA GPUs via pynvml and AMD GPUs via rocm-smi.
    """

    def __init__(self, log=None):
        """Initialize GPU monitor and detect GPU vendor.

        Args:
            log: Optional Python logger for debug output
        """
        self.log = log
        self.vendor = None
        self.backend = None
        self._initialized = False
        self.device_names: list[str] = []

        self.vendor = self._detect_gpu_vendor()

        if self.vendor == "nvidia":
            self._init_nvidia()
        elif self.vendor == "amd":
            self._init_amd()
        elif self.log:
            self.log.info(
                "GPUMonitor: no GPU vendor detected (nvidia-smi/rocm-smi not found or no devices)"
            )

    def _detect_gpu_vendor(self) -> Optional[str]:
        """Detect GPU vendor (NVIDIA or AMD)."""
        # nvmlInit() here is the one persistent init; _init_nvidia() reuses it
        try:
            pynvml.nvmlInit()
            device_count = pynvml.nvmlDeviceGetCount()
            if device_count > 0:
                if self.log:
                    self.log.info(
                        f"GPUMonitor: detected {device_count} NVIDIA device(s)"
                    )
                return "nvidia"
            # No devices — shut down cleanly
            pynvml.nvmlShutdown()
            if self.log:
                self.log.info(
                    "GPUMonitor: pynvml initialized but no NVIDIA devices found"
                )
        except pynvml.NVMLError as e:
            if self.log:
                self.log.info(f"GPUMonitor: pynvml init failed: {e}")
        except (OSError, AttributeError) as e:
            if self.log:
                self.log.info(
                    f"GPUMonitor: pynvml unavailable: {type(e).__name__}: {e}"
                )

        try:
            result = subprocess.run(
                ["rocm-smi", "--showid"], capture_output=True, timeout=2
            )
            if result.returncode == 0 and result.stdout:
                if self.log:
                    self.log.info("GPUMonitor: detected AMD GPU via rocm-smi")
                return "amd"
        except FileNotFoundError:
            if self.log:
                self.log.debug("GPUMonitor: rocm-smi not found")
        except subprocess.TimeoutExpired:
            if self.log:
                self.log.debug("GPUMonitor: rocm-smi timed out")

        return None

    def _init_nvidia(self):
        """Mark NVIDIA backend as ready.

        nvmlInit() was already called in _detect_gpu_vendor; just verify
        the session is live before marking initialized.
        """
        try:
            device_count = (
                pynvml.nvmlDeviceGetCount()
            )  # confirms session is live
            self.device_names = self._get_nvidia_device_names(device_count)
            self.backend = "pynvml"
            self._initialized = True
            if self.log:
                self.log.info(
                    "GPUMonitor: NVIDIA backend ready"
                    + (
                        f" ({'+'.join(self.device_names)})"
                        if self.device_names
                        else ""
                    )
                )
        except (pynvml.NVMLError, OSError, AttributeError) as e:
            self.backend = None
            self._initialized = False
            if self.log:
                self.log.info(
                    f"GPUMonitor: NVIDIA backend init failed: {type(e).__name__}: {e}"
                )

    def _init_amd(self):
        """Initialize AMD GPU monitoring via rocm-smi.

        Vendor detection already confirmed rocm-smi is present and responsive,
        so just mark the backend as ready.
        """
        self.backend = "rocm-smi"
        self.device_names = self._get_amd_device_names()
        self._initialized = True
        if self.log:
            self.log.info("GPUMonitor: AMD backend ready")

    def get_gpu_stats(self) -> list[dict[str, Any]]:
        """Get GPU statistics for all devices."""
        if not self._initialized:
            return []
        if self.backend == "pynvml":
            return self._get_nvidia_stats()
        elif self.backend == "rocm-smi":
            return self._get_amd_stats()
        return []

    def _get_nvidia_stats(self) -> list[dict[str, Any]]:
        """Get NVIDIA GPU stats via pynvml."""
        gpu_stats = []
        try:
            device_count = pynvml.nvmlDeviceGetCount()
            for i in range(device_count):
                handle = pynvml.nvmlDeviceGetHandleByIndex(i)
                util = pynvml.nvmlDeviceGetUtilizationRates(handle)
                mem_info = pynvml.nvmlDeviceGetMemoryInfo(handle)

                try:
                    power_w = pynvml.nvmlDeviceGetPowerUsage(handle) / 1000.0
                except (pynvml.NVMLError, AttributeError) as e:
                    if self.log:
                        self.log.debug(
                            f"GPUMonitor: power query failed for device {i}: {e}"
                        )
                    power_w = None

                try:
                    temp = pynvml.nvmlDeviceGetTemperature(
                        handle, pynvml.NVML_TEMPERATURE_GPU
                    )
                except (pynvml.NVMLError, AttributeError) as e:
                    if self.log:
                        self.log.debug(
                            f"GPUMonitor: temperature query failed for device {i}: {e}"
                        )
                    temp = None

                stats = {
                    "device": i,
                    "utilization_pct": float(util.gpu),
                    "memory_used_mb": mem_info.used / (1024**2),
                    "memory_total_mb": mem_info.total / (1024**2),
                }
                if power_w is not None:
                    stats["power_w"] = power_w
                if temp is not None:
                    stats["temperature_c"] = temp
                try:
                    stats["power_limit_w"] = (
                        pynvml.nvmlDeviceGetEnforcedPowerLimit(handle) / 1000.0
                    )
                except (pynvml.NVMLError, AttributeError):
                    pass

                gpu_stats.append(stats)

        except (pynvml.NVMLError, AttributeError, ValueError, IndexError) as e:
            if self.log:
                self.log.debug(
                    f"GPUMonitor: NVIDIA stats query failed: {type(e).__name__}: {e}"
                )

        return gpu_stats

    def _get_nvidia_device_names(self, device_count: int) -> list[str]:
        """Get NVIDIA device model names via pynvml.

        Queried once at init rather than per sample: the model name never
        changes during a run, and it is reported only in the final summary.
        """
        names = []
        for i in range(device_count):
            try:
                name = pynvml.nvmlDeviceGetName(
                    pynvml.nvmlDeviceGetHandleByIndex(i)
                )
            except (pynvml.NVMLError, AttributeError) as e:
                if self.log:
                    self.log.debug(
                        f"GPUMonitor: name query failed for device {i}: {e}"
                    )
                continue
            if isinstance(name, bytes):
                name = name.decode("utf-8", "replace")
            name = name.strip()
            if name:
                names.append(name)
        return names

    def _get_amd_stats(self) -> list[dict[str, Any]]:
        """Get AMD GPU stats via rocm-smi. Not yet implemented."""
        return []

    def _get_amd_device_names(self) -> list[str]:
        """Get AMD device model names via rocm-smi. Not yet implemented."""
        return []

    def cleanup(self):
        """Cleanup GPU monitoring resources."""
        if self.backend == "pynvml":
            try:
                pynvml.nvmlShutdown()
            except (pynvml.NVMLError, AttributeError) as e:
                if self.log:
                    self.log.debug(f"GPUMonitor: nvmlShutdown failed: {e}")


class ResourceMonitor:
    """Main resource monitoring coordinator.

    Samples CPU/memory/GPU metrics at regular intervals in a background thread
    and provides summary statistics.
    """

    def __init__(
        self,
        enable_gpu: bool = False,
        log=None,
        flush_path: Optional[str] = None,
        flush_interval: float = 60.0,
        carbon_role: Optional[str] = None,
    ):
        """Initialize resource monitor.

        Args:
            enable_gpu: Enable GPU monitoring if True
            log: Optional Python logger (e.g. PypeLogger.log) for debug output
            flush_path: If set, periodically write current samples to this path
                        (overwrites; same format as the final write in snippets.py).
            flush_interval: Seconds between periodic flushes (default: 60).
            carbon_role: ``"coordinator"`` refreshes carbon intensity as soon as
                         a checkpoint opens; ``"worker"`` waits out a grace
                         period first, so a live coordinator is always the one
                         that calls the API; ``"follower"`` never calls it at
                         all, for cloud instances whose cache is seeded by the
                         coordinator.  None takes ``PYPE_CARBON_ROLE``, which
                         is how a cloud queue declares the role of the
                         instance it created.  Nobody checks anybody.
        """
        self.enable_gpu = enable_gpu
        self.log = log
        self.flush_path = flush_path
        self.flush_interval = flush_interval

        self.carbon_region: Optional[str] = PYPE_CARBON_COUNTRY or None
        self.carbon_provider: Optional[str] = PYPE_CO2EQ_SRC or None
        self.carbon_role = carbon_role or PYPE_CARBON_ROLE or "worker"
        self.carbon_cache: Optional[CarbonCache] = (
            CarbonCache(PYPE_CARBON_CACHE, role=self.carbon_role)
            if self.carbon_region
            else None
        )
        self.interval = _DEFAULT_MONITOR_INTERVAL

        self.process_tracker = ProcessTreeTracker(log=log)
        self.gpu_monitor = None
        if enable_gpu:
            self.gpu_monitor = GPUMonitor(log=log)
            if self.log:
                if self.gpu_monitor._initialized:
                    self.log.info(
                        f"ResourceMonitor: GPU ready (vendor={self.gpu_monitor.vendor}, "
                        f"backend={self.gpu_monitor.backend})"
                    )
                else:
                    self.log.info(
                        "ResourceMonitor: GPU monitoring requested but no GPU initialized"
                    )
        elif self.log:
            self.log.debug("ResourceMonitor: GPU monitoring disabled")

        self._monitoring = False
        self._thread = None
        self._stop_event = threading.Event()
        self._root_pid = None
        self._track_tree = True
        self._samples = []
        self._start_time = None
        self._elapsed_offset = 0.0
        self._last_flush_time = 0.0
        self.cpu_model = self._get_cpu_model()

    def _get_cpu_model(self) -> Optional[str]:
        """Get the CPU model name from /proc/cpuinfo.

        Read once at init rather than per sample, mirroring
        GPUMonitor._get_nvidia_device_names: the model name never changes
        during a run. Noisy across chip families with similar performance
        but different name strings — accepted, same tradeoff already made
        for GPU naming.
        """
        try:
            with open("/proc/cpuinfo") as f:
                for line in f:
                    if line.startswith("model name"):
                        return line.split(":", 1)[1].strip()
        except OSError as e:
            if self.log:
                self.log.debug(
                    f"ResourceMonitor: could not read /proc/cpuinfo for CPU model: {e}"
                )
        return None

    def start(
        self,
        pid: int,
        interval: Optional[float] = None,
        track_tree: bool = True,
        previous_samples: Optional[list[dict[str, Any]]] = None,
    ):
        """Start monitoring a process tree.

        Args:
            pid: Root process ID to monitor
            interval: Sampling interval in seconds (overrides env var)
            track_tree: Monitor the whole process tree. Set False to measure
                only *this* process, for a coordinator whose children are
                snippets that already carry their own monitor: counting the
                tree, or the root's reaped-children CPU time, would count the
                same work twice in the pipeline total.
            previous_samples: Samples from an earlier run of the same logical
                process, to continue rather than replace. ``elapsed_seconds``
                resumes from the last one, so it accumulates *monitored* time
                and the gap in between contributes nothing: a coordinator that
                was down consumed nothing while it was down. Absolute
                ``timestamp`` still records real wall-clock on every sample.
        """
        if self._monitoring:
            return

        self._root_pid = pid
        self._track_tree = track_tree
        if interval is not None:
            self.interval = interval

        self._start_time = time.time()
        self._samples = list(previous_samples) if previous_samples else []
        self._elapsed_offset = (
            self._samples[-1].get("elapsed_seconds", 0.0)
            if self._samples
            else 0.0
        )
        self._stop_event.clear()
        self._monitoring = True

        if self.log:
            self.log.info(
                f"ResourceMonitor starting: pid={pid}, interval={self.interval}s, "
                f"gpu={'enabled' if self.gpu_monitor and self.gpu_monitor._initialized else 'disabled'}"
            )

        self._thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self._thread.start()

    def stop(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Stop monitoring and return statistics.

        Returns:
            Tuple of (summary_statistics, samples_list)
        """
        if not self._monitoring:
            return {}, []

        self._stop_event.set()
        self._monitoring = False

        if self._thread:
            self._thread.join(timeout=2.0)

        stats = self._calculate_stats()
        samples = self._samples.copy()

        if self.log:
            self.log.info(
                f"ResourceMonitor stopped: {len(samples)} samples over "
                f"{stats.get('duration_seconds', 0):.1f}s, "
                f"cpu_max={stats.get('cpu_percent_max', 0):.1f}%, "
                f"mem_max={stats.get('memory_rss_mb_max', 0):.1f}MB"
                + (
                    f", gpu_util_max={stats.get('gpu_utilization_max', 0):.1f}%"
                    if "gpu_utilization_max" in stats
                    else ""
                )
            )

        if self.gpu_monitor:
            self.gpu_monitor.cleanup()

        return stats, samples

    def is_running(self) -> bool:
        """Check if monitoring is active."""
        return self._monitoring

    def _monitor_loop(self):
        """Background monitoring loop."""
        while not self._stop_event.is_set():
            try:
                sample = self._collect_sample()
                if sample:
                    self._samples.append(sample)
            except (OSError, ValueError, KeyError, IOError) as e:
                if self.log:
                    self.log.debug(
                        f"ResourceMonitor sample error (skipping): {type(e).__name__}: {e}"
                    )

            # Periodic flush to flush_path if configured
            if self.flush_path:
                now = time.time()
                if now - self._last_flush_time >= self.flush_interval:
                    try:
                        with open(self.flush_path, "w") as f:
                            json.dump(self._samples, f, indent=2)
                        self._last_flush_time = now
                    except (OSError, IOError) as e:
                        if self.log:
                            self.log.debug(
                                f"ResourceMonitor flush error: {type(e).__name__}: {e}"
                            )

            self._stop_event.wait(self.interval)

    def _collect_sample(self) -> Optional[dict[str, Any]]:
        """Collect a single resource sample."""
        if self._root_pid is None:
            return None

        current_time = time.time()
        elapsed = self._elapsed_offset + (current_time - self._start_time)

        if not self.process_tracker.process_exists(self._root_pid):
            if self.log:
                self.log.debug(
                    "ResourceMonitor: root process has exited, stopping sample collection"
                )
            return None

        pids = (
            self.process_tracker.get_process_tree(self._root_pid)
            if self._track_tree
            else [self._root_pid]
        )

        process_stats = self.process_tracker.aggregate_tree_stats(
            pids, include_children_time=self._track_tree
        )

        sample = {
            "timestamp": current_time,
            "elapsed_seconds": elapsed,
            "cpu_percent": process_stats["cpu_percent"],
            "memory_rss_mb": process_stats["memory_rss_mb"],
            "memory_vms_mb": process_stats["memory_vms_mb"],
            "io_read_mb_s": process_stats["io_read_mb_s"],
            "io_write_mb_s": process_stats["io_write_mb_s"],
            "process_count": process_stats["process_count"],
        }

        if self.gpu_monitor:
            gpu_stats = self.gpu_monitor.get_gpu_stats()
            if gpu_stats:
                sample["gpu_devices"] = gpu_stats

        if self.carbon_cache is not None:
            try:
                intensity = self.carbon_cache.get_current(
                    self.carbon_region,
                    provider=self.carbon_provider,
                    entsoe_api_key=ENTSOE_API_KEY,
                    electricity_maps_api_key=ELECTRICITY_MAPS_API_KEY,
                )
                if intensity is not None:
                    sample["co2_g_per_kwh"] = intensity.value
                    # How good the number is travels with it: a summary that
                    # cannot tell a measurement from a day-ahead forecast
                    # reports one number of unknown provenance.  Samples
                    # written before this existed have no key and are counted
                    # as "unknown".
                    sample["co2_kind"] = intensity.kind
            except Exception as e:
                # Carbon must never break resource monitoring, but a silent
                # failure here is what made a whole month of runs report the
                # flat fallback without anyone noticing.
                if self.log:
                    self.log.warning(
                        f"ResourceMonitor: carbon intensity lookup failed "
                        f"({type(e).__name__}: {e}); sample has no intensity"
                    )

        return sample

    def _sample_is_stalled(
        self, s: dict[str, Any], has_gpu: bool, start_rss: float
    ) -> bool:
        """Return True if sample ``s`` meets all stall conditions relative to ``start_rss``."""
        if s.get("cpu_percent", 0.0) >= _STALL_CPU_PCT:
            return False
        if (
            abs(s.get("memory_rss_mb", 0.0) - start_rss)
            >= _STALL_MEMORY_DELTA_MB
        ):
            return False
        if has_gpu and "gpu_devices" in s:
            gpu_utils = [
                d.get("utilization_pct", 0.0) for d in s["gpu_devices"]
            ]
            if gpu_utils and max(gpu_utils) >= _STALL_GPU_PCT:
                return False
        return True

    def _calculate_stall_stats(self) -> dict[str, Any]:
        """Detect stall episodes from the collected samples.

        A stall is a consecutive run of samples where:
        - RSS change across the run < ``_STALL_MEMORY_DELTA_MB`` (primary)
        - CPU < ``_STALL_CPU_PCT``                                (confirming)
        - GPU utilisation < ``_STALL_GPU_PCT`` when GPU data present

        Only episodes lasting at least ``_STALL_MIN_SECONDS`` are counted.

        Returns a dict with ``stall_ratio``, ``stall_seconds``, and
        ``stall_episodes``, or an empty dict when fewer than 2 samples exist.
        """
        if len(self._samples) < 2:
            return {}

        has_gpu = any("gpu_devices" in s for s in self._samples)
        total_duration = (
            self._samples[-1]["elapsed_seconds"]
            - self._samples[0]["elapsed_seconds"]
        )
        if total_duration <= 0:
            return {}

        stall_seconds = 0.0
        stall_episodes = 0
        stall_start_elapsed = None
        stall_start_rss = 0.0

        for s in self._samples:
            stalled = (
                stall_start_elapsed is not None
                and self._sample_is_stalled(s, has_gpu, stall_start_rss)
            )

            if stall_start_elapsed is None:
                # Not in a stall — start one if CPU is low
                if s.get("cpu_percent", 0.0) < _STALL_CPU_PCT:
                    stall_start_elapsed = s["elapsed_seconds"]
                    stall_start_rss = s.get("memory_rss_mb", 0.0)
            elif not stalled:
                # Stall window ended
                episode_duration = s["elapsed_seconds"] - stall_start_elapsed
                if episode_duration >= _STALL_MIN_SECONDS:
                    stall_seconds += episode_duration
                    stall_episodes += 1
                stall_start_elapsed = None

        # Close any open stall window at the end of the run
        if stall_start_elapsed is not None:
            last = self._samples[-1]
            if self._sample_is_stalled(last, has_gpu, stall_start_rss):
                episode_duration = last["elapsed_seconds"] - stall_start_elapsed
                if episode_duration >= _STALL_MIN_SECONDS:
                    stall_seconds += episode_duration
                    stall_episodes += 1

        return {
            "stall_ratio": (
                round(stall_seconds / total_duration, 4)
                if total_duration > 0
                else 0.0
            ),
            "stall_seconds": round(stall_seconds, 2),
            "stall_episodes": stall_episodes,
        }

    @staticmethod
    def _avg_max(values: list[float], prefix: str) -> dict[str, float]:
        """Return {prefix_avg, prefix_max} for a non-empty list, else {}."""
        if not values:
            return {}
        return {
            f"{prefix}_avg": sum(values) / len(values),
            f"{prefix}_max": max(values),
        }

    def _calculate_stats(self) -> dict[str, Any]:
        """Calculate summary statistics from samples."""
        if not self._samples:
            if self.log:
                self.log.info("ResourceMonitor: no samples collected")
            return {"duration_seconds": 0.0, "sample_count": 0}

        stats = {
            "duration_seconds": self._samples[-1]["elapsed_seconds"],
            "sample_count": len(self._samples),
            **self._avg_max(
                [s["cpu_percent"] for s in self._samples], "cpu_percent"
            ),
            **self._avg_max(
                [s["memory_rss_mb"] for s in self._samples], "memory_rss_mb"
            ),
            **self._avg_max(
                [s["memory_vms_mb"] for s in self._samples], "memory_vms_mb"
            ),
            **self._avg_max(
                [s["io_read_mb_s"] for s in self._samples], "io_read_mb_s"
            ),
            **self._avg_max(
                [s["io_write_mb_s"] for s in self._samples], "io_write_mb_s"
            ),
        }

        if self.cpu_model:
            stats["cpu_model"] = self.cpu_model

        gpu_samples = [
            s["gpu_devices"] for s in self._samples if "gpu_devices" in s
        ]
        if self.gpu_monitor and gpu_samples:
            all_utils, all_mems, all_powers, all_limits = [], [], [], []
            for devices in gpu_samples:
                for device in devices:
                    all_utils.append(device.get("utilization_pct", 0))
                    all_mems.append(device.get("memory_used_mb", 0))
                    if "power_w" in device:
                        all_powers.append(device["power_w"])
                    if "power_limit_w" in device:
                        all_limits.append(device["power_limit_w"])
            stats.update(self._avg_max(all_utils, "gpu_utilization"))
            stats.update(self._avg_max(all_mems, "gpu_memory_mb"))
            stats.update(self._avg_max(all_powers, "gpu_power_w"))
            if all_limits:
                stats["gpu_power_limit_w"] = max(all_limits)
            # Explicit model name, so downstream analysis does not have to
            # fingerprint the card from its power limit.
            if self.gpu_monitor.device_names:
                stats["gpu_name"] = "+".join(
                    sorted(set(self.gpu_monitor.device_names))
                )

        stats.update(self._calculate_stall_stats())
        return stats
