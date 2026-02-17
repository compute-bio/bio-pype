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
from typing import Any, Dict, List, Optional, Tuple

# Optional GPU support - use official nvidia-ml-py package
# Package name: nvidia-ml-py (replaces deprecated pynvml)
# Install with: pip install nvidia-ml-py
# Import name is still 'pynvml' for backward compatibility
try:
    import pynvml

    PYNVML_AVAILABLE = True
except ImportError:
    PYNVML_AVAILABLE = False


class ProcessTreeTracker:
    """Track CPU and memory usage for a process tree via /proc filesystem.

    Recursively traverses the process tree starting from a root PID and aggregates
    CPU/memory metrics across all descendants. This captures the full resource
    footprint of snippet wrappers that spawn child processes.
    """

    def __init__(self):
        """Initialize process tree tracker."""
        # Track CPU time baseline for percentage calculation
        self._last_cpu_time = {}
        self._last_sample_time = {}
        # System CPU count for normalization
        try:
            self._cpu_count = os.cpu_count() or 1
        except (AttributeError, OSError):
            # os.cpu_count() may not be available or may fail on some systems
            self._cpu_count = 1

    def get_process_tree(self, root_pid: int) -> List[int]:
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
                # Recursive traversal
                pids.extend(self.get_process_tree(child_pid))
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            # Process may have exited during traversal
            pass

        return pids

    def _read_children(self, pid: int) -> List[int]:
        """Read child PIDs from /proc/<pid>/task/*/children.

        Args:
            pid: Process ID

        Returns:
            List of child PIDs
        """
        children = []

        try:
            task_dir = f"/proc/{pid}/task"
            if not os.path.isdir(task_dir):
                return children

            # Read children file for each thread
            for tid in os.listdir(task_dir):
                children_file = os.path.join(task_dir, tid, "children")
                if os.path.isfile(children_file):
                    with open(children_file, "r") as f:
                        content = f.read().strip()
                        if content:
                            # Children file contains space-separated PIDs
                            child_pids = [int(p) for p in content.split()]
                            children.extend(child_pids)

            # Remove duplicates
            children = list(set(children))

        except (FileNotFoundError, PermissionError, ValueError, OSError):
            pass

        return children

    def get_cpu_stats(self, pid: int) -> Optional[Dict[str, float]]:
        """Get CPU time statistics for a single process.

        Args:
            pid: Process ID

        Returns:
            Dict with user_time, system_time, total_time (in seconds), or None
        """
        try:
            with open(f"/proc/{pid}/stat", "r") as f:
                stat = f.read().split()

            # Fields: utime=13, stime=14, cutime=15, cstime=16 (0-indexed)
            utime = int(stat[13]) / os.sysconf(os.sysconf_names["SC_CLK_TCK"])
            stime = int(stat[14]) / os.sysconf(os.sysconf_names["SC_CLK_TCK"])

            return {
                "user_time": utime,
                "system_time": stime,
                "total_time": utime + stime,
            }

        except (FileNotFoundError, PermissionError, IndexError, ValueError, OSError):
            return None

    def get_memory_stats(self, pid: int) -> Optional[Dict[str, int]]:
        """Get memory statistics for a single process.

        Args:
            pid: Process ID

        Returns:
            Dict with rss_bytes, vms_bytes, or None
        """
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

        except (FileNotFoundError, PermissionError, ValueError, OSError):
            return None

    def aggregate_tree_stats(self, pids: List[int]) -> Dict[str, Any]:
        """Aggregate CPU and memory stats across process tree.

        Args:
            pids: List of PIDs to aggregate

        Returns:
            Dict with aggregated metrics:
                - cpu_percent: Current CPU usage percentage (0-100*cpu_count)
                - memory_rss_mb: Resident set size in MB
                - memory_vms_mb: Virtual memory size in MB
                - process_count: Number of processes in tree
        """
        current_time = time.time()
        total_cpu_time = 0
        total_rss = 0
        total_vms = 0
        active_pids = 0

        for pid in pids:
            # Get CPU stats
            cpu_stats = self.get_cpu_stats(pid)
            if cpu_stats:
                total_cpu_time += cpu_stats["total_time"]
                active_pids += 1

            # Get memory stats
            mem_stats = self.get_memory_stats(pid)
            if mem_stats:
                total_rss += mem_stats["rss_bytes"]
                total_vms += mem_stats["vms_bytes"]

        # Calculate CPU percentage
        cpu_percent = 0.0
        if pids and pids[0] in self._last_cpu_time:
            # Delta time
            time_delta = current_time - self._last_sample_time[pids[0]]
            cpu_delta = total_cpu_time - self._last_cpu_time[pids[0]]

            if time_delta > 0:
                # CPU percentage (can exceed 100% on multi-core systems)
                cpu_percent = (cpu_delta / time_delta) * 100.0

        # Store for next calculation
        if pids:
            self._last_cpu_time[pids[0]] = total_cpu_time
            self._last_sample_time[pids[0]] = current_time

        return {
            "cpu_percent": cpu_percent,
            "memory_rss_mb": total_rss / (1024**2),
            "memory_vms_mb": total_vms / (1024**2),
            "process_count": active_pids,
        }


class GPUMonitor:
    """Monitor GPU utilization, memory, and power.

    Supports NVIDIA GPUs via pynvml and AMD GPUs via rocm-smi.
    Gracefully handles missing GPU drivers or libraries.
    """

    def __init__(self):
        """Initialize GPU monitor and detect GPU vendor."""
        self.vendor = None
        self.backend = None
        self._initialized = False

        # Detect GPU vendor
        self.vendor = self._detect_gpu_vendor()

        if self.vendor == "nvidia":
            self._init_nvidia()
        elif self.vendor == "amd":
            self._init_amd()

    def _detect_gpu_vendor(self) -> Optional[str]:
        """Detect GPU vendor (NVIDIA or AMD).

        Returns:
            "nvidia", "amd", or None
        """
        # Check for NVIDIA
        if PYNVML_AVAILABLE:
            try:
                pynvml.nvmlInit()
                device_count = pynvml.nvmlDeviceGetCount()
                if device_count > 0:
                    return "nvidia"
            except (pynvml.NVMLError, OSError, AttributeError):
                # pynvml may fail if driver not present or misconfigured
                pass

        # Check for AMD
        try:
            result = subprocess.run(
                ["rocm-smi", "--showid"], capture_output=True, timeout=2
            )
            if result.returncode == 0 and result.stdout:
                return "amd"
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass

        return None

    def _init_nvidia(self):
        """Initialize NVIDIA GPU monitoring via pynvml."""
        if not PYNVML_AVAILABLE:
            return

        try:
            pynvml.nvmlInit()
            self.backend = "pynvml"
            self._initialized = True
        except (pynvml.NVMLError, OSError, AttributeError):
            # Initialization may fail if driver not present or misconfigured
            self.backend = None
            self._initialized = False

    def _init_amd(self):
        """Initialize AMD GPU monitoring via rocm-smi."""
        # Verify rocm-smi is available
        try:
            result = subprocess.run(
                ["rocm-smi", "--showid"], capture_output=True, timeout=2
            )
            if result.returncode == 0:
                self.backend = "rocm-smi"
                self._initialized = True
        except (FileNotFoundError, subprocess.TimeoutExpired):
            self.backend = None
            self._initialized = False

    def get_gpu_stats(self) -> List[Dict[str, Any]]:
        """Get GPU statistics for all devices.

        Returns:
            List of dicts, one per GPU device:
                - device: Device index
                - utilization_pct: GPU utilization (0-100)
                - memory_used_mb: GPU memory used in MB
                - memory_total_mb: Total GPU memory in MB
                - power_w: Power draw in watts (if available)
                - temperature_c: Temperature in Celsius (if available)
        """
        if not self._initialized:
            return []

        if self.backend == "pynvml":
            return self._get_nvidia_stats()
        elif self.backend == "rocm-smi":
            return self._get_amd_stats()

        return []

    def _get_nvidia_stats(self) -> List[Dict[str, Any]]:
        """Get NVIDIA GPU stats via pynvml."""
        gpu_stats = []

        try:
            device_count = pynvml.nvmlDeviceGetCount()

            for i in range(device_count):
                handle = pynvml.nvmlDeviceGetHandleByIndex(i)

                # Utilization
                util = pynvml.nvmlDeviceGetUtilizationRates(handle)

                # Memory
                mem_info = pynvml.nvmlDeviceGetMemoryInfo(handle)

                # Power (optional)
                try:
                    power_mw = pynvml.nvmlDeviceGetPowerUsage(handle)
                    power_w = power_mw / 1000.0
                except (pynvml.NVMLError, AttributeError):
                    # Power monitoring may not be supported on this GPU
                    power_w = None

                # Temperature (optional)
                try:
                    temp = pynvml.nvmlDeviceGetTemperature(
                        handle, pynvml.NVML_TEMPERATURE_GPU
                    )
                except (pynvml.NVMLError, AttributeError):
                    # Temperature monitoring may not be supported on this GPU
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

                gpu_stats.append(stats)

        except (pynvml.NVMLError, AttributeError, ValueError, IndexError):
            # GPU query may fail if device not accessible or API call unsupported
            pass

        return gpu_stats

    def _get_amd_stats(self) -> List[Dict[str, Any]]:
        """Get AMD GPU stats via rocm-smi."""
        gpu_stats = []

        try:
            # Query rocm-smi for utilization and memory
            result = subprocess.run(
                ["rocm-smi", "--showuse", "--showmeminfo", "vram"],
                capture_output=True,
                text=True,
                timeout=2,
            )

            if result.returncode == 0:
                # Parse rocm-smi output (format varies by version)
                # This is a simplified parser - may need adjustment
                lines = result.stdout.splitlines()
                # TODO: Implement AMD parsing if needed
                # For now, return empty as AMD support is optional
                pass

        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass

        return gpu_stats

    def cleanup(self):
        """Cleanup GPU monitoring resources."""
        if self.backend == "pynvml" and PYNVML_AVAILABLE:
            try:
                pynvml.nvmlShutdown()
            except (pynvml.NVMLError, AttributeError):
                # Shutdown may fail if already shutdown or not initialized
                pass


class ResourceMonitor:
    """Main resource monitoring coordinator.

    Samples CPU/memory/GPU metrics at regular intervals in a background thread
    and provides summary statistics.
    """

    def __init__(self, enable_gpu: bool = False):
        """Initialize resource monitor.

        Args:
            enable_gpu: Enable GPU monitoring if True
        """
        self.enable_gpu = enable_gpu
        self.interval = float(os.environ.get("PYPE_MONITOR_INTERVAL", "1.0"))

        # Components
        self.process_tracker = ProcessTreeTracker()
        self.gpu_monitor = GPUMonitor() if enable_gpu else None

        # Monitoring state
        self._monitoring = False
        self._thread = None
        self._stop_event = threading.Event()
        self._root_pid = None
        self._samples = []
        self._start_time = None

    def start(self, pid: int, interval: Optional[float] = None):
        """Start monitoring a process tree.

        Args:
            pid: Root process ID to monitor
            interval: Sampling interval in seconds (overrides env var)
        """
        if self._monitoring:
            return

        self._root_pid = pid
        if interval is not None:
            self.interval = interval

        self._start_time = time.time()
        self._samples = []
        self._stop_event.clear()
        self._monitoring = True

        # Start monitoring thread
        self._thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self._thread.start()

    def stop(self) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        """Stop monitoring and return statistics.

        Returns:
            Tuple of (summary_statistics, samples_list)
        """
        if not self._monitoring:
            return {}, []

        # Signal thread to stop
        self._stop_event.set()
        self._monitoring = False

        # Wait for thread to finish
        if self._thread:
            self._thread.join(timeout=2.0)

        # Calculate statistics
        stats = self._calculate_stats()
        samples = self._samples.copy()

        # Cleanup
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
            except (OSError, ValueError, KeyError, IOError):
                # Sampling may fail due to process exits, permission errors, or file issues
                # Continue monitoring but skip this sample
                pass

            # Wait for next interval
            self._stop_event.wait(self.interval)

    def _collect_sample(self) -> Optional[Dict[str, Any]]:
        """Collect a single resource sample.

        Returns:
            Dict with timestamp and resource metrics, or None on error
        """
        if self._root_pid is None:
            return None

        current_time = time.time()
        elapsed = current_time - self._start_time

        # Get process tree
        pids = self.process_tracker.get_process_tree(self._root_pid)

        if not pids:
            # Root process may have exited
            return None

        # Aggregate CPU/memory
        process_stats = self.process_tracker.aggregate_tree_stats(pids)

        sample = {
            "timestamp": current_time,
            "elapsed_seconds": elapsed,
            "cpu_percent": process_stats["cpu_percent"],
            "memory_rss_mb": process_stats["memory_rss_mb"],
            "memory_vms_mb": process_stats["memory_vms_mb"],
            "process_count": process_stats["process_count"],
        }

        # Add GPU stats if enabled
        if self.gpu_monitor:
            gpu_stats = self.gpu_monitor.get_gpu_stats()
            if gpu_stats:
                sample["gpu_devices"] = gpu_stats

        return sample

    def _calculate_stats(self) -> Dict[str, Any]:
        """Calculate summary statistics from samples.

        Returns:
            Dict with aggregated metrics (avg, max, etc.)
        """
        if not self._samples:
            return {"duration_seconds": 0.0, "sample_count": 0}

        # Extract metrics
        cpu_values = [s["cpu_percent"] for s in self._samples]
        rss_values = [s["memory_rss_mb"] for s in self._samples]
        vms_values = [s["memory_vms_mb"] for s in self._samples]

        stats = {
            "duration_seconds": self._samples[-1]["elapsed_seconds"],
            "sample_count": len(self._samples),
            "cpu_percent_avg": sum(cpu_values) / len(cpu_values),
            "cpu_percent_max": max(cpu_values),
            "memory_rss_mb_avg": sum(rss_values) / len(rss_values),
            "memory_rss_mb_max": max(rss_values),
            "memory_vms_mb_avg": sum(vms_values) / len(vms_values),
            "memory_vms_mb_max": max(vms_values),
        }

        # Add GPU stats if available
        if self.gpu_monitor and any("gpu_devices" in s for s in self._samples):
            gpu_samples = [
                s["gpu_devices"] for s in self._samples if "gpu_devices" in s
            ]

            if gpu_samples:
                # Aggregate across all devices and samples
                all_utils = []
                all_mems = []
                all_powers = []

                for sample_devices in gpu_samples:
                    for device in sample_devices:
                        all_utils.append(device.get("utilization_pct", 0))
                        all_mems.append(device.get("memory_used_mb", 0))
                        if "power_w" in device:
                            all_powers.append(device["power_w"])

                if all_utils:
                    stats["gpu_utilization_avg"] = sum(all_utils) / len(all_utils)
                    stats["gpu_utilization_max"] = max(all_utils)

                if all_mems:
                    stats["gpu_memory_mb_avg"] = sum(all_mems) / len(all_mems)
                    stats["gpu_memory_mb_max"] = max(all_mems)

                if all_powers:
                    stats["gpu_power_w_avg"] = sum(all_powers) / len(all_powers)
                    stats["gpu_power_w_max"] = max(all_powers)

        return stats
