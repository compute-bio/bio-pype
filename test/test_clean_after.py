# cSpell:word pype

"""``clean_after``: a step removes what it consumed once its job completed.

The step declares paths (same value syntax as arguments); the pipeline stores
them on the job; the queue removes them through the storage backend when the
job completes, and never when it fails.
"""

import os
import shutil
import sys
import tempfile
import types
import unittest
from io import StringIO
from unittest import mock

import yaml

from pype import argparse
from pype.exceptions import PipelineDependencyError
from pype.modules.pipelines import pipelines
from pype.pype_modules.queues.scaleway import ScalewayQueue
from pype.utils.overlay import DirectStorageBackend
from pype.utils.pipeline import Pipeline, step_arguments
from pype.utils.queue_base import BaseQueue

LOG_ROOT = "test/data/tmp/clean_after"


def _log():
    return types.SimpleNamespace(log=mock.Mock())


class TestParse(unittest.TestCase):
    def test_only_a_snippet_may_clean(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        path = os.path.join(tmp, "bad.yaml")
        with open(path, "wt") as handle:
            yaml.safe_dump(
                {
                    "info": {"description": "x", "api": "2.1.0"},
                    "steps": {
                        "a": {
                            "name": "lower_fa",
                            "type": "batch_snippet",
                            "arguments": {},
                            "clean_after": ["x"],
                        }
                    },
                },
                handle,
            )
        with self.assertRaises(PipelineDependencyError):
            Pipeline(path, "bad")

    def test_a_value_used_only_in_clean_after_is_a_pipeline_argument(self):
        # e.g. a nested pipeline handed extra intermediates to remove by its caller
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        path = os.path.join(tmp, "extra.yaml")
        with open(path, "wt") as handle:
            yaml.safe_dump(
                {
                    "info": {"description": "x", "api": "2.1.0"},
                    "steps": {
                        "a": {
                            "name": "lower_fa",
                            "type": "snippet",
                            "arguments": {"-i": "%(in_fa)s", "-o": "%(out_fa)s"},
                            "clean_after": ["%(in_fa)s", "%(extra)s"],
                        }
                    },
                },
                handle,
            )
        pipeline = Pipeline(path, "extra")
        values = {
            arg.value
            for item in pipeline.pipelineitems
            for arg in step_arguments(item)
        }
        self.assertEqual(values, {"%(in_fa)s", "%(out_fa)s", "%(extra)s"})


class TestDryRun(unittest.TestCase):
    def setUp(self):
        self.held, sys.stdout = sys.stdout, StringIO()
        self.parser = argparse.ArgumentParser(prog="pype", description="Test")
        self.subparsers = self.parser.add_subparsers(dest="modules")
        shutil.rmtree(LOG_ROOT, ignore_errors=True)
        os.makedirs(LOG_ROOT)

    def tearDown(self):
        sys.stdout = self.held
        shutil.rmtree(LOG_ROOT, ignore_errors=True)

    def test_paths_are_recorded_on_the_consuming_job_only(self):
        pipelines(
            self.subparsers,
            None,
            ["--queue", "dry_run", "--log", LOG_ROOT, "clean_after_test"]
            + ["--in_fa", "a.fa", "--mid_fa", "m.low", "--out_fa", "o.cpl"],
            "test_path",
        )
        run = sorted(os.listdir(LOG_ROOT))[-1]
        with open(os.path.join(LOG_ROOT, run, "pipeline_runtime.yaml")) as f:
            data = yaml.safe_load(f)
        jobs = {
            j["name"]: j for k, j in data.items() if not k.startswith("__")
        }
        self.assertEqual(jobs["complement_fa"]["clean_after"], ["m.low"])
        self.assertNotIn("clean_after", jobs["lower_fa"])


class TestDirectBackend(unittest.TestCase):
    def test_removes_files_and_directories_and_tolerates_missing(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        f = os.path.join(tmp, "f.txt")
        d = os.path.join(tmp, "dir")
        open(f, "w").close()
        os.makedirs(os.path.join(d, "sub"))
        gone = os.path.join(tmp, "never")
        result = DirectStorageBackend(_log()).remove([f, d, gone])
        self.assertEqual(result, {f: True, d: True, gone: True})
        self.assertFalse(os.path.exists(f) or os.path.exists(d))


class _Q(BaseQueue):
    """Only the hook under test; nothing else is touched."""

    def __init__(self, job):
        self.log = _log()
        self.runtime = mock.Mock()
        self.runtime.read.return_value = {"j": job}
        self.cleaned = []

    def _clean_outputs(self, paths):
        self.cleaned.append(paths)


_Q.__abstractmethods__ = frozenset()


class TestHook(unittest.TestCase):
    def test_cleans_declared_paths(self):
        q = _Q({"clean_after": ["/a", "/b"]})
        q._clean_after_completion("j")
        self.assertEqual(q.cleaned, [["/a", "/b"]])

    def test_nothing_declared_nothing_cleaned(self):
        q = _Q({})
        q._clean_after_completion("j")
        self.assertEqual(q.cleaned, [])

    def test_a_failing_clean_never_raises(self):
        q = _Q({"clean_after": ["/a"]})
        q._clean_outputs = mock.Mock(side_effect=RuntimeError("boom"))
        q._clean_after_completion("j")
        q.log.log.warning.assert_called_once()


class TestUnobservedCompletion(unittest.TestCase):
    """A job completed while no coordinator watched (walltime, then resume)."""

    def test_startup_cleans_completed_jobs_only(self):
        q = _Q({})
        jobs = {
            "done": {"status": "completed", "clean_after": ["/a"]},
            "failed": {"status": "failed", "clean_after": ["/b"]},
            "pending": {"status": "pending", "clean_after": ["/c"]},
            "plain": {"status": "completed"},
            "__pipeline_metadata__": {"status": "completed"},
        }
        q.runtime.read.return_value = jobs
        q.runtime.job_entries.return_value = {
            k: v for k, v in jobs.items() if not k.startswith("__")
        }
        q._clean_after_unobserved_completions()
        self.assertEqual(q.cleaned, [["/a"]])


def _scaleway(registry, build=()):
    q = ScalewayQueue.__new__(ScalewayQueue)
    q.log = _log()
    q._working_registry = registry
    q._build_snapshot_ids = set(build)
    q._save_working_registry = mock.Mock()
    q._storage_api = mock.Mock()
    q._storage_api.get_snapshot.return_value = {"references": []}
    return q


def _entry(snap):
    return {"snapshot_id": snap, "in_snapshot_path": "x"}


class TestScaleway(unittest.TestCase):
    def test_emptied_snapshot_is_deleted_and_registry_saved(self):
        q = _scaleway({"/d/p1": _entry("s1"), "/d/keep": _entry("s2")})
        q._clean_outputs(["/d/p1"])
        self.assertEqual(list(q._working_registry), ["/d/keep"])
        q._storage_api.delete_snapshot.assert_called_once_with("s1")
        q._save_working_registry.assert_called_once()

    def test_directory_matches_by_prefix(self):
        q = _scaleway({"/d/parts/a": _entry("s1"), "/d/partsX": _entry("s2")})
        q._clean_outputs(["/d/parts"])
        self.assertEqual(list(q._working_registry), ["/d/partsX"])

    def test_snapshot_still_holding_other_outputs_is_kept(self):
        q = _scaleway({"/d/p": _entry("s1"), "/d/other": _entry("s1")})
        q._clean_outputs(["/d/p"])
        q._storage_api.delete_snapshot.assert_not_called()

    def test_profile_build_snapshot_is_never_deleted(self):
        q = _scaleway({"/ref/model": _entry("s1")}, build={"s1"})
        q._clean_outputs(["/ref/model"])
        q._storage_api.delete_snapshot.assert_not_called()

    def test_referenced_snapshot_is_kept(self):
        q = _scaleway({"/d/p": _entry("s1")})
        q._storage_api.get_snapshot.return_value = {"references": ["vol"]}
        q._clean_outputs(["/d/p"])
        q._storage_api.delete_snapshot.assert_not_called()

    def test_unknown_path_changes_nothing(self):
        q = _scaleway({"/d/p": _entry("s1")})
        q._clean_outputs(["/nowhere"])
        q._save_working_registry.assert_not_called()


if __name__ == "__main__":
    unittest.main()
