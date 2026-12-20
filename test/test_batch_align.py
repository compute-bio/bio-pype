##
# cSpell:word pype, compl

"""Per-iteration batch dependency alignment (``batch_align``).

Without ``batch_align`` a batch step's iterations all wait for every iteration
of an upstream batch step. These tests pin the opt-in behaviour that narrows
each iteration to just the producer iteration it actually consumes.
"""

import os
import re
import shutil
import sys
import tempfile
import unittest
from io import StringIO

import yaml

from pype import argparse
from pype.exceptions import PipelineDependencyError, PipelineItemError
from pype.modules.pipelines import pipelines
from pype.utils.pipeline import Pipeline, _normalize_batch_align

LOG_ROOT = "test/data/tmp/batch_align"


def _run(subparsers, pipeline_name, argv):
    """Dry-run a pipeline and return {job label: [dependency job labels]}.

    The test snippets share one friendly_name across every batch iteration, so
    jobs are labelled '<snippet>:<output file>' — the -o value in the recorded
    command — to tell the iterations apart.
    """
    pipelines(
        subparsers,
        None,
        ["--queue", "dry_run", "--log", LOG_ROOT, pipeline_name] + argv,
        "test_path",
    )
    runs = sorted(os.listdir(LOG_ROOT))
    runtime = os.path.join(LOG_ROOT, runs[-1], "pipeline_runtime.yaml")
    with open(runtime, "rt") as handle:
        data = yaml.safe_load(handle)
    labels = {}
    for run_id, job in data.items():
        if run_id.startswith("__"):
            continue
        output = re.search(r"-o (\S+)", job.get("command", ""))
        labels[run_id] = "%s:%s" % (
            job["name"],
            output.group(1) if output else "?",
        )
    return {
        labels[run_id]: sorted(
            labels.get(dep, dep) for dep in (job.get("dependencies") or [])
        )
        for run_id, job in data.items()
        if not run_id.startswith("__")
    }


class TestNormalizeBatchAlign(unittest.TestCase):
    """The list/dict duality mirrors 'columns' on batch_file_arg."""

    def test_empty(self):
        self.assertEqual(_normalize_batch_align(None), {})
        self.assertEqual(_normalize_batch_align([]), {})

    def test_list_form_is_positional(self):
        self.assertEqual(
            _normalize_batch_align(["step_a", "step_b.sub"]),
            {"step_a": None, "step_b.sub": None},
        )

    def test_dict_form_strips_dashes(self):
        self.assertEqual(
            _normalize_batch_align({"step_a": "--sample_name"}),
            {"step_a": "sample_name"},
        )


class TestBatchAlignValidation(unittest.TestCase):
    """Static checks raised from Pipeline._validate_dependencies."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _pipeline(self, steps):
        path = os.path.join(self.tmp, "aligned.yaml")
        with open(path, "wt") as handle:
            yaml.safe_dump(
                {"info": {"description": "x", "api": "2.1.0"}, "steps": steps},
                handle,
            )
        return Pipeline(path, "aligned")

    def test_align_on_non_batch_step_rejected(self):
        with self.assertRaises(PipelineDependencyError):
            self._pipeline(
                {
                    "a": {
                        "name": "lower_fa",
                        "type": "batch_snippet",
                        "arguments": {},
                    },
                    "b": {
                        "name": "complement_fa",
                        "type": "snippet",
                        "arguments": {},
                        "depends_on": ["a"],
                        "batch_align": ["a"],
                    },
                }
            )

    def test_align_dep_must_be_declared(self):
        with self.assertRaises(PipelineDependencyError):
            self._pipeline(
                {
                    "a": {
                        "name": "lower_fa",
                        "type": "batch_snippet",
                        "arguments": {},
                    },
                    "b": {
                        "name": "complement_fa",
                        "type": "batch_snippet",
                        "arguments": {},
                        "depends_on": [],
                        "batch_align": ["a"],
                    },
                }
            )

    def test_align_producer_must_be_a_batch_step(self):
        with self.assertRaises(PipelineDependencyError):
            self._pipeline(
                {
                    "a": {
                        "name": "lower_fa",
                        "type": "snippet",
                        "arguments": {},
                    },
                    "b": {
                        "name": "complement_fa",
                        "type": "batch_snippet",
                        "arguments": {},
                        "depends_on": ["a"],
                        "batch_align": ["a"],
                    },
                }
            )


class TestDeepDottedDependency(unittest.TestCase):
    """A dotted dependency may name a step any number of pipelines down."""

    setUp = TestBatchAlignValidation.setUp
    tearDown = TestBatchAlignValidation.tearDown
    _pipeline = TestBatchAlignValidation._pipeline

    def _deep(self, dep):
        return self._pipeline(
            {
                "step_mid": {
                    "name": "deep_dep_mid",
                    "type": "pipeline",
                    "arguments": {},
                },
                "b": {
                    "name": "complement_fa",
                    "type": "snippet",
                    "arguments": {},
                    "depends_on": [dep],
                },
            }
        )

    def test_two_levels_down_is_accepted(self):
        self._deep("step_mid.step_sub.step_lower")

    def test_a_snippet_in_the_middle_is_rejected(self):
        with self.assertRaisesRegex(PipelineDependencyError, "not a pipeline"):
            self._deep("step_mid.step_rev.step_lower")

    def test_an_unknown_deep_step_is_rejected(self):
        with self.assertRaisesRegex(PipelineDependencyError, "not a step"):
            self._deep("step_mid.step_sub.step_nope")


class TestBatchAlignRuntime(unittest.TestCase):

    def setUp(self):
        self.held, sys.stdout = sys.stdout, StringIO()
        self.parser = argparse.ArgumentParser(prog="pype", description="Test")
        self.subparsers = self.parser.add_subparsers(dest="modules")
        shutil.rmtree(LOG_ROOT, ignore_errors=True)
        os.makedirs(LOG_ROOT)

    def tearDown(self):
        sys.stdout = self.held
        shutil.rmtree(LOG_ROOT, ignore_errors=True)

    def test_keyed_alignment_narrows_dependencies(self):
        dag = _run(
            self.subparsers,
            "batch_align_test",
            [
                "--input_fa",
                "a.fa",
                "b.fa",
                "c.fa",
                "--lower_fa",
                "a.low",
                "b.low",
                "c.low",
                "--compl_fa",
                "a.cpl",
                "b.cpl",
                "c.cpl",
            ],
        )
        for tag in ("a", "b", "c"):
            self.assertEqual(
                dag["complement_fa:%s.cpl" % tag],
                ["lower_fa:%s.low" % tag],
                "complement_fa for %s should wait only on its own lower_fa"
                % tag,
            )

    def test_dry_run_records_the_batch(self):
        """Each batch step's iterations share one batch_id (DAG viewers group on it)."""
        _run(
            self.subparsers,
            "batch_align_test",
            ["--input_fa", "a.fa", "b.fa", "--lower_fa", "a.low", "b.low",
             "--compl_fa", "a.cpl", "b.cpl"],
        )  # fmt: skip
        run = sorted(os.listdir(LOG_ROOT))[-1]
        with open(os.path.join(LOG_ROOT, run, "pipeline_runtime.yaml")) as fh:
            jobs = [j for k, j in yaml.safe_load(fh).items() if not k.startswith("__")]
        batches = {}
        for j in jobs:
            batches.setdefault(j["name"], set()).add(j.get("batch_id"))
        for name in ("lower_fa", "complement_fa"):
            self.assertEqual(len(batches[name]), 1, name)
            self.assertIsNotNone(next(iter(batches[name])), name)
        self.assertNotEqual(batches["lower_fa"], batches["complement_fa"])

    def test_positional_alignment_narrows_dependencies(self):
        dag = _run(
            self.subparsers,
            "batch_align_positional_test",
            [
                "--input_fa",
                "a.fa",
                "b.fa",
                "c.fa",
                "--lower_fa",
                "a.low",
                "b.low",
                "c.low",
                "--compl_fa",
                "a.cpl",
                "b.cpl",
                "c.cpl",
            ],
        )
        for tag in ("a", "b", "c"):
            self.assertEqual(
                dag["complement_fa:%s.cpl" % tag], ["lower_fa:%s.low" % tag]
            )

    def test_alignment_through_batch_pipeline_sub_step(self):
        dag = _run(
            self.subparsers,
            "batch_align_dotted_test",
            [
                "--input_fa",
                "a.fa",
                "b.fa",
                "c.fa",
                "--lower_fa",
                "a.low",
                "b.low",
                "c.low",
                "--compl_fa",
                "a.cpl",
                "b.cpl",
                "c.cpl",
            ],
        )
        for tag in ("a", "b", "c"):
            self.assertEqual(
                dag["complement_fa:%s.cpl" % tag], ["lower_fa:%s.low" % tag]
            )

    def test_deep_dependency_waits_only_for_the_named_step(self):
        dag = _run(
            self.subparsers,
            "deep_dep_test",
            [
                "--input_fa",
                "a.fa",
                "--lower_fa",
                "a.low",
                "--rev_fa",
                "a.rev",
                "--compl_fa",
                "a.cpl",
            ],
        )
        self.assertEqual(dag["complement_fa:a.cpl"], ["lower_fa:a.low"])

    def test_without_batch_align_every_iteration_fans_in(self):
        """The default is unchanged: no batch_align means a full barrier."""
        dag = _run(
            self.subparsers,
            "batch_align_baseline_test",
            [
                "--input_fa",
                "a.fa",
                "b.fa",
                "--lower_fa",
                "a.low",
                "b.low",
                "--mid_fa",
                "x.fa",
                "y.fa",
                "--compl_fa",
                "x.cpl",
                "y.cpl",
            ],
        )
        self.assertEqual(
            dag["complement_fa:x.cpl"], ["lower_fa:a.low", "lower_fa:b.low"]
        )

    def test_keyed_alignment_without_a_match_fails_loudly(self):
        with self.assertRaises(PipelineItemError):
            _run(
                self.subparsers,
                "batch_align_nomatch_test",
                [
                    "--input_fa",
                    "a.fa",
                    "b.fa",
                    "--lower_fa",
                    "a.low",
                    "b.low",
                    "--mid_fa",
                    "x.fa",
                    "y.fa",
                    "--compl_fa",
                    "x.cpl",
                    "y.cpl",
                ],
            )

    def test_positional_alignment_length_mismatch_fails_loudly(self):
        with self.assertRaises(PipelineItemError):
            _run(
                self.subparsers,
                "batch_align_lenmismatch_test",
                [
                    "--input_fa",
                    "a.fa",
                    "b.fa",
                    "c.fa",
                    "--lower_fa",
                    "a.low",
                    "b.low",
                    "c.low",
                    "--mid_fa",
                    "x.fa",
                    "y.fa",
                    "--compl_fa",
                    "x.cpl",
                    "y.cpl",
                ],
            )


class TestDedupMergesDependencies(TestBatchAlignRuntime):
    """A deduplicated step keeps the dependencies of every caller."""

    def test_shared_job_waits_for_every_caller_upstream(self):
        dag = _run(
            self.subparsers,
            "dedup_deps_test",
            [
                "--in_a", "a.fa",
                "--in_b", "b.fa",
                "--out_a", "a.low",
                "--out_b", "b.low",
                "--shared_in", "s.fa",
                "--shared_out", "s.rev",
                "--use_out_a", "a.cpl",
                "--use_out_b", "b.cpl",
            ],
        )  # fmt: skip
        shared = [k for k in dag if k.startswith("reverse_fa_s.fa:")]
        self.assertEqual(shared, ["reverse_fa_s.fa:s.rev"])
        self.assertEqual(
            dag["reverse_fa_s.fa:s.rev"], ["lower_fa:a.low", "lower_fa:b.low"]
        )
        for out in ("a.cpl", "b.cpl"):
            self.assertIn("reverse_fa_s.fa:s.rev", dag["complement_fa:" + out])
        self.assertEqual(dag["lower_fa:a.low"], [])
        self.assertEqual(dag["lower_fa:b.low"], [])


if __name__ == "__main__":
    unittest.main()
