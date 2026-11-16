"""A finished worker is kept for the next job while its paid hour lasts.

Scaleway bills an instance for at least an hour, but the queue used to
terminate it the moment its job ended, so a five minute step paid for sixty and
the next step paid for another sixty on a new instance.
"""

import time
import types
import unittest
from unittest import mock

from pype.pype_modules.queues import scaleway
from pype.pype_modules.queues.scaleway import (
    ScalewayCommandHandler,
    ScalewayQueue,
    _scaled_requirements,
)
from pype.utils.runtime import JobStatus

TYPES = {
    "SMALL": {"ncpus": 2, "ram": 4 * 1024**3, "gpu": 0, "hourly_price": 0.1},
    "BIG": {"ncpus": 8, "ram": 32 * 1024**3, "gpu": 0, "hourly_price": 0.4},
    "HUGE": {"ncpus": 16, "ram": 64 * 1024**3, "gpu": 0, "hourly_price": 0.8},
    "GPU": {"ncpus": 8, "ram": 32 * 1024**3, "gpu": 1, "hourly_price": 2.0},
}


def queue(max_jobs=8):
    q = ScalewayQueue.__new__(ScalewayQueue)
    q.log = types.SimpleNamespace(log=mock.Mock())
    q.handler = ScalewayCommandHandler(mock.Mock(), max_jobs)
    q._idle_instances = {}
    q._instance_info = {}
    q._batch_outputs = {}
    q._batch_durations = {}
    q.scheduler = None
    q._server_types = TYPES
    q._storage_api = mock.Mock()
    q._storage_api.count_attached_volumes.return_value = 1
    q._compute_api = mock.Mock()
    q.shutdown_pending = False
    return q


def info(server_id="srv", server_type="SMALL", age_s=600):
    return {
        "server_id": server_id,
        "server_type": server_type,
        "ip": "1.2.3.4",
        "created_at": time.time() - age_s,
    }


class TestGoingIdle(unittest.TestCase):
    def finalize(self, q, status, i=None):
        i = i or info()
        q._instance_info["run"] = i
        q.handler.quota_mgr.allocate()
        q._finalize_instance("run", i, status)
        return i

    def test_a_completed_job_leaves_an_idle_instance(self):
        q = queue()
        self.finalize(q, JobStatus.COMPLETED)
        self.assertIn("srv", q._idle_instances)
        q._compute_api.server_action.assert_not_called()

    def test_the_quota_slot_stays_taken(self):
        q = queue()
        self.finalize(q, JobStatus.COMPLETED)
        self.assertEqual(q.handler.quota_mgr.get_current_queue_count(), 1)

    def test_a_failed_job_terminates_it(self):
        for status in (JobStatus.FAILED, JobStatus.CANCELLED):
            q = queue()
            self.finalize(q, status)
            self.assertEqual(q._idle_instances, {})
            q._compute_api.server_action.assert_called_once_with(
                "srv", "terminate"
            )
            self.assertEqual(q.handler.quota_mgr.get_current_queue_count(), 0)

    def test_flag_keeps_the_instance_of_a_nonzero_exit_only(self):
        cases = [("1", True), ("0", False), (None, False)]
        for code, kept in cases:
            q = queue()
            i = info()
            if code is not None:
                i["exit_code"] = code
            with mock.patch.object(scaleway, "_REUSE_AFTER_FAILURE", True):
                self.finalize(q, JobStatus.FAILED, i)
            self.assertEqual("srv" in q._idle_instances, kept, code)

    def test_flag_off_terminates_a_nonzero_exit(self):
        q = queue()
        i = info()
        i["exit_code"] = "1"
        self.finalize(q, JobStatus.FAILED, i)
        self.assertEqual(q._idle_instances, {})

    def test_a_leftover_volume_terminates_it(self):
        q = queue()
        q._storage_api.count_attached_volumes.return_value = 2
        self.finalize(q, JobStatus.COMPLETED)
        self.assertEqual(q._idle_instances, {})

    def test_an_expiring_hour_terminates_it(self):
        q = queue()
        self.finalize(q, JobStatus.COMPLETED, info(age_s=3500))
        self.assertEqual(q._idle_instances, {})

    def test_shutdown_terminates_it(self):
        q = queue()
        q.shutdown_pending = True
        self.finalize(q, JobStatus.COMPLETED)
        self.assertEqual(q._idle_instances, {})

    def test_ttl_zero_turns_it_off(self):
        q = queue()
        with mock.patch.object(scaleway, "_INSTANCE_REUSE_TTL_S", 0):
            self.finalize(q, JobStatus.COMPLETED)
        self.assertEqual(q._idle_instances, {})


class TestClaiming(unittest.TestCase):
    def idle(self, q, *infos):
        q._idle_instances = {i["server_id"]: i for i in infos}

    def test_takes_the_smallest_that_fits(self):
        q = queue()
        self.idle(
            q, info("a", "HUGE"), info("b", "BIG"), info("c", "SMALL")
        )
        got = q._claim_idle({"ncpu": 4, "mem": "8G"})
        self.assertEqual(got["server_id"], "b")
        self.assertNotIn("b", q._idle_instances)

    def test_ties_go_to_the_one_expiring_first(self):
        q = queue()
        self.idle(q, info("new", "BIG", 100), info("old", "BIG", 2000))
        self.assertEqual(q._claim_idle({"ncpu": 4})["server_id"], "old")

    def test_nothing_fits(self):
        q = queue()
        self.idle(q, info("a", "SMALL"))
        self.assertIsNone(q._claim_idle({"ncpu": 4}))
        self.assertIn("a", q._idle_instances)

    def test_a_cpu_job_never_takes_a_gpu_instance(self):
        q = queue()
        self.idle(q, info("g", "GPU"))
        self.assertIsNone(q._claim_idle({"ncpu": 1}))

    def test_a_gpu_job_only_takes_a_gpu_instance(self):
        q = queue()
        self.idle(q, info("b", "BIG"), info("g", "GPU"))
        self.assertEqual(
            q._claim_idle({"ncpu": 1, "gpu": 1})["server_id"], "g"
        )

    def test_an_expiring_instance_is_not_offered(self):
        q = queue()
        self.idle(q, info("a", "BIG", age_s=3500))
        self.assertIsNone(q._claim_idle({"ncpu": 1}))


class TestCapAndExpiry(unittest.TestCase):
    def test_idle_instances_never_block_admission(self):
        q = queue(1)
        q.handler.quota_mgr.allocate()
        q._idle_instances = {"a": info("a")}
        self.assertTrue(q._admits_another_job())

    def test_full_cap_with_nothing_idle_refuses(self):
        q = queue(1)
        q.handler.quota_mgr.allocate()
        self.assertFalse(q._admits_another_job())

    def test_eviction_takes_the_one_closest_to_expiry_and_frees_the_slot(self):
        q = queue(2)
        q.handler.quota_mgr.allocate()
        q.handler.quota_mgr.allocate()
        q._idle_instances = {
            "fresh": info("fresh", age_s=100),
            "old": info("old", age_s=3000),
        }
        self.assertTrue(q._evict_idle())
        self.assertEqual(list(q._idle_instances), ["fresh"])
        q._compute_api.server_action.assert_called_once_with(
            "old", "terminate"
        )
        self.assertEqual(q.handler.quota_mgr.get_current_queue_count(), 1)

    def test_nothing_to_evict(self):
        self.assertFalse(queue()._evict_idle())

    def test_expired_idle_instances_are_reaped(self):
        q = queue()
        q.handler.quota_mgr.allocate()
        q._idle_instances = {"a": info("a", age_s=3550)}
        with mock.patch(
            "pype.utils.queue_base.BaseQueue._monitor_job_completion"
        ):
            q._monitor_job_completion()
        self.assertEqual(q._idle_instances, {})
        self.assertEqual(q.handler.quota_mgr.get_current_queue_count(), 0)

    def test_cleanup_terminates_idle_instances_too(self):
        q = queue()
        q._idle_instances = {"a": info("a"), "b": info("b")}
        q._terminate_tracked_instances("queue cleanup")
        self.assertEqual(q._idle_instances, {})
        self.assertEqual(q._compute_api.server_action.call_count, 2)


class TestReuse(unittest.TestCase):
    def run_reuse(self, q, results):
        i = {**info(), "seeded": False, "provision_error": None}
        q._ssh_key_path = "/k"
        q._working_registry = {"p": {"snapshot_id": "s"}}
        q._registry_path = lambda: "/var/lib/pype/snapshot_registry.json"
        with mock.patch.object(
            scaleway, "_ssh_run", side_effect=results
        ) as ssh:
            q._reuse_instance("run", i, "echo job")
        return i, ssh

    def ok(self):
        return types.SimpleNamespace(returncode=0, stderr="", stdout="")

    def test_clears_stale_markers_then_ships_registry_and_script(self):
        q = queue()
        i, ssh = self.run_reuse(q, [self.ok(), self.ok()])
        first, second = (c.args[1] for c in ssh.call_args_list)
        self.assertIn(scaleway._MARKER_EXIT_CODE, first)
        self.assertIn(scaleway._MARKER_JOB_STARTED, first)
        self.assertIn("[r]un_job", first)
        self.assertIn('"snapshot_id": "s"', ssh.call_args_list[0].kwargs["input"])
        self.assertEqual(ssh.call_args_list[1].kwargs["input"], "echo job")
        self.assertIn("run_job_", second)
        self.assertTrue(i["seeded"])

    def test_a_failure_fails_the_job_instead_of_hanging(self):
        q = queue()
        bad = types.SimpleNamespace(returncode=1, stderr="boom", stdout="")
        i, _ = self.run_reuse(q, [bad])
        self.assertFalse(i["seeded"])
        self.assertIn("boom", i["provision_error"])


class TestScaling(unittest.TestCase):
    def test_raised_to_the_instance(self):
        got = _scaled_requirements({"ncpu": 2, "mem": "4G"}, TYPES["BIG"])
        self.assertEqual(got, {"ncpu": 8, "mem": "32G"})

    def test_never_lowered(self):
        got = _scaled_requirements({"ncpu": 16, "mem": "60G"}, TYPES["BIG"])
        self.assertEqual(got, {"ncpu": 16, "mem": "60G"})

    def test_command_carries_it_and_the_stored_one_is_untouched(self):
        q = queue()
        cmd = "PYPE_SNIPPET_REQUIREMENTS='{\"ncpu\": 2}' pype snippets x"
        out = q._scale_command(cmd, {"ncpu": 2, "mem": "4G"}, "BIG")
        self.assertIn('"ncpu": 8', out)
        self.assertIn("32G", out)
        self.assertIn('"ncpu": 2', cmd)

    def test_injected_when_absent(self):
        q = queue()
        out = q._scale_command("pype snippets x", {"ncpu": 1}, "BIG")
        self.assertTrue(out.startswith("PYPE_SNIPPET_REQUIREMENTS="))

    def test_unknown_type_leaves_the_command_alone(self):
        q = queue()
        self.assertEqual(q._scale_command("c", {}, "NOPE"), "c")


if __name__ == "__main__":
    unittest.main()
