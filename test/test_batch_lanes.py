"""A batch runs on a few instances that keep its inputs between iterations.

The first real run restored a 99 GB BAM once per scatter job, eleven copies
for eleven instances, and its gather step then attached one volume per
iteration. A batch now reuses its own instances ("lanes"), each holding one
copy, and its outputs are merged into one snapshot when it finishes.
"""

import time
import types
import unittest
from unittest import mock

from pype.pype_modules.queues import scaleway
from pype.pype_modules.queues.scaleway import (
    ScalewayCommandHandler,
    ScalewayQueue,
    StorageBackend,
)
from pype.utils.runtime import JobStatus

TYPES = {"SMALL": {"ncpus": 2, "ram": 4 * 1024**3, "gpu": 0, "hourly_price": 0.1}}
HOUR = 3600


def queue(jobs=None):
    q = ScalewayQueue.__new__(ScalewayQueue)
    q.log = types.SimpleNamespace(log=mock.Mock())
    q.handler = ScalewayCommandHandler(mock.Mock(), 8)
    q._idle_instances = {}
    q._instance_info = {}
    q._server_types = TYPES
    q._storage_api = mock.Mock()
    q._storage_api.count_attached_volumes.return_value = 1
    q._compute_api = mock.Mock()
    q._ssh_key_path = "/k"
    q.shutdown_pending = False
    q._batch_durations = {}
    q._batch_outputs = {}
    q._build_snapshot_ids = set()
    q._working_registry = {}
    q._run_fingerprint = "abc123"
    q.scheduler = types.SimpleNamespace(snap=jobs or {})
    q.runtime = mock.Mock()
    q.runtime.job_entries.side_effect = lambda: q.scheduler.snap
    return q


def pending(n, batch="B"):
    return {
        f"p{i}": {"batch_id": batch, "status": "pending"} for i in range(n)
    }


def info(server_id="srv", age_s=600, **extra):
    now = time.time()
    return {
        "server_id": server_id,
        "server_type": "SMALL",
        "ip": "1.2.3.4",
        "created_at": now - age_s,
        "submitted_at": now - age_s,
        **extra,
    }


class TestHowManyLanes(unittest.TestCase):
    def test_the_first_lane_is_always_opened(self):
        self.assertTrue(queue(pending(5))._lane_worth_opening("B"))

    def test_a_batch_that_has_just_started_stays_on_one(self):
        q = queue(pending(19))
        q._instance_info["r"] = info(age_s=60, batch_id="B")
        self.assertFalse(q._lane_worth_opening("B"))

    def test_a_first_iteration_still_running_is_evidence_enough(self):
        # 19 pending x 7 min observed so far >= 2 lanes x 60 min
        q = queue(pending(19))
        q._instance_info["r"] = info(age_s=7 * 60, batch_id="B")
        self.assertTrue(q._lane_worth_opening("B"))

    def test_short_iterations_never_get_a_second_lane(self):
        # 20 iterations of two minutes are forty minutes of work
        q = queue(pending(19))
        q._instance_info["r"] = info(age_s=30, batch_id="B")
        q._batch_durations["B"] = [120.0]
        self.assertFalse(q._lane_worth_opening("B"))

    def test_lanes_stop_opening_when_the_rest_would_not_fill_them(self):
        q = queue(pending(4))
        q._batch_durations["B"] = [20 * 60.0]
        q._instance_info["r"] = info(batch_id="B")
        self.assertFalse(q._lane_worth_opening("B"))  # 80 min for 2 lanes

    def test_one_long_iteration_fills_an_hour_by_itself(self):
        q = queue(pending(1))
        q._batch_durations["B"] = [3 * HOUR]
        for i in range(4):
            q._instance_info[f"r{i}"] = info(f"s{i}", batch_id="B")
        self.assertTrue(q._lane_worth_opening("B"))

    def test_an_iteration_submitted_this_cycle_is_not_pending(self):
        q = queue(pending(2))
        q._instance_info["p0"] = info(batch_id="B")
        self.assertEqual(q._batch_pending("B"), 1)


class TestALaneServesItsBatch(unittest.TestCase):
    def finalize(self, q, status=JobStatus.COMPLETED, **extra):
        i = info(batch_id="B", **extra)
        q._instance_info["run"] = i
        q.handler.quota_mgr.allocate()
        q._finalize_instance("run", i, status)
        return i

    def test_it_is_kept_while_iterations_are_pending(self):
        q = queue(pending(3))
        q._storage_api.count_attached_volumes.return_value = 5  # kept inputs
        i = self.finalize(q, age_s=2 * HOUR)  # and past its paid hour
        self.assertEqual(q._idle_instances["srv"]["lane"], "B")
        self.assertIs(i["abandoned"], False)
        q._compute_api.server_action.assert_not_called()

    def test_a_failed_iteration_does_not_leave_a_lane(self):
        q = queue(pending(3))
        self.finalize(q, JobStatus.FAILED)
        self.assertEqual(q._idle_instances, {})

    def test_the_last_iteration_hands_on_a_clean_instance(self):
        q = queue({})
        with mock.patch.object(q, "_release_lane", return_value=True) as rel:
            self.finalize(q)
        rel.assert_called_once()
        self.assertIsNone(q._idle_instances["srv"]["lane"])

    def test_only_its_own_batch_claims_it(self):
        q = queue()
        q._idle_instances["srv"] = info(lane="B")
        self.assertIsNone(q._claim_idle({"ncpu": 1}))
        self.assertIsNone(q._claim_idle({"ncpu": 1}, "OTHER"))
        self.assertEqual(q._claim_idle({"ncpu": 1}, "B")["server_id"], "srv")

    def test_its_batch_takes_it_before_a_plain_idle_instance(self):
        q = queue()
        q._idle_instances["plain"] = info("plain")
        q._idle_instances["lane"] = info("lane", age_s=2 * HOUR, lane="B")
        self.assertEqual(q._claim_idle({"ncpu": 1}, "B")["server_id"], "lane")

    def test_a_plain_idle_instance_is_evicted_before_a_lane(self):
        q = queue()
        q._idle_instances["lane"] = info("lane", age_s=3500, lane="B")
        q._idle_instances["plain"] = info("plain", age_s=60)
        q.handler.quota_mgr.allocate()
        q._evict_idle()
        self.assertEqual(list(q._idle_instances), ["lane"])

    def test_single_jobs_are_submitted_before_iterations(self):
        q = queue()
        ready = [("b1", {"batch_id": "B"}), ("s", {}), ("b2", {"batch_id": "B"})]
        with mock.patch(
            "pype.utils.queue_base.BaseQueue._get_ready_jobs_queue_specific",
            return_value=ready,
        ):
            got = [r for r, _ in q._get_ready_jobs_queue_specific()]
        self.assertEqual(got, ["s", "b1", "b2"])


class TestIdleLanes(unittest.TestCase):
    def monitor(self, q):
        with mock.patch(
            "pype.utils.queue_base.BaseQueue._monitor_job_completion"
        ):
            q._monitor_job_completion()

    def test_past_its_hour_it_waits_briefly_for_the_next_iteration(self):
        q = queue(pending(2))
        q._idle_instances["srv"] = info(
            age_s=2 * HOUR, lane="B", idle_since=time.time()
        )
        self.monitor(q)
        self.assertIn("srv", q._idle_instances)

    def test_but_not_for_iterations_that_are_not_coming(self):
        q = queue(pending(2))
        q.handler.quota_mgr.allocate()
        q._idle_instances["srv"] = info(
            age_s=2 * HOUR, lane="B", idle_since=time.time() - 600
        )
        self.monitor(q)
        self.assertEqual(q._idle_instances, {})

    def test_a_finished_batch_frees_the_lane_for_anyone(self):
        q = queue({})
        q._idle_instances["srv"] = info(lane="B", idle_since=time.time())
        with mock.patch.object(q, "_release_lane", return_value=True):
            self.monitor(q)
        self.assertIsNone(q._idle_instances["srv"]["lane"])

    def test_a_lane_that_does_not_come_clean_is_terminated(self):
        q = queue({})
        q.handler.quota_mgr.allocate()
        q._idle_instances["srv"] = info(lane="B", idle_since=time.time())
        with mock.patch.object(q, "_release_lane", return_value=False):
            self.monitor(q)
        self.assertEqual(q._idle_instances, {})

    def test_releasing_never_touches_the_root_volume(self):
        q = queue()
        q._compute_api.get_server.return_value = {
            "volumes": {"0": {"id": "root"}, "1": {"id": "bam"}}
        }
        ok = types.SimpleNamespace(returncode=0)
        with mock.patch.object(scaleway, "_ssh_retrying", return_value=ok):
            self.assertTrue(q._release_lane(info()))
        q._storage_api.delete_volume.assert_called_once_with("bam")

    def test_volumes_stay_if_the_worker_could_not_unmount_them(self):
        q = queue()
        with mock.patch.object(scaleway, "_ssh_retrying", return_value=None):
            self.assertFalse(q._release_lane(info()))
        q._storage_api.delete_volume.assert_not_called()


class TestMergingAFinishedBatch(unittest.TestCase):
    def batch(self, statuses, extra=None):
        jobs = {
            f"j{i}": {"batch_id": "B", "status": s}
            for i, s in enumerate(statuses)
        }
        jobs.update(extra or {})
        q = queue(jobs)
        q._batch_outputs["B"] = {"/o/0.bam", "/o/1.bam"}
        q._working_registry = {
            "/o/0.bam": {"snapshot_id": "s0", "in_snapshot_path": "o/0.bam"},
            "/o/1.bam": {"snapshot_id": "s1", "in_snapshot_path": "o/1.bam"},
            "/o/1.bai": {"snapshot_id": "s1", "in_snapshot_path": "o/1.bai"},
            "/other": {"snapshot_id": "sx", "in_snapshot_path": "other"},
        }
        q._storage_api.get_snapshot.return_value = {"size": 12 * 10**9}
        q._storage_api.list_volumes.return_value = []
        q._volumes_seen = (0.0, 0.0, {})
        q._snapshot_gb_cache = {}
        q._save_working_registry = mock.Mock()
        return q

    def merge(self, q, merged=(2, 0)):
        with mock.patch.object(
            scaleway, "merge_snapshots", side_effect=list(merged)
        ) as m, mock.patch.object(
            scaleway, "_get_instance_id", return_value="me"
        ):
            q._merge_finished_batches()
        return m

    def test_it_is_merged_when_the_last_iteration_completes(self):
        q = self.batch(["completed", "completed"])
        m = self.merge(q)
        self.assertEqual(m.call_args.args[4], ["s0", "s1"])
        # every key of a merged snapshot is rewritten, not only the batch's
        self.assertEqual(
            m.call_args.args[3],
            {"s0": ["/o/0.bam"], "s1": ["/o/1.bam", "/o/1.bai"]},
        )
        self.assertEqual(q._batch_outputs, {})

    def test_not_while_an_iteration_is_still_going(self):
        q = self.batch(["completed", "running"])
        self.merge(q).assert_not_called()
        self.assertIn("B", q._batch_outputs)

    def test_not_under_a_running_job_that_reads_it(self):
        q = self.batch(
            ["completed", "completed"],
            {"reader": {"status": "running", "dependencies": ["j0"]}},
        )
        q._instance_info["reader"] = info()
        self.merge(q).assert_not_called()
        self.assertIn("B", q._batch_outputs)

    def test_a_batch_with_a_failure_is_left_as_it_is(self):
        q = self.batch(["completed", "failed"])
        self.merge(q).assert_not_called()
        self.assertEqual(q._batch_outputs, {})

    def test_the_profile_is_never_a_source(self):
        q = self.batch(["completed", "completed"])
        q._build_snapshot_ids = {"s1"}
        self.merge(q).assert_not_called()

    def test_no_merge_without_the_storage_for_it(self):
        q = self.batch(["completed", "completed"])
        q._storage_api.list_volumes.return_value = [
            {"size": 2890 * 10**9, "references": []}
        ]
        self.merge(q).assert_not_called()
        q.log.log.warning.assert_called_once()

    def test_a_failed_merge_never_fails_the_run(self):
        q = self.batch(["completed", "completed"])
        self.merge(q, merged=[RuntimeError("volumes.16")])
        q._save_working_registry.assert_not_called()


class TestTheWorkerKeepsWhatItRestored(unittest.TestCase):
    def setUp(self):
        import tempfile

        self.root = tempfile.mkdtemp()
        for p in (
            mock.patch.object(scaleway, "_KEPT_ROOT", self.root),
            mock.patch.dict("os.environ", {"PYPE_SCW_KEEP_INPUTS": "1"}),
            mock.patch.object(scaleway.subprocess, "run"),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.restore = mock.patch.object(
            scaleway, "_restore_and_mount", return_value=("vol-1", "/dev/sdb")
        ).start()
        self.addCleanup(self.restore.stop)
        b = StorageBackend.__new__(StorageBackend)
        b.log = types.SimpleNamespace(log=mock.Mock())
        b._server_id = "srv"
        b._storage_api = mock.Mock()
        b._vol_ids, b._mounts, b._lower_dirs, b._bind_paths = [], [], [], []
        b._kept_vol_ids = set()
        b._manifest_add = b._manifest_remove = mock.Mock()
        self.b = b

    def mount(self, mounted):
        from pathlib import Path

        with mock.patch.object(
            scaleway.os.path, "ismount", return_value=mounted
        ):
            return self.b._restore_or_reuse(
                "snap", "p-", Path(self.root) / "job-mount", "input"
            )

    def test_the_first_iteration_restores_under_the_kept_root(self):
        self.assertEqual(self.mount(False), "vol-1")
        self.assertTrue(
            str(self.restore.call_args.args[4]).endswith("/snap")
        )

    def test_the_next_one_finds_it_and_restores_nothing(self):
        self.mount(False)
        self.restore.reset_mock()
        self.assertEqual(self.mount(True), "vol-1")
        self.restore.assert_not_called()

    def test_cleanup_leaves_a_kept_volume_attached(self):
        self.b._vol_ids = [self.mount(False), "scratch"]
        self.b.cleanup()
        self.b._storage_api.delete_volume.assert_called_once_with("scratch")

    def test_off_a_lane_nothing_is_kept(self):
        with mock.patch.dict("os.environ", {"PYPE_SCW_KEEP_INPUTS": ""}):
            self.b._vol_ids = [self.mount(False)]
            self.b.cleanup()
        self.b._storage_api.delete_volume.assert_called_once_with("vol-1")

    def test_an_input_the_iteration_does_not_read_is_released(self):
        self.mount(False)
        with mock.patch.object(scaleway, "_discard_mounted_volume") as drop:
            self.b._drop_unneeded_kept({"snap"})
            drop.assert_not_called()
            self.b._drop_unneeded_kept({"another"})
        self.assertEqual(drop.call_args.args[2], "vol-1")

    def test_a_kept_snapshot_needs_no_attach_slot(self):
        self.b._storage_api.count_attached_volumes.return_value = 16
        with mock.patch.object(scaleway.os.path, "ismount", return_value=True):
            self.assertEqual(
                self.b._mountable_inputs({"a": ["/x"], "b": ["/y"]}),
                ["a", "b"],
            )

    def test_the_job_script_marks_a_lane(self):
        q = ScalewayQueue.__new__(ScalewayQueue)
        q._secret_key, q._zone, q._project_id = "k", "fr-par-1", None
        q._workflow_slug, q._run_fingerprint = "wf", "abc123"
        self.assertIn(
            "PYPE_SCW_KEEP_INPUTS='1'",
            q._job_script("pype x", None, keep_inputs=True),
        )
        self.assertNotIn("KEEP_INPUTS", q._job_script("pype x", None))


if __name__ == "__main__":
    unittest.main()
