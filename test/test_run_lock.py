"""Single-writer guarantee for a pipeline run.

Two coordinators on one pipeline_runtime.yaml do not interleave their writes.
Each Runtime loads the file once and flushes its whole in-memory dict every
poll cycle, so the second coordinator overwrites the first wholesale. These
tests pin the lock that prevents it, and the liveness resolution that keeps a
lock left behind by a killed coordinator from blocking a legitimate resume.
"""

import json
import logging
import os
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

import yaml

from pype.exceptions import PipelineRunLockError
from pype.modules.compute_bio import _execute_daemon_command
from pype.pype_modules.queues.parallel import ParallelCommandHandler
from pype.utils import resource_monitor
from pype.utils.queue_base import BaseQueue
from pype.utils.queue_commands import command_needs_run_lock, execute_command
from pype.utils.runlock import (
    FORCE_TAKEOVER_ENV,
    CoordinatorLock,
    coordinator_job_id,
    force_takeover_requested,
)
from pype.utils.runtime import Runtime


class FakeHandler:
    """Handler whose scheduler reports a fixed state for any job id."""

    JOB_ID_ENV_VARS = ("FAKE_JOB_ID",)

    def __init__(self, state="running"):
        self.state = state

    def check_job_status(self, queue_id):
        return (self.state, None)


class NoopQueue(BaseQueue):
    """Concrete BaseQueue that completes immediately, to exercise execute()."""

    def _initialize_queue(self):
        pass

    def _cleanup_queue(self):
        pass


class LockTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.lock_file = os.path.join(self.tmp_dir.name, "coordinator.lock")
        os.environ.pop(FORCE_TAKEOVER_ENV, None)

    def tearDown(self):
        self.tmp_dir.cleanup()
        os.environ.pop(FORCE_TAKEOVER_ENV, None)
        os.environ.pop("FAKE_JOB_ID", None)

    def write_holder(self, **fields):
        info = {
            "hostname": socket.gethostname(),
            "pid": os.getpid(),
            "job_id": None,
        }
        info.update(fields)
        with open(self.lock_file, "wt") as f:
            json.dump(info, f)


class TestLockAcquisition(LockTestCase):
    def test_acquire_free_lock_records_this_process(self):
        lock = CoordinatorLock(self.lock_file)
        lock.acquire()
        self.assertTrue(lock.held)
        with open(self.lock_file) as f:
            self.assertEqual(json.load(f)["pid"], os.getpid())

    def test_live_holder_on_this_host_is_refused(self):
        CoordinatorLock(self.lock_file).acquire()
        with self.assertRaises(PipelineRunLockError):
            CoordinatorLock(self.lock_file).acquire()

    def test_release_frees_the_lock(self):
        first = CoordinatorLock(self.lock_file)
        first.acquire()
        first.release()
        self.assertFalse(os.path.exists(self.lock_file))
        CoordinatorLock(self.lock_file).acquire()  # must not raise

    def test_release_is_idempotent(self):
        lock = CoordinatorLock(self.lock_file)
        lock.acquire()
        lock.release()
        lock.release()

    def test_force_overrides_a_live_holder(self):
        CoordinatorLock(self.lock_file).acquire()
        lock = CoordinatorLock(self.lock_file)
        lock.acquire(force=True)
        self.assertTrue(lock.held)


class TestLivenessResolution(LockTestCase):
    """A lock outlives a killed coordinator; identity is what resolves it."""

    def test_dead_pid_on_this_host_is_taken_over(self):
        self.write_holder(pid=999999)
        lock = CoordinatorLock(self.lock_file)
        lock.acquire()
        self.assertTrue(lock.held)

    def test_foreign_host_without_job_id_is_refused(self):
        """Liveness is unknowable from here, so refuse rather than guess."""
        self.write_holder(hostname="some-other-node", pid=123)
        with self.assertRaises(PipelineRunLockError):
            CoordinatorLock(self.lock_file).acquire()

    def test_foreign_host_with_running_job_is_refused(self):
        self.write_holder(hostname="some-other-node", pid=123, job_id="5551212")
        with self.assertRaises(PipelineRunLockError):
            CoordinatorLock(
                self.lock_file, handler=FakeHandler("running")
            ).acquire()

    def test_foreign_host_with_finished_job_is_taken_over(self):
        """The case the scheduler job id exists for: coordinator died on
        another login node, resume is attempted from this one."""
        self.write_holder(hostname="some-other-node", pid=123, job_id="5551212")
        lock = CoordinatorLock(self.lock_file, handler=FakeHandler("completed"))
        lock.acquire()
        self.assertTrue(lock.held)

    def test_unreadable_lock_is_treated_as_stale(self):
        with open(self.lock_file, "wt") as f:
            f.write("{ this is not json")
        lock = CoordinatorLock(self.lock_file)
        lock.acquire()
        self.assertTrue(lock.held)

    def test_handler_query_failure_falls_back_to_host_check(self):
        class Broken(FakeHandler):
            def check_job_status(self, queue_id):
                raise RuntimeError("sacct is down")

        self.write_holder(hostname="some-other-node", pid=123, job_id="5551212")
        with self.assertRaises(PipelineRunLockError):
            CoordinatorLock(self.lock_file, handler=Broken()).acquire()


class TestJobIdDiscovery(LockTestCase):
    def test_reads_and_strips_declared_env_var(self):
        os.environ["FAKE_JOB_ID"] = "  42  "
        self.assertEqual(coordinator_job_id(FakeHandler()), "42")

    def test_absent_var_yields_none(self):
        self.assertIsNone(coordinator_job_id(FakeHandler()))

    def test_queue_declaring_no_vars_yields_none(self):
        class Local:
            JOB_ID_ENV_VARS = ()

        self.assertIsNone(coordinator_job_id(Local()))

    def test_handler_without_the_attribute_yields_none(self):
        self.assertIsNone(coordinator_job_id(object()))

    def test_force_takeover_env_parsing(self):
        for value, expected in (
            ("1", True),
            ("true", True),
            ("YES", True),
            ("0", False),
            ("", False),
        ):
            os.environ[FORCE_TAKEOVER_ENV] = value
            self.assertEqual(force_takeover_requested(), expected, value)


class TestBaseQueueIntegration(LockTestCase):
    """The lock has to actually be wired into the execution template."""

    def setUp(self):
        super().setUp()
        # execute() starts the coordinator ResourceMonitor. With a carbon region
        # configured its first sample blocks on a live provider fetch, and
        # monitor.stop() then burns its full 2s join timeout per run.
        patcher = mock.patch.object(resource_monitor, "PYPE_CARBON_COUNTRY", "")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.run_dir = os.path.join(self.tmp_dir.name, "20260731_abc_pipeline")
        os.makedirs(self.run_dir)
        self.runtime_file = os.path.join(self.run_dir, "pipeline_runtime.yaml")
        with open(self.runtime_file, "wt") as f:
            yaml.dump(
                {"__pipeline_metadata__": {"queue_system": "parallel"}}, f
            )
        self.log = type("L", (), {"log": logging.getLogger("test_run_lock")})()

    def queue(self):
        return NoopQueue(self.log, self.runtime_file)

    def test_second_coordinator_is_refused(self):
        first = self.queue()
        first._acquire_run_lock()
        try:
            with self.assertRaises(PipelineRunLockError):
                self.queue()._acquire_run_lock()
        finally:
            first.run_lock.release()

    def test_lock_lives_in_the_run_directory(self):
        queue = self.queue()
        queue._acquire_run_lock()
        try:
            self.assertEqual(
                queue.run_lock.lock_file,
                os.path.join(self.run_dir, "coordinator.lock"),
            )
            self.assertTrue(os.path.exists(queue.run_lock.lock_file))
        finally:
            queue.run_lock.release()

    def test_execute_releases_the_lock_when_there_is_no_work(self):
        """The early return for an empty pipeline must not leak the lock."""
        self.queue().execute()
        self.assertFalse(
            os.path.exists(os.path.join(self.run_dir, "coordinator.lock"))
        )
        self.queue().execute()  # a second run must still be possible

    def test_execute_releases_the_lock_when_the_run_raises(self):
        class Exploding(NoopQueue):
            def _initialize_queue(self):
                raise RuntimeError("queue init failed")

        with self.assertRaises(RuntimeError):
            Exploding(self.log, self.runtime_file).execute()
        self.assertFalse(
            os.path.exists(os.path.join(self.run_dir, "coordinator.lock"))
        )

    def test_force_takeover_env_is_honoured_by_execute(self):
        first = self.queue()
        first._acquire_run_lock()
        try:
            os.environ[FORCE_TAKEOVER_ENV] = "1"
            second = self.queue()
            second._acquire_run_lock()
            self.assertTrue(second.run_lock.held)
            second.run_lock.release()
        finally:
            first.run_lock.release()


class TestFinalisationOnAnAlreadyCompletePipeline(LockTestCase):
    """A run with nothing left to do must still report its totals.

    `pype resume` on a pipeline whose jobs are all finished used to return
    before _finalize, so it produced no carbon summary and no SCI at all. The
    summary describes the run, not the work a given invocation happened to do.
    """

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(resource_monitor, "PYPE_CARBON_COUNTRY", "")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.run_dir = os.path.join(self.tmp_dir.name, "finished_run")
        os.makedirs(self.run_dir)
        self.runtime_file = os.path.join(self.run_dir, "pipeline_runtime.yaml")
        with open(self.runtime_file, "wt") as f:
            yaml.dump(
                {
                    "__pipeline_metadata__": {"queue_system": "parallel"},
                    "AAAAAAAAAA": {
                        "status": "completed",
                        "dependencies": [],
                        "name": "a",
                        "resource_consumption": {
                            "co2": {"co2_g": 1.5, "energy_kwh": 0.01},
                            "duration_seconds": 10,
                            "stall_seconds": 0,
                        },
                        "data_sizes": {
                            "input_size_bytes": 1073741824,
                            "output_size_bytes": 0,
                        },
                    },
                },
                f,
            )
        self.log = type("L", (), {"log": logging.getLogger("test_run_lock")})()

    def test_carbon_summary_is_written(self):
        NoopQueue(self.log, self.runtime_file).execute()
        with open(self.runtime_file) as f:
            carbon = yaml.safe_load(f)["__pipeline_metadata__"].get("carbon")
        self.assertIsNotNone(carbon, "a completed run must still report totals")
        self.assertEqual(carbon["total_co2_g"], 1.5)
        self.assertEqual(carbon["sci_g_co2_per_gb"], 1.5)

    def test_lock_is_still_released(self):
        NoopQueue(self.log, self.runtime_file).execute()
        self.assertFalse(
            os.path.exists(os.path.join(self.run_dir, "coordinator.lock"))
        )


class TestMainLoopIsSoleWriter(LockTestCase):
    """API changes arrive on another thread but only the loop may write."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(resource_monitor, "PYPE_CARBON_COUNTRY", "")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.run_dir = os.path.join(self.tmp_dir.name, "20260801_abc_pipeline")
        os.makedirs(self.run_dir)
        self.runtime_file = os.path.join(self.run_dir, "pipeline_runtime.yaml")
        with open(self.runtime_file, "wt") as f:
            yaml.dump(
                {
                    "__pipeline_metadata__": {"queue_system": "parallel"},
                    "AAAAAAAAAA": {
                        "status": "failed",
                        "dependencies": [],
                        "queue_id": "1",
                        "submitted_at": "t",
                    },
                },
                f,
            )
        self.log = type("L", (), {"log": logging.getLogger("test_run_lock")})()
        self.handler = ParallelCommandHandler(runtime_file=self.runtime_file)
        self.queue = NoopQueue(
            self.log, self.runtime_file, handler=self.handler
        )

    def edit_in_background(self, resources):
        """Fire edit_job_resources on another thread, as CommandWatcher would."""
        box = {}
        thread = threading.Thread(
            target=lambda: box.update(
                execute_command(
                    self.handler,
                    {
                        "command_type": "edit_job_resources",
                        "message": json.dumps(
                            {"run_id": "AAAAAAAAAA", "resources": resources}
                        ),
                    },
                    self.runtime_file,
                )
            )
        )
        thread.start()
        return thread, box

    def test_handler_seam_is_redirected_to_the_loop(self):
        self.assertEqual(
            self.handler.apply_runtime_change,
            self.queue._enqueue_runtime_change,
        )

    def test_change_is_not_applied_until_the_loop_applies_it(self):
        thread, box = self.edit_in_background({"ncpu": 16})
        try:
            time.sleep(0.3)
            self.assertIsNone(
                self.queue.runtime.read()["AAAAAAAAAA"].get("requirements"),
                "the requesting thread must not have written anything itself",
            )
            self.assertTrue(
                thread.is_alive(), "caller waits for the real outcome"
            )

            self.queue._apply_pending_commands()
            thread.join(timeout=5)
        finally:
            thread.join(timeout=5)

        self.assertEqual(
            self.queue.runtime.read()["AAAAAAAAAA"]["requirements"],
            {"ncpu": 16},
        )
        self.assertTrue(box["success"])

    def test_applying_persists_to_disk(self):
        thread, _ = self.edit_in_background({"ncpu": 4})
        time.sleep(0.2)
        self.queue._apply_pending_commands()
        thread.join(timeout=5)
        with open(self.runtime_file) as f:
            self.assertEqual(
                yaml.safe_load(f)["AAAAAAAAAA"]["requirements"], {"ncpu": 4}
            )

    def test_waiters_are_released_when_the_loop_stops(self):
        """A caller must not block for the full timeout on a dying coordinator."""
        thread, box = self.edit_in_background({"ncpu": 2})
        time.sleep(0.2)
        self.queue._discard_pending_commands()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertFalse(box["success"])
        self.assertIn("stopped", box["error"])


class TestCommandWakeKeepsTheCycle(LockTestCase):
    """Waking to apply commands must not shorten the poll interval.

    Each cycle collapses everything since the last one into a single
    resource_timeline point per job, and issues one scheduler query. Extra
    cycles would therefore distort resource profiles and increase scheduler
    contact, which some sites cap by policy.
    """

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(resource_monitor, "PYPE_CARBON_COUNTRY", "")
        patcher.start()
        self.addCleanup(patcher.stop)
        run_dir = os.path.join(self.tmp_dir.name, "run")
        os.makedirs(run_dir)
        runtime_file = os.path.join(run_dir, "pipeline_runtime.yaml")
        with open(runtime_file, "wt") as f:
            yaml.dump({"__pipeline_metadata__": {}}, f)
        self.queue = NoopQueue(
            type("L", (), {"log": logging.getLogger("test_run_lock")})(),
            runtime_file,
        )
        self.queue.poll_interval = 2

    def test_many_wakes_still_take_one_interval(self):
        applied = []
        self.queue._apply_pending_commands = lambda: applied.append(
            time.monotonic()
        )

        def fire():
            for _ in range(4):
                time.sleep(0.2)
                self.queue._command_event.set()

        threading.Thread(target=fire, daemon=True).start()

        start = time.monotonic()
        self.queue._wait_for_next_cycle()
        elapsed = time.monotonic() - start

        self.assertEqual(
            len(applied), 4, "every wake should apply pending changes"
        )
        self.assertGreater(elapsed, 1.9, "the cycle must not be cut short")
        self.assertLess(elapsed, 2.6, "nor extended by the wakes")

    def test_no_commands_waits_the_whole_interval(self):
        start = time.monotonic()
        self.queue._wait_for_next_cycle()
        self.assertGreater(time.monotonic() - start, 1.9)


class TestDaemonGating(LockTestCase):
    """The daemon may act on a run only when no coordinator holds it."""

    def test_run_acting_commands_are_marked(self):
        handler = ParallelCommandHandler(runtime_file=self.lock_file)
        for command_type in ("cancel", "resubmit_job", "edit_job_resources"):
            self.assertTrue(
                command_needs_run_lock(handler, {"command_type": command_type}),
                command_type,
            )

    def test_read_only_commands_are_not_marked(self):
        handler = ParallelCommandHandler(runtime_file=self.lock_file)
        for command_type in (
            "get_snippet_logs",
            "push_progress",
            "unknown_thing",
        ):
            self.assertFalse(
                command_needs_run_lock(handler, {"command_type": command_type}),
                command_type,
            )

    def test_daemon_refuses_a_run_a_coordinator_is_driving(self):
        run_dir = os.path.join(self.tmp_dir.name, "run")
        os.makedirs(run_dir)
        runtime_file = os.path.join(run_dir, "pipeline_runtime.yaml")
        with open(runtime_file, "wt") as f:
            yaml.dump({"__pipeline_metadata__": {}}, f)

        held = CoordinatorLock(os.path.join(run_dir, "coordinator.lock"))
        held.acquire()
        self.addCleanup(held.release)

        handler = ParallelCommandHandler(runtime_file=runtime_file)
        handler.runtime = Runtime(runtime_file)
        result = _execute_daemon_command(
            handler,
            {"command_type": "cancel", "message": "{}"},
            runtime_file,
            type("L", (), {"log": logging.getLogger("test_run_lock")})(),
        )
        self.assertFalse(result["success"])
        self.assertIn("still driving this run", result["error"])

    def test_daemon_acts_when_no_coordinator_holds_the_run(self):
        run_dir = os.path.join(self.tmp_dir.name, "run2")
        os.makedirs(run_dir)
        runtime_file = os.path.join(run_dir, "pipeline_runtime.yaml")
        with open(runtime_file, "wt") as f:
            yaml.dump({"__pipeline_metadata__": {}}, f)

        handler = ParallelCommandHandler(runtime_file=runtime_file)
        handler.runtime = Runtime(runtime_file)
        result = _execute_daemon_command(
            handler,
            {"command_type": "cancel", "message": "{}"},
            runtime_file,
            type("L", (), {"log": logging.getLogger("test_run_lock")})(),
        )
        self.assertTrue(result["success"])
        self.assertFalse(
            os.path.exists(os.path.join(run_dir, "coordinator.lock")),
            "the daemon must release the lock it borrowed",
        )


if __name__ == "__main__":
    unittest.main()
