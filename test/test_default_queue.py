"""A run without --queue goes to dry_run, every time.

The default used to be the first name of an unordered listing, so the same
command went to lsf, parallel, pbs or dry_run from one invocation to the next.
"""

import types
import unittest
from unittest import mock

from pype.modules import pipelines


def default_for(names, **attrs):
    package = types.SimpleNamespace(__path__=["/q"], **attrs)
    with mock.patch.object(pipelines, "PYPE_QUEUES", package), mock.patch.object(
        pipelines, "get_modules_names", return_value=list(names)
    ):
        return pipelines._get_queue_system()


class TestDefaultQueue(unittest.TestCase):
    def test_it_is_dry_run_whatever_the_listing_order(self):
        for names in (["lsf", "dry_run", "parallel"], ["parallel", "lsf", "dry_run"]):
            queues, default = default_for(names)
            self.assertEqual(default, "dry_run")
            self.assertEqual(queues, ["dry_run", "lsf", "parallel"])

    def test_a_queue_package_may_name_its_own(self):
        self.assertEqual(default_for(["dry_run", "slurm"], default="slurm")[1], "slurm")

    def test_a_named_default_that_does_not_exist_is_ignored(self):
        self.assertEqual(default_for(["dry_run", "slurm"], default="sge")[1], "dry_run")

    def test_without_dry_run_it_is_still_deterministic(self):
        self.assertEqual(default_for(["slurm", "lsf"])[1], "lsf")


if __name__ == "__main__":
    unittest.main()
