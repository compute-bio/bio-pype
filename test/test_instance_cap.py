"""The instance cap is consulted, not merely counted.

slurm and lsf have always overridden `_admits_another_job`; scaleway never
did, so `ScalewayQuotaManager` kept a tally through `allocate`/`release` that
nothing ever read. A real run showed 14 instances against a cap of 8 and
`available_slots: -6`, and the surplus came back from Scaleway as
`quotas_exceeded`, which read like a provider limit and was ours.
"""

import types
import unittest
from unittest import mock

from pype.pype_modules.queues.scaleway import (
    ScalewayCommandHandler,
    ScalewayQueue,
)
from pype.utils.queue_base import BaseQueue


def queue(max_jobs):
    q = ScalewayQueue.__new__(ScalewayQueue)
    q.log = types.SimpleNamespace(log=mock.Mock())
    q.handler = ScalewayCommandHandler(mock.Mock(), max_jobs)
    q._idle_instances = {}
    return q


class TestTheCapIsEnforced(unittest.TestCase):
    def test_an_empty_queue_admits(self):
        self.assertTrue(queue(8)._admits_another_job())

    def test_a_full_queue_refuses(self):
        q = queue(2)
        q.handler.quota_mgr.allocate()
        q.handler.quota_mgr.allocate()
        self.assertFalse(q._admits_another_job())

    def test_releasing_admits_again(self):
        q = queue(1)
        q.handler.quota_mgr.allocate()
        self.assertFalse(q._admits_another_job())
        q.handler.quota_mgr.release()
        self.assertTrue(q._admits_another_job())

    def test_available_slots_never_goes_negative_while_enforced(self):
        """-6 was the symptom that the cap was counted and not consulted."""
        q = queue(3)
        for _ in range(10):
            if q._admits_another_job():
                q.handler.quota_mgr.allocate()
        stats = q.handler.quota_mgr.get_stats()
        self.assertEqual(stats["current_jobs"], 3)
        self.assertEqual(stats["available_slots"], 0)

    def test_scaleway_no_longer_inherits_the_permissive_default(self):
        """The base returns True unconditionally; that was the whole bug."""
        self.assertIsNot(
            ScalewayQueue._admits_another_job, BaseQueue._admits_another_job
        )


if __name__ == "__main__":
    unittest.main()
