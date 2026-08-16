"""The shutdown sequence is ordered, and the order is the whole point.

`send_progress` re-reads pipeline_runtime.yaml from disk, so the final push to
compute.bio has to follow both `_finalize`, which computes the carbon roll-up
and the coordinator summary, and the flush that writes them. It used to run
three steps earlier, inside each queue module's own `_cleanup_queue`, so the
server received a snapshot taken before those existed: the web app showed
per-step CO2eq, written into job entries during the run, but never the SCI or
the coordinator's own consumption.

The sequence therefore belongs to BaseQueue, not to any queue module.
"""

import logging
import os
import tempfile
import unittest
from unittest import mock

import yaml

from pype.utils import resource_monitor
from pype.utils.queue_base import BaseQueue
from pype.utils.scheduler import Scheduler


class RecordingQueue(BaseQueue):
    """A queue that does nothing of its own, and records the shutdown order.

    `_cleanup_queue` is deliberately empty: it is what a queue module looks
    like once the base class owns the watchers, and it proves the base still
    stops them and still sends the final push.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.events: list = []

    def _initialize_queue(self):
        pass

    def _cleanup_queue(self):
        self.events.append("queue cleanup")

    def _cleanup_api_watchers(self):
        self.events.append("stop watchers")
        super()._cleanup_api_watchers()

    def _finalize(self, total_jobs):
        self.events.append("finalize")
        super()._finalize(total_jobs)

    def _send_final_progress(self):
        self.events.append("send final progress")
        super()._send_final_progress()


class ShutdownOrderTestCase(unittest.TestCase):
    def setUp(self):
        # execute() starts the coordinator ResourceMonitor; with a carbon
        # region configured its first sample blocks on a live provider fetch.
        patcher = mock.patch.object(
            resource_monitor, "PYPE_CARBON_COUNTRY", ""
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = os.path.join(self.tmp.name, "20260816_abc_pipeline")
        os.makedirs(self.run_dir)
        self.runtime_file = os.path.join(self.run_dir, "pipeline_runtime.yaml")
        with open(self.runtime_file, "wt") as f:
            yaml.dump(
                {"__pipeline_metadata__": {"queue_system": "parallel"}}, f
            )
        self.log = type(
            "L", (), {"log": logging.getLogger("test_shutdown_order")}
        )()

    def run_queue(self):
        queue = RecordingQueue(self.log, self.runtime_file)
        queue.api_client = mock.Mock()
        # Record the flush alongside the queue's own steps, calling through so
        # the file really is written.
        real_flush = queue.runtime.flush

        def flushing():
            queue.events.append("flush runtime")
            return real_flush()

        queue.runtime.flush = flushing
        queue.execute()
        return queue

    @staticmethod
    def shutdown(queue):
        """Just the teardown, since the loop flushes once per cycle too.

        "queue cleanup" is the first shutdown step, so it anchors the slice;
        everything before it belongs to the run.
        """
        return queue.events[queue.events.index("queue cleanup"):]


class TestOrder(ShutdownOrderTestCase):
    def test_the_final_push_is_the_last_thing_that_happens(self):
        queue = self.run_queue()
        self.assertEqual(queue.events[-1], "send final progress")

    def test_the_final_push_follows_finalize_and_the_flush(self):
        """The bug this pins: a push before either sends a stale file."""
        order = self.shutdown(self.run_queue())
        self.assertLess(order.index("finalize"), order.index("flush runtime"))
        self.assertLess(
            order.index("flush runtime"), order.index("send final progress")
        )

    def test_the_queue_releases_its_own_resources_first(self):
        """A cloud queue's instances bill until something terminates them."""
        order = self.shutdown(self.run_queue())
        self.assertEqual(order[0], "queue cleanup")

    def test_watchers_stop_before_the_run_is_finalized(self):
        """Otherwise the watcher pushes half-written state mid-teardown."""
        order = self.shutdown(self.run_queue())
        self.assertLess(order.index("stop watchers"), order.index("finalize"))


class TestTheBaseClassOwnsIt(ShutdownOrderTestCase):
    def test_a_queue_that_cleans_up_nothing_still_gets_both(self):
        """`_cleanup_queue` here is empty, as slurm's and lsf's now are.

        Before, each queue module called the watcher cleanup itself, so a queue
        that forgot leaked both threads and never sent a final push, silently.
        """
        queue = self.run_queue()
        self.assertIn("stop watchers", queue.events)
        queue.api_client.send_progress.assert_called_once_with(
            queue.runtime_file
        )

    def test_a_failing_step_does_not_skip_the_push(self):
        """Each step is isolated, so a broken _finalize still ships the run."""

        class Exploding(RecordingQueue):
            def _finalize(self, total_jobs):
                self.events.append("finalize")
                raise RuntimeError("finalize blew up")

        queue = Exploding(self.log, self.runtime_file)
        queue.api_client = mock.Mock()
        queue.execute()
        self.assertEqual(queue.events[-1], "send final progress")
        queue.api_client.send_progress.assert_called_once()

    def test_a_failing_push_does_not_break_the_run(self):
        queue = RecordingQueue(self.log, self.runtime_file)
        queue.api_client = mock.Mock()
        queue.api_client.send_progress.side_effect = RuntimeError("no network")
        queue.execute()  # must not raise
        queue.api_client.send_progress.assert_called_once()

    def test_no_api_client_is_not_an_error(self):
        """Running without compute.bio configured is the common case."""
        queue = RecordingQueue(self.log, self.runtime_file)
        queue.api_client = None
        queue.execute()
        self.assertEqual(queue.events[-1], "send final progress")



class TestTheDrainHook(ShutdownOrderTestCase):
    """The loop offers the queue the one moment nothing is executing.

    A queue that rearranges the storage its jobs read from can only do it when
    no job is running and none has been submitted. The loop knows that moment;
    the queue cannot see it on its own. What the hook *does* when it fires is
    the queue's business and is tested in test_runtime_compaction.py.
    """

    def test_the_hook_is_a_no_op_by_default(self):
        """A queue that does not override it must not pay anything."""
        queue = RecordingQueue(self.log, self.runtime_file)
        self.assertIsNone(BaseQueue._on_queue_drained(queue))

    def test_it_is_offered_before_anything_is_submitted(self):
        """Ordering is the safety property: submitting first would defeat it.

        Driven directly rather than through execute(), because a run with no
        work exits before a cycle and a run with work would need a live queue
        to submit to.
        """
        queue = RecordingQueue(self.log, self.runtime_file)
        queue.api_client = mock.Mock()
        calls = []
        with mock.patch.object(
            BaseQueue, "_on_queue_drained",
            lambda self: calls.append("drained"),
        ), mock.patch.object(
            BaseQueue, "_submit_ready_jobs",
            lambda self: calls.append("submitted"),
        ), mock.patch.object(
            BaseQueue, "_get_ready_jobs_queue_specific", lambda self: []
        ):
            # One cycle: complete after the body has run once.  The
            # scheduler does not exist until _execute_run builds it, so the
            # class is what can be patched.
            # Two Falses: the pre-loop check, then one pass of the body.
            completions = iter([False, False])
            with mock.patch.object(
                Scheduler, "is_complete",
                lambda self: next(completions, True),
            ):
                queue.execute()
        self.assertEqual(calls[:2], ["drained", "submitted"])


if __name__ == "__main__":
    unittest.main()
