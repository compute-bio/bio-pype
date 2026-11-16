"""The coordinator admits a job only if its volumes fit the project quota.

The first real run hit the 3000 GB block storage quota 652 times: every worker
restored its own inputs and found the project full only after it had booted and
was billing. Storage is now decided before an instance exists.
"""

import types
import unittest
from unittest import mock

from pype.pype_modules.queues import scaleway
from pype.pype_modules.queues.scaleway import ScalewayQueue

GB = 1_000_000_000


def queue(volumes=(), registry=None, build=()):
    q = ScalewayQueue.__new__(ScalewayQueue)
    q.log = types.SimpleNamespace(log=mock.Mock())
    q._instance_info = {}
    q._volumes_seen = (0.0, 0.0, {})
    q._snapshot_gb_cache = {}
    q._storage_deferred = set()
    q._working_registry = registry or {}
    q._build_snapshot_ids = set(build)
    q._storage_api = mock.Mock()
    q._storage_api.list_volumes.return_value = list(volumes)
    q._storage_api.get_snapshot.side_effect = lambda s: {
        "size": {"bam": 115 * GB, "ref": 30 * GB, "tiny": GB}[s]
    }
    return q


def volume(gb, server=None):
    refs = [{"product_resource_id": server}] if server else []
    return {"size": gb * GB, "references": refs}


def job(command, scratch_gb=50):
    return {"command": command, "requirements": {"scratch_gb": scratch_gb}}


class TestEstimatingAJob(unittest.TestCase):
    def test_inputs_named_on_the_command_line_are_counted(self):
        q = queue(registry={"/d/x.bam": {"snapshot_id": "bam"}})
        # root 20 + bam 115 + scratch and its harvest copy 2 * 50
        self.assertEqual(q._job_storage_gb(job("s --in /d/x.bam")), 235)

    def test_a_companion_and_a_directory_resolve_like_on_the_worker(self):
        q = queue(
            registry={
                "/d/x.bam.bai": {"snapshot_id": "tiny"},
                "/d/parts/a.bam": {"snapshot_id": "bam"},
            }
        )
        self.assertEqual(
            q._job_storage_gb(job("s --in /d/x.bam --dir /d/parts/")), 236
        )

    def test_a_snapshot_shared_by_two_inputs_is_one_volume(self):
        q = queue(
            registry={
                "/d/x.bam": {"snapshot_id": "bam"},
                "/d/y.bam": {"snapshot_id": "bam"},
            }
        )
        self.assertEqual(
            q._job_storage_gb(job("s /d/x.bam /d/y.bam")), 235
        )

    def test_the_profile_is_always_counted(self):
        q = queue(build={"ref"})
        self.assertEqual(q._job_storage_gb(job("s --x 1")), 150)

    def test_an_unreadable_snapshot_is_asked_again_next_time(self):
        q = queue(registry={"/d/x.bam": {"snapshot_id": "bam"}})
        q._storage_api.get_snapshot.side_effect = RuntimeError("503")
        self.assertEqual(q._job_storage_gb(job("s /d/x.bam")), 120)
        self.assertEqual(q._snapshot_gb_cache, {})


class TestAdmission(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.multiple(
            scaleway, _VOLUME_QUOTA_GB=1000.0, _VOLUME_QUOTA_RESERVE_GB=100.0
        )
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_job_that_fits_is_admitted(self):
        self.assertTrue(queue([volume(500)])._storage_admits("j", 400))

    def test_a_job_that_does_not_fit_waits_and_says_so_once(self):
        q = queue([volume(600, "srv-1")])
        q._instance_info["other"] = {"server_id": "srv-1", "storage_gb": 600}
        self.assertFalse(q._storage_admits("j", 400))
        self.assertFalse(q._storage_admits("j", 400))
        self.assertEqual(q.log.log.info.call_count, 1)

    def test_an_admitted_job_holds_what_it_has_not_created_yet(self):
        # Nothing provisioned so far, but 600 GB are promised to srv-1.
        q = queue([])
        q._instance_info["other"] = {"server_id": "srv-1", "storage_gb": 600}
        self.assertFalse(q._storage_admits("j", 400))

    def test_a_job_using_more_than_estimated_is_counted_as_it_is(self):
        q = queue([volume(700, "srv-1")])
        q._instance_info["other"] = {"server_id": "srv-1", "storage_gb": 100}
        self.assertEqual(q._storage_committed_gb(), 700)

    def test_volumes_of_anyone_else_count(self):
        q = queue([volume(800)])
        q._instance_info["other"] = {"server_id": "srv-1", "storage_gb": 0}
        self.assertFalse(q._storage_admits("j", 200))

    def test_with_nothing_running_it_is_submitted_rather_than_deadlocked(self):
        q = queue([volume(950)])
        self.assertTrue(q._storage_admits("j", 400))
        q.log.log.warning.assert_called_once()

    def test_an_unlistable_project_does_not_block_the_run(self):
        q = queue()
        q._storage_api.list_volumes.side_effect = RuntimeError("503")
        q._instance_info["other"] = {"server_id": "srv-1", "storage_gb": 900}
        self.assertTrue(q._storage_admits("j", 400))

    def test_one_listing_serves_a_whole_cycle(self):
        q = queue([volume(100)])
        q._storage_admits("a", 10)
        q._storage_admits("b", 10)
        self.assertEqual(q._storage_api.list_volumes.call_count, 1)


if __name__ == "__main__":
    unittest.main()
