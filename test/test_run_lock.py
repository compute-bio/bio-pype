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
    _HELD_PATHS,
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
        _HELD_PATHS.clear()

    def tearDown(self):
        self.tmp_dir.cleanup()
        os.environ.pop(FORCE_TAKEOVER_ENV, None)
        os.environ.pop("FAKE_JOB_ID", None)
        _HELD_PATHS.clear()

    def foreign_holder(self):
        """Make an already-taken lock look like another process took it.

        A nested acquire is re-entrant by design, resolved through the
        in-process registry of held paths. A test that wants a genuinely
        foreign holder has to drop that registration, which is what being a
        different process amounts to. The lock file itself is left alone.
        """
        _HELD_PATHS.clear()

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
        self.foreign_holder()
        with self.assertRaises(PipelineRunLockError) as ctx:
            CoordinatorLock(self.lock_file).acquire()
        self.assertEqual(ctx.exception.state, "alive")

    def test_nested_acquire_in_one_process_is_reentrant(self):
        """pype resume holds the lock, then execute() takes it again."""
        outer = CoordinatorLock(self.lock_file)
        outer.acquire()
        inner = CoordinatorLock(self.lock_file)
        inner.acquire()  # must not raise
        self.assertTrue(inner.held)
        self.assertTrue(inner.reentrant)
        self.assertFalse(outer.reentrant)

    def test_reentrant_release_leaves_the_outer_hold_intact(self):
        outer = CoordinatorLock(self.lock_file)
        outer.acquire()
        inner = CoordinatorLock(self.lock_file)
        inner.acquire()
        inner.release()
        self.assertTrue(
            os.path.exists(self.lock_file),
            "the nested holder must not unlink the outer holder's lock",
        )
        self.foreign_holder()
        with self.assertRaises(PipelineRunLockError):
            CoordinatorLock(self.lock_file).acquire()

    def test_reentrancy_is_keyed_on_the_resolved_path(self):
        CoordinatorLock(self.lock_file).acquire()
        indirect = os.path.join(
            self.tmp_dir.name, ".", os.path.basename(self.lock_file)
        )
        CoordinatorLock(indirect).acquire()  # must not raise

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
        self.foreign_holder()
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
            self.foreign_holder()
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
        # The coordinator is a separate process from the daemon.
        self.foreign_holder()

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


class TestCoordinatorIdentityReachesTheUI(LockTestCase):
    """The lock file names the coordinator, but only locally.

    __pipeline_metadata__ is uploaded to compute.bio wholesale at registration,
    so mirroring the lock payload there is what lets the UI point at a
    scheduler job id, a host and a pid. Without it, finding which machine is
    driving a run means having access to the run directory.
    """

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(resource_monitor, "PYPE_CARBON_COUNTRY", "")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.run_dir = os.path.join(self.tmp_dir.name, "run")
        os.makedirs(self.run_dir)
        self.runtime_file = os.path.join(self.run_dir, "pipeline_runtime.yaml")
        with open(self.runtime_file, "wt") as f:
            yaml.dump(
                {"__pipeline_metadata__": {"queue_system": "parallel"}}, f
            )
        self.log = type("L", (), {"log": logging.getLogger("test_run_lock")})()

    def queue(self, handler=None):
        return NoopQueue(self.log, self.runtime_file, handler=handler)

    def recorded(self, queue):
        return queue.runtime.read_metadata().get("coordinator") or {}

    def test_host_and_pid_are_recorded(self):
        queue = self.queue()
        queue._acquire_run_lock()
        self.addCleanup(queue.run_lock.release)
        entry = self.recorded(queue)
        self.assertEqual(entry["pid"], os.getpid())
        self.assertEqual(entry["hostname"], socket.gethostname())
        self.assertIn("acquired_at", entry)

    def test_scheduler_job_id_is_recorded(self):
        os.environ["FAKE_JOB_ID"] = "5551212"
        queue = self.queue(handler=FakeHandler())
        queue._acquire_run_lock()
        self.addCleanup(queue.run_lock.release)
        self.assertEqual(self.recorded(queue)["job_id"], "5551212")

    def test_a_queue_can_add_its_own_host_identity(self):
        class CloudHandler(FakeHandler):
            def coordinator_host_info(self):
                return {"instance_id": "scw-abc123"}

        queue = self.queue(handler=CloudHandler())
        queue._acquire_run_lock()
        self.addCleanup(queue.run_lock.release)
        entry = self.recorded(queue)
        self.assertEqual(entry["instance_id"], "scw-abc123")
        self.assertEqual(
            entry["hostname"],
            socket.gethostname(),
            "the defaults are the floor, so an override need not call super()",
        )
        self.assertEqual(entry["pid"], os.getpid())

    def test_the_base_handler_supplies_the_default_flavour(self):
        """A queue that knows nothing special about its hosts writes no code."""
        handler = ParallelCommandHandler(runtime_file=self.runtime_file)
        self.assertEqual(
            handler.coordinator_host_info(),
            {"hostname": socket.gethostname(), "pid": os.getpid()},
        )

    def test_an_unreachable_metadata_endpoint_does_not_stop_the_run(self):
        class CloudHandler(FakeHandler):
            def coordinator_host_info(self):
                raise RuntimeError("cannot reach 169.254.42.42")

        queue = self.queue(handler=CloudHandler())
        queue._acquire_run_lock()  # must not raise
        self.addCleanup(queue.run_lock.release)
        entry = self.recorded(queue)
        self.assertNotIn("instance_id", entry)
        self.assertEqual(entry["pid"], os.getpid())

    def test_identity_survives_the_resource_summary(self):
        """Both halves share one entry; neither may clobber the other."""
        queue = self.queue()
        queue.execute()
        entry = (
            Runtime(self.runtime_file).read_metadata().get("coordinator") or {}
        )
        self.assertEqual(entry["pid"], os.getpid())
        self.assertIn(
            "monitored_seconds",
            entry,
            "the resource summary must merge into the identity, not replace it",
        )

    def test_identity_is_persisted_not_just_held_in_memory(self):
        self.queue().execute()
        with open(self.runtime_file) as f:
            on_disk = yaml.safe_load(f)
        entry = on_disk["__pipeline_metadata__"]["coordinator"]
        self.assertEqual(entry["hostname"], socket.gethostname())

    def test_a_runtime_without_a_metadata_section_warns(self):
        with open(self.runtime_file, "wt") as f:
            yaml.dump({}, f)
        queue = self.queue()
        with self.assertLogs("test_run_lock", level="WARNING") as caught:
            queue._acquire_run_lock()
        self.addCleanup(queue.run_lock.release)
        self.assertIn("coordinator identity not recorded", caught.output[0])


class TestResumeTakesTheLockFirst(LockTestCase):
    """`pype resume` must not touch a run it is not allowed to drive.

    Reconciliation, cancellation and force mode all write. The lock used to be
    checked only at the bottom of the chain, inside BaseQueue.execute(), by
    which point a resume against a live run had already rewritten its runtime
    file and, with --cancel-running, killed its jobs. Two resumes racing (a UI
    button pressed twice) hit the same window: the loser clobbers the winner's
    state after the winner has started submitting.
    """

    def setUp(self):
        super().setUp()
        self.run_dir = os.path.join(self.tmp_dir.name, "run")
        os.makedirs(self.run_dir)
        self.runtime_file = os.path.join(self.run_dir, "pipeline_runtime.yaml")
        with open(self.runtime_file, "wt") as f:
            yaml.dump(
                {"__pipeline_metadata__": {"queue_system": "parallel"}}, f
            )
        self.lock_file = os.path.join(self.run_dir, "coordinator.lock")
        self.log = type("L", (), {"log": logging.getLogger("test_run_lock")})()

        self.calls = []
        for name in (
            "_sync_runtime_with_queue",
            "_write_runtime_atomically",
            "_cancel_running_jobs",
            "_apply_force_mode",
        ):
            patcher = mock.patch(
                f"pype.modules.resume.{name}",
                side_effect=lambda *a, _n=name, **kw: self.calls.append(_n),
            )
            patcher.start()
            self.addCleanup(patcher.stop)

        self.executed = []
        patcher = mock.patch(
            "pype.modules.resume.get_module_method",
            side_effect=lambda *a, **kw: (
                lambda log: self.executed.append(self.lock_held_now())
            ),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        # A real handler, so the cancellation path is genuinely reachable:
        # skipping it for want of a handler would make that test vacuous.
        patcher = mock.patch(
            "pype.modules.resume.load_queue_handler",
            return_value=ParallelCommandHandler(runtime_file=self.runtime_file),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def lock_held_now(self):
        return os.path.exists(self.lock_file)

    def resume(self, **kwargs):
        from pype.modules.resume import _execute_resume

        return _execute_resume(self.runtime_file, None, self.log, **kwargs)

    def hold_the_run(self, **fields):
        """Take the lock as if another process were driving the run."""
        info = {
            "hostname": socket.gethostname(),
            "pid": os.getpid(),
            "job_id": None,
        }
        info.update(fields)
        with open(self.lock_file, "wt") as f:
            json.dump(info, f)

    def test_a_live_run_is_left_completely_alone(self):
        self.hold_the_run()
        self.assertTrue(
            self.resume(), "a repeated resume is a no-op, not a failure"
        )
        self.assertEqual(self.calls, [])
        self.assertEqual(self.executed, [])

    def test_a_live_run_is_not_cancelled(self):
        self.hold_the_run()
        self.resume(cancel_running=True)
        self.assertNotIn("_cancel_running_jobs", self.calls)

    def test_an_unresolvable_holder_is_an_error_not_a_no_op(self):
        self.hold_the_run(hostname="some-other-login-node")
        self.assertFalse(
            self.resume(),
            "only a positively live holder means there is nothing to do",
        )
        self.assertEqual(self.calls, [])

    def test_force_takeover_drives_a_locked_run(self):
        self.hold_the_run()
        os.environ[FORCE_TAKEOVER_ENV] = "1"
        self.assertTrue(self.resume())
        self.assertIn("_sync_runtime_with_queue", self.calls)

    def test_the_lock_is_held_before_anything_is_written(self):
        held_during = []
        with mock.patch(
            "pype.modules.resume._sync_runtime_with_queue",
            side_effect=lambda *a, **kw: held_during.append(
                self.lock_held_now()
            ),
        ):
            self.assertTrue(self.resume())
        self.assertEqual(held_during, [True])

    def test_the_lock_is_still_held_while_the_queue_runs(self):
        self.assertTrue(self.resume())
        self.assertEqual(
            self.executed,
            [True],
            "execute() re-acquires re-entrantly and must not drop the lock",
        )

    def test_the_lock_is_released_when_the_resume_finishes(self):
        self.resume()
        self.assertFalse(os.path.exists(self.lock_file))

    def test_the_lock_is_released_when_the_resume_fails(self):
        with mock.patch(
            "pype.modules.resume._apply_force_mode",
            side_effect=RuntimeError("boom"),
        ):
            self.assertFalse(self.resume())
        self.assertFalse(os.path.exists(self.lock_file))

    def test_the_second_of_two_racing_resumes_does_nothing(self):
        """One UI button, pressed twice."""
        first_calls = []

        def first_resume(*a, **kw):
            first_calls.append("sync")
            # The second press lands while the first is still reconciling.
            self.foreign_holder()
            self.assertTrue(self.resume(), "the loser reports nothing to do")

        with mock.patch(
            "pype.modules.resume._sync_runtime_with_queue",
            side_effect=first_resume,
        ):
            self.assertTrue(self.resume())
        self.assertEqual(first_calls, ["sync"])
        self.assertEqual(
            self.calls,
            ["_write_runtime_atomically", "_apply_force_mode"],
            "only the winner reconciles",
        )


if __name__ == "__main__":
    unittest.main()
