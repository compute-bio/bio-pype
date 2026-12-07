"""Tests for resource_matcher GPU partition selection and validation.

Tests the bug fixes for GPU jobs being silently routed to non-GPU partitions.
"""

import io
import sys
import unittest

from pype.utils.resource_matcher import (
    ComputeTargetConfig,
    ComputeTargetLimits,
    ResourceMatcher,
)


def _make_config(partitions_dict):
    """Create a ComputeTargetConfig from a simplified dict.

    Args:
        partitions_dict: Dict of {name: {max_cpus, max_gpus, max_mem_gb, max_time}}
    """
    partitions = {}
    for name, info in partitions_dict.items():
        partitions[name] = ComputeTargetLimits(
            name=name,
            max_cpus=info.get("max_cpus", 256),
            max_mem_gb=info.get("max_mem_gb", 2000.0),
            max_time_seconds=info.get("max_time_seconds", 86400.0),
            max_gpus=info.get("max_gpus", 0),
            raw_max_time=info.get("raw_max_time", "1-00:00:00"),
        )
    return ComputeTargetConfig(partitions)


class TestEmptyConfigGPUWarning(unittest.TestCase):
    """Test that empty config warns when GPU is requested."""

    def test_empty_config_gpu_request_prints_warning(self):
        """Flaw 1: select_partition with empty config and GPU > 0 should warn."""
        config = ComputeTargetConfig()  # Empty config
        matcher = ResourceMatcher(config, default_partition="default_part")

        requirements = {"ncpu": 8, "mem": "16G", "time": "1:00:00", "gpu": 1}

        captured = io.StringIO()
        sys.stdout = captured
        try:
            partition, adjusted = matcher.select_partition(requirements)
        finally:
            sys.stdout = sys.__stdout__

        output = captured.getvalue()
        self.assertIn("WARNING", output)
        self.assertIn("No partition config loaded", output)
        self.assertIn("GPU", output)
        self.assertIn("PYPE_QUEUE_PARTITIONS_CONFIG", output)

        # Should still return default partition and unchanged requirements
        self.assertEqual(partition, "default_part")
        self.assertEqual(adjusted["gpu"], 1)

    def test_empty_config_no_gpu_no_warning(self):
        """Empty config with CPU-only job should NOT warn about GPU."""
        config = ComputeTargetConfig()
        matcher = ResourceMatcher(config, default_partition="default_part")

        requirements = {"ncpu": 8, "mem": "16G", "time": "1:00:00", "gpu": 0}

        captured = io.StringIO()
        sys.stdout = captured
        try:
            partition, adjusted = matcher.select_partition(requirements)
        finally:
            sys.stdout = sys.__stdout__

        output = captured.getvalue()
        self.assertNotIn("WARNING", output)
        self.assertEqual(partition, "default_part")


class TestGPUPartitionSelection(unittest.TestCase):
    """Test that GPU jobs are correctly routed to GPU partitions."""

    def setUp(self):
        """Create a config with both GPU and CPU partitions."""
        self.config = _make_config(
            {
                "normal_prio": {
                    "max_cpus": 256,
                    "max_gpus": 0,
                    "max_mem_gb": 2200.0,
                    "max_time_seconds": 86400.0,
                    "raw_max_time": "1-00:00:00",
                },
                "no_job_limit": {
                    "max_cpus": 256,
                    "max_gpus": 0,
                    "max_mem_gb": 2200.0,
                    "max_time_seconds": 172800.0,
                    "raw_max_time": "2-00:00:00",
                },
                "gpu": {
                    "max_cpus": 256,
                    "max_gpus": 2,
                    "max_mem_gb": 1000.0,
                    "max_time_seconds": 86400.0,
                    "raw_max_time": "1-00:00:00",
                },
            }
        )
        self.matcher = ResourceMatcher(
            self.config, default_partition="no_job_limit"
        )

    def test_gpu_job_selects_gpu_partition(self):
        """GPU job should select the 'gpu' partition."""
        requirements = {
            "ncpu": 16,
            "mem": "250G",
            "time": "1-00:00:00",
            "gpu": 1,
        }

        captured = io.StringIO()
        sys.stdout = captured
        try:
            partition, adjusted = self.matcher.select_partition(requirements)
        finally:
            sys.stdout = sys.__stdout__

        self.assertEqual(partition, "gpu")
        self.assertEqual(adjusted.get("gpu", 0), 1)

    def test_cpu_job_selects_cpu_partition(self):
        """CPU-only job should NOT select the 'gpu' partition."""
        requirements = {"ncpu": 8, "mem": "16G", "time": "1:00:00", "gpu": 0}

        captured = io.StringIO()
        sys.stdout = captured
        try:
            partition, adjusted = self.matcher.select_partition(requirements)
        finally:
            sys.stdout = sys.__stdout__

        self.assertNotEqual(partition, "gpu")
        self.assertIn(partition, ["normal_prio", "no_job_limit"])


class TestFallbackGPUDegradation(unittest.TestCase):
    """Test that fallback clearly warns when GPU is degraded to 0."""

    def test_fallback_gpu_to_zero_warns_explicitly(self):
        """Flaw 3: When GPU is capped to 0, warning should mention 'no GPUs'."""
        # Config with NO GPU partitions
        config = _make_config(
            {
                "normal_prio": {
                    "max_cpus": 256,
                    "max_gpus": 0,
                    "max_mem_gb": 2200.0,
                    "max_time_seconds": 86400.0,
                    "raw_max_time": "1-00:00:00",
                },
            }
        )
        matcher = ResourceMatcher(config, default_partition="normal_prio")

        requirements = {
            "ncpu": 16,
            "mem": "250G",
            "time": "1-00:00:00",
            "gpu": 1,
        }

        captured = io.StringIO()
        sys.stdout = captured
        try:
            partition, adjusted = matcher.select_partition(requirements)
        finally:
            sys.stdout = sys.__stdout__

        output = captured.getvalue()
        # Should mention GPU being capped to 0 and "no GPUs"
        self.assertIn("no GPUs", output)
        # GPU should be capped to 0
        self.assertEqual(adjusted.get("gpu"), 0)

    def test_gpu_cap_to_nonzero_does_not_warn_no_gpus(self):
        """When GPU is reduced (e.g., 4 -> 2), should NOT say 'no GPUs'."""
        config = _make_config(
            {
                "gpu": {
                    "max_cpus": 256,
                    "max_gpus": 2,
                    "max_mem_gb": 1000.0,
                    "max_time_seconds": 86400.0,
                    "raw_max_time": "1-00:00:00",
                },
            }
        )
        matcher = ResourceMatcher(config, default_partition="gpu")

        requirements = {
            "ncpu": 16,
            "mem": "250G",
            "time": "1-00:00:00",
            "gpu": 4,
        }

        captured = io.StringIO()
        sys.stdout = captured
        try:
            partition, adjusted = matcher.select_partition(requirements)
        finally:
            sys.stdout = sys.__stdout__

        output = captured.getvalue()
        self.assertNotIn("no GPUs", output)
        self.assertIn("GPU: 4 -> 2", output)
        self.assertEqual(adjusted.get("gpu"), 2)


class TestFromFileLogging(unittest.TestCase):
    """Test that config loading and usage logs appropriate messages."""

    def test_none_path_returns_empty_silently(self):
        """from_file(None) returns empty config without printing (message deferred to use)."""
        captured = io.StringIO()
        sys.stdout = captured
        try:
            config = ComputeTargetConfig.from_file(None)
        finally:
            sys.stdout = sys.__stdout__

        output = captured.getvalue()
        self.assertEqual(output, "")
        self.assertTrue(config.is_empty())

    def test_none_path_logs_info_on_select_partition(self):
        """select_partition() logs info about missing config when it is actually invoked."""
        config = ComputeTargetConfig.from_file(None)
        matcher = ResourceMatcher(config)
        captured = io.StringIO()
        sys.stdout = captured
        try:
            matcher.select_partition(
                {"ncpu": 1, "mem": "1G", "time": "01:00:00"}
            )
        finally:
            sys.stdout = sys.__stdout__

        output = captured.getvalue()
        self.assertIn("No partition config loaded", output)
        self.assertIn("PYPE_QUEUE_PARTITIONS_CONFIG", output)

    def test_nonexistent_path_logs_warning(self):
        """from_file with bad path should warn about missing file."""
        captured = io.StringIO()
        sys.stdout = captured
        try:
            config = ComputeTargetConfig.from_file("/nonexistent/path.yaml")
        finally:
            sys.stdout = sys.__stdout__

        output = captured.getvalue()
        self.assertIn("WARNING", output)
        self.assertIn("not found", output)
        self.assertTrue(config.is_empty())


if __name__ == "__main__":
    unittest.main()


class _FairshareMatcher(ResourceMatcher):
    def __init__(self, config, fairshare):
        super().__init__(config)
        self.fairshare = fairshare

    def _score_partition(self, name, limits):
        return self.fairshare.get(name, 0.0)


class TestResourcesBeforeFairshare(unittest.TestCase):
    """A queue score must never buy a truncated request."""

    def _select(self, partitions, fairshare, requirements):
        matcher = _FairshareMatcher(_make_config(partitions), fairshare)
        sys.stdout = io.StringIO()
        try:
            return matcher.select_partition(requirements)
        finally:
            sys.stdout = sys.__stdout__

    def test_fitting_partition_beats_better_fairshare(self):
        partitions = {
            "normal_prio": {"max_time_seconds": 86400.0},
            "no_job_limit": {
                "max_time_seconds": 172800.0,
                "raw_max_time": "2-00:00:00",
            },
        }
        req = {"ncpu": 2, "mem": "16G", "time": "48:00:00", "gpu": 0}
        partition, adjusted = self._select(
            partitions, {"normal_prio": 0.9, "no_job_limit": 0.01}, req
        )
        self.assertEqual(partition, "no_job_limit")
        self.assertEqual(adjusted["time"], "48:00:00")

    def test_fairshare_decides_among_fitting(self):
        partitions = {"a": {}, "b": {}}
        req = {"ncpu": 2, "mem": "16G", "time": "1:00:00", "gpu": 0}
        partition, _ = self._select(partitions, {"a": 0.1, "b": 0.6}, req)
        self.assertEqual(partition, "b")

    def test_nothing_fits_keeps_most_of_the_request(self):
        partitions = {
            "short": {"max_time_seconds": 3600.0, "raw_max_time": "1:00:00"},
            "long": {"max_time_seconds": 86400.0},
        }
        req = {"ncpu": 2, "mem": "16G", "time": "3-00:00:00", "gpu": 0}
        partition, adjusted = self._select(
            partitions, {"short": 0.9, "long": 0.01}, req
        )
        self.assertEqual(partition, "long")
        self.assertEqual(adjusted["time"], "1-00:00:00")

    def test_one_cut_beats_two_cuts(self):
        partitions = {
            "time_only": {"max_time_seconds": 86400.0},
            "time_and_mem": {"max_time_seconds": 86400.0, "max_mem_gb": 8.0},
        }
        req = {"ncpu": 2, "mem": "16G", "time": "2-00:00:00", "gpu": 0}
        partition, _ = self._select(
            partitions, {"time_and_mem": 0.9}, req
        )
        self.assertEqual(partition, "time_only")
