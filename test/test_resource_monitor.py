"""Unit tests for ResourceMonitor module."""

import json
import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock, Mock, mock_open, patch

from pype.utils.resource_monitor import (
    GPUMonitor,
    ProcessTreeTracker,
    ResourceMonitor,
)


class TestProcessTreeTracker(unittest.TestCase):
    """Test ProcessTreeTracker functionality."""

    def setUp(self):
        """Set up test fixtures."""
        self.tracker = ProcessTreeTracker()

    def test_initialization(self):
        """Test ProcessTreeTracker initialization."""
        self.assertIsNotNone(self.tracker._cpu_count)
        self.assertGreater(self.tracker._cpu_count, 0)
        self.assertIsInstance(self.tracker._last_cpu_time, dict)
        self.assertIsInstance(self.tracker._last_sample_time, dict)

    def test_get_process_tree_self(self):
        """Test getting process tree for current process."""
        pid = os.getpid()
        pids = self.tracker.get_process_tree(pid)

        self.assertIn(pid, pids)
        self.assertIsInstance(pids, list)
        self.assertGreater(len(pids), 0)

    def test_get_process_tree_nonexistent(self):
        """Test getting process tree for non-existent PID."""
        # Use a very high PID that likely doesn't exist
        fake_pid = 999999
        pids = self.tracker.get_process_tree(fake_pid)

        # Should return at least the root PID even if it doesn't exist
        self.assertEqual(pids, [fake_pid])

    def test_get_cpu_stats(self):
        """Test getting CPU stats for current process."""
        pid = os.getpid()
        stats = self.tracker.get_cpu_stats(pid)

        self.assertIsNotNone(stats)
        self.assertIn("user_time", stats)
        self.assertIn("system_time", stats)
        self.assertIn("total_time", stats)
        self.assertGreaterEqual(stats["user_time"], 0)
        self.assertGreaterEqual(stats["system_time"], 0)
        self.assertEqual(
            stats["total_time"], stats["user_time"] + stats["system_time"]
        )

    def test_get_cpu_stats_nonexistent(self):
        """Test getting CPU stats for non-existent PID."""
        fake_pid = 999999
        stats = self.tracker.get_cpu_stats(fake_pid)

        self.assertIsNone(stats)

    def test_get_memory_stats(self):
        """Test getting memory stats for current process."""
        pid = os.getpid()
        stats = self.tracker.get_memory_stats(pid)

        self.assertIsNotNone(stats)
        self.assertIn("rss_bytes", stats)
        self.assertIn("vms_bytes", stats)
        self.assertGreater(stats["rss_bytes"], 0)
        self.assertGreater(stats["vms_bytes"], 0)

    def test_get_memory_stats_nonexistent(self):
        """Test getting memory stats for non-existent PID."""
        fake_pid = 999999
        stats = self.tracker.get_memory_stats(fake_pid)

        self.assertIsNone(stats)

    def test_aggregate_tree_stats(self):
        """Test aggregating stats across process tree."""
        pid = os.getpid()
        pids = [pid]

        # First call to establish baseline
        stats1 = self.tracker.aggregate_tree_stats(pids)

        # Do some work
        _ = [i**2 for i in range(100000)]
        time.sleep(0.1)

        # Second call to measure change
        stats2 = self.tracker.aggregate_tree_stats(pids)

        # Verify structure
        self.assertIn("cpu_percent", stats1)
        self.assertIn("memory_rss_mb", stats1)
        self.assertIn("memory_vms_mb", stats1)
        self.assertIn("process_count", stats1)

        # Verify values are reasonable
        self.assertGreaterEqual(stats2["cpu_percent"], 0)
        self.assertGreater(stats2["memory_rss_mb"], 0)
        self.assertGreater(stats2["memory_vms_mb"], 0)
        self.assertEqual(stats2["process_count"], 1)

    def test_cpu_does_not_spike_when_nested_processes_exit(self):
        """A grandchild's CPU time must stay in the tree total as it exits.

        The kernel moves an exiting process's CPU time into its parent's
        cutime. Counted for the root only, a grandchild's time left the total
        when it exited and returned in one sample when its parent did: a tree
        that used one core reported many hundreds of percent, more the longer
        it had run.
        """
        import subprocess

        # root -> intermediate shell -> worker burning one core for 1s. The
        # intermediate outlives the worker, then exits while the root lives on.
        root = subprocess.Popen(
            [
                "bash",
                "-c",
                "bash -c 'timeout 1 sh -c \"while :; do :; done\"; sleep 0.6'; sleep 0.6",
            ]
        )
        try:
            peak = 0.0
            while root.poll() is None:
                pids = self.tracker.get_process_tree(root.pid)
                stats = self.tracker.aggregate_tree_stats(pids)
                peak = max(peak, stats["cpu_percent"])
                time.sleep(0.2)
        finally:
            root.kill()
            root.wait()

        self.assertGreater(peak, 50, "the worker's CPU use was not seen at all")
        # One core is the ceiling; leave room for sampling jitter.
        self.assertLess(peak, 150, f"reported {peak:.0f}% for a single-core tree")

    def test_aggregate_empty_list(self):
        """Test aggregating with empty PID list."""
        stats = self.tracker.aggregate_tree_stats([])

        self.assertEqual(stats["cpu_percent"], 0.0)
        self.assertEqual(stats["memory_rss_mb"], 0.0)
        self.assertEqual(stats["memory_vms_mb"], 0.0)
        self.assertEqual(stats["process_count"], 0)


class TestGPUMonitor(unittest.TestCase):
    """Test GPUMonitor functionality."""

    def test_initialization_no_gpu(self):
        """Test GPUMonitor initialization when no GPU present."""
        monitor = GPUMonitor()

        # Should gracefully handle no GPU
        self.assertIsNotNone(monitor)
        self.assertIn(monitor.vendor, [None, "nvidia", "amd"])

    def test_get_gpu_stats_no_gpu(self):
        """Test getting GPU stats when no GPU present."""
        monitor = GPUMonitor()
        stats = monitor.get_gpu_stats()

        # Should return empty list or valid stats
        self.assertIsInstance(stats, list)

    def test_cleanup_no_gpu(self):
        """Test cleanup when no GPU present."""
        monitor = GPUMonitor()

        # Should not raise exception
        monitor.cleanup()


class TestResourceMonitor(unittest.TestCase):
    """Test ResourceMonitor functionality."""

    def test_initialization(self):
        """Test ResourceMonitor initialization."""
        monitor = ResourceMonitor(enable_gpu=False)

        self.assertIsNotNone(monitor.process_tracker)
        self.assertIsNone(monitor.gpu_monitor)
        self.assertFalse(monitor.is_running())
        self.assertGreater(monitor.interval, 0)

    def test_initialization_with_gpu(self):
        """Test ResourceMonitor initialization with GPU enabled."""
        monitor = ResourceMonitor(enable_gpu=True)

        self.assertIsNotNone(monitor.process_tracker)
        self.assertIsNotNone(monitor.gpu_monitor)
        self.assertFalse(monitor.is_running())

    def test_start_stop(self):
        """Test starting and stopping monitoring."""
        monitor = ResourceMonitor(enable_gpu=False)
        pid = os.getpid()

        monitor.start(pid, interval=0.1)
        self.assertTrue(monitor.is_running())

        time.sleep(0.3)  # Let it collect a few samples

        stats, samples = monitor.stop()
        self.assertFalse(monitor.is_running())

        # Verify we got samples
        self.assertGreater(len(samples), 0)
        self.assertEqual(stats["sample_count"], len(samples))

    def test_stop_without_start(self):
        """Test stopping monitoring without starting."""
        monitor = ResourceMonitor(enable_gpu=False)

        stats, samples = monitor.stop()

        self.assertEqual(stats, {})
        self.assertEqual(samples, [])

    def test_sample_structure(self):
        """Test that samples have the correct structure."""
        monitor = ResourceMonitor(enable_gpu=False)
        pid = os.getpid()

        monitor.start(pid, interval=0.1)
        time.sleep(0.2)
        stats, samples = monitor.stop()

        # Check first sample structure
        if samples:
            sample = samples[0]
            self.assertIn("timestamp", sample)
            self.assertIn("elapsed_seconds", sample)
            self.assertIn("cpu_percent", sample)
            self.assertIn("memory_rss_mb", sample)
            self.assertIn("memory_vms_mb", sample)
            self.assertIn("process_count", sample)

            # Verify types
            self.assertIsInstance(sample["timestamp"], float)
            self.assertIsInstance(sample["elapsed_seconds"], float)
            self.assertGreaterEqual(sample["cpu_percent"], 0)
            self.assertGreater(sample["memory_rss_mb"], 0)

    def test_stats_structure(self):
        """Test that statistics have the correct structure."""
        monitor = ResourceMonitor(enable_gpu=False)
        pid = os.getpid()

        monitor.start(pid, interval=0.1)
        time.sleep(0.3)
        stats, samples = monitor.stop()

        # Check stats structure
        self.assertIn("duration_seconds", stats)
        self.assertIn("sample_count", stats)
        self.assertIn("cpu_percent_avg", stats)
        self.assertIn("cpu_percent_max", stats)
        self.assertIn("memory_rss_mb_avg", stats)
        self.assertIn("memory_rss_mb_max", stats)
        self.assertIn("memory_vms_mb_avg", stats)
        self.assertIn("memory_vms_mb_max", stats)

        # Verify relationships
        self.assertGreaterEqual(
            stats["cpu_percent_max"], stats["cpu_percent_avg"]
        )
        self.assertGreaterEqual(
            stats["memory_rss_mb_max"], stats["memory_rss_mb_avg"]
        )
        self.assertGreaterEqual(
            stats["memory_vms_mb_max"], stats["memory_vms_mb_avg"]
        )

    def test_json_serialization(self):
        """Test that results can be serialized to JSON."""
        monitor = ResourceMonitor(enable_gpu=False)
        pid = os.getpid()

        monitor.start(pid, interval=0.1)
        time.sleep(0.2)
        stats, samples = monitor.stop()

        # Should not raise exception
        stats_json = json.dumps(stats)
        samples_json = json.dumps(samples)

        # Verify we can parse it back
        parsed_stats = json.loads(stats_json)
        parsed_samples = json.loads(samples_json)

        self.assertEqual(stats, parsed_stats)
        self.assertEqual(samples, parsed_samples)

    def test_environment_variable_interval(self):
        """Test that PYPE_MONITOR_INTERVAL is respected."""
        from pype.__config__ import PYPE_MONITOR_INTERVAL as default_interval

        monitor = ResourceMonitor(enable_gpu=False)
        self.assertEqual(monitor.interval, default_interval)

    def test_concurrent_start(self):
        """Test that starting an already running monitor is a no-op."""
        monitor = ResourceMonitor(enable_gpu=False)
        pid = os.getpid()

        monitor.start(pid, interval=0.1)
        thread1 = monitor._thread

        # Try to start again
        monitor.start(pid, interval=0.1)
        thread2 = monitor._thread

        # Should still be the same thread
        self.assertIs(thread1, thread2)

        monitor.stop()


class TestIntegration(unittest.TestCase):
    """Integration tests for the complete monitoring workflow."""

    def test_monitor_with_subprocess(self):
        """Test monitoring a process that spawns subprocesses."""
        import subprocess

        monitor = ResourceMonitor(enable_gpu=False)
        monitor.start(os.getpid(), interval=0.1)

        # Spawn a subprocess
        proc = subprocess.Popen(
            ["python3", "-c", "import time; time.sleep(0.3)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        time.sleep(0.5)
        proc.wait()

        stats, samples = monitor.stop()

        # Check if we captured multiple processes at some point
        max_procs = max(s.get("process_count", 0) for s in samples)

        # We should see at least 1 process (might see 2 if child caught)
        self.assertGreaterEqual(max_procs, 1)

    def test_monitor_memory_growth(self):
        """Test that monitoring captures memory growth."""
        monitor = ResourceMonitor(enable_gpu=False)
        monitor.start(os.getpid(), interval=0.05)

        # Allocate memory
        data = []
        for i in range(10):
            data.append([0] * 100000)
            time.sleep(0.05)

        stats, samples = monitor.stop()

        # Memory should have increased
        if len(samples) > 1:
            initial_mem = samples[0]["memory_rss_mb"]
            final_mem = samples[-1]["memory_rss_mb"]

            # Should see some memory increase (though Python's GC may complicate this)
            self.assertGreaterEqual(final_mem, initial_mem * 0.9)


if __name__ == "__main__":
    unittest.main()
