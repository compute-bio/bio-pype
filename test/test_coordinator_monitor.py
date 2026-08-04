"""Resource accounting for the pipeline coordinator itself.

The coordinator was the one process nothing measured: snippets carry their own
monitor, so any stretch of a run with no snippet executing contributed zero to
the pipeline's energy and CO2 totals even though a process sat there for the
whole duration.

Two properties make that measurement correct rather than merely present, and
both are easy to lose:

1. It must measure only the coordinator. On a local queue the snippets are its
   children, and they already account for themselves.
2. It must accumulate across resumes without charging for the time the
   coordinator was down.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

from pype.utils.carbon import estimate_job_co2_from_samples
from pype.utils.resource_monitor import ProcessTreeTracker, ResourceMonitor

# Busy-loops for a fixed wall time so the parent has something to (not) count.
BURN_SOURCE = "import time\nt=time.time()\nx=0\nwhile time.time()-t<3: x+=1\n"


def offline_monitor(**kwargs):
    """A ResourceMonitor that never looks up carbon intensity.

    When PYPE_CARBON_COUNTRY is configured the first sample blocks on a live
    provider fetch, which makes sample counts depend on the network.
    """
    monitor = ResourceMonitor(**kwargs)
    monitor.carbon_cache = None
    return monitor


class TestProcessScope(unittest.TestCase):
    """A coordinator must not be charged for its children's work."""

    def _cpu_with(self, track_tree):
        monitor = offline_monitor()
        monitor.start(os.getpid(), interval=0.3, track_tree=track_tree)
        child = subprocess.Popen([sys.executable, "-c", BURN_SOURCE])
        child.wait()  # reaped, so its CPU time lands in our cutime/cstime
        time.sleep(0.5)
        stats, _ = monitor.stop()
        return stats.get("cpu_percent_max", 0.0)

    def test_child_cpu_is_excluded_in_coordinator_mode(self):
        tree = self._cpu_with(track_tree=True)
        alone = self._cpu_with(track_tree=False)
        self.assertGreater(tree, 50.0, "tree mode should see the busy child")
        self.assertLess(
            alone, 25.0, "coordinator mode must not absorb the child's CPU"
        )

    def test_reaped_child_cpu_time_is_excluded(self):
        """The subtle half: cutime/cstime survive the child, so scoping to a
        single pid is not enough on its own."""
        tracker = ProcessTreeTracker()
        child = subprocess.Popen([sys.executable, "-c", BURN_SOURCE])
        child.wait()
        with_children = tracker.get_cpu_stats(
            os.getpid(), include_children_time=True
        )["total_time"]
        without = tracker.get_cpu_stats(
            os.getpid(), include_children_time=False
        )["total_time"]
        self.assertGreater(
            with_children,
            without + 2.0,
            "the burnt child's CPU time should show up only in the first",
        )

    def test_process_exists_detects_a_dead_pid(self):
        self.assertTrue(ProcessTreeTracker.process_exists(os.getpid()))
        self.assertFalse(ProcessTreeTracker.process_exists(999999))


class TestResumeAccumulation(unittest.TestCase):
    """Coordinator samples continue across a restart; snippets' do not."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(
            self.tmp_dir.name, "coordinator_resources.json"
        )

    def tearDown(self):
        self.tmp_dir.cleanup()

    def _segment(self, seconds, previous=None):
        monitor = offline_monitor(flush_path=self.path, flush_interval=0.5)
        monitor.start(
            os.getpid(),
            interval=0.3,
            track_tree=False,
            previous_samples=previous,
        )
        time.sleep(seconds)
        stats, samples = monitor.stop()
        with open(self.path, "wt") as f:
            json.dump(samples, f)
        return stats, samples

    def test_samples_accumulate_and_downtime_is_not_charged(self):
        _, first = self._segment(3)
        self.assertGreater(len(first), 1)

        downtime = 3
        time.sleep(downtime)

        with open(self.path) as f:
            previous = json.load(f)
        stats, second = self._segment(3, previous=previous)

        self.assertGreater(len(second), len(first), "samples must accumulate")
        self.assertTrue(
            all(
                a["elapsed_seconds"] <= b["elapsed_seconds"]
                for a, b in zip(second, second[1:])
            ),
            "elapsed_seconds must stay monotonic across the resume boundary",
        )

        wall = second[-1]["timestamp"] - second[0]["timestamp"]
        charged = stats["duration_seconds"]
        self.assertGreater(wall, charged + downtime - 1.5)
        self.assertLess(charged, wall - downtime + 1.5)

    def test_carbon_estimate_ignores_the_gap(self):
        _, first = self._segment(3)
        time.sleep(3)
        with open(self.path) as f:
            previous = json.load(f)
        _, second = self._segment(3, previous=previous)

        estimate = estimate_job_co2_from_samples(
            second, fallback_intensity=300.0
        )
        wall = second[-1]["timestamp"] - second[0]["timestamp"]
        self.assertLess(
            estimate["duration_seconds"],
            wall - 1.5,
            "the downtime must not appear in the billed duration",
        )

    def test_fresh_start_ignores_previous_when_not_asked(self):
        """Snippet behaviour is unchanged: no previous_samples means start over."""
        _, first = self._segment(2)
        monitor = offline_monitor()
        monitor.start(os.getpid(), interval=0.3)
        time.sleep(1)
        _, samples = monitor.stop()
        self.assertLess(
            samples[0]["elapsed_seconds"], first[-1]["elapsed_seconds"]
        )


if __name__ == "__main__":
    unittest.main()
