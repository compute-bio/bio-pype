##
# cSpell:word pype, compl

"""DAG pruning driven by ``final_outputs``.

Intended workflow (what these tests encode):

1. A pipeline runs to completion and its deliverables are tagged with
   ``final_outputs``.
2. The non-final intermediates are deleted to reclaim space.
3. A later run, which may add new steps or share sub-pipelines with a related
   workflow, must rebuild only what the *new* work needs. It must not
   recreate every missing intermediate just because the files are gone.

Step 3 is the behaviour under test. A step whose final outputs are all present
is treated as permanently complete, and the steps that existed only to feed it
are removed from the runtime file instead of re-run.
"""

import os
import re
import shutil
import sys
import unittest
from io import StringIO

import yaml

from pype import argparse
from pype.modules.pipelines import pipelines

LOG_ROOT = "test/data/tmp/pruning"
WORK = "test/data/tmp/pruning_work"


def _touch(path, content=">seq\nACGT\n"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wt") as handle:
        handle.write(content)


class PruningCase(unittest.TestCase):

    def setUp(self):
        self.held, sys.stdout = sys.stdout, StringIO()
        self.parser = argparse.ArgumentParser(prog="pype", description="Test")
        self.subparsers = self.parser.add_subparsers(dest="modules")
        for path in (LOG_ROOT, WORK):
            shutil.rmtree(path, ignore_errors=True)
            os.makedirs(path)
        self.input_fa = os.path.join(WORK, "input.fa")
        _touch(self.input_fa)
        self.a_fa = os.path.join(WORK, "a.fa")
        self.b_fa = os.path.join(WORK, "b.fa")
        self.c_fa = os.path.join(WORK, "c.fa")
        self.d_fa = os.path.join(WORK, "d.fa")

    def tearDown(self):
        sys.stdout = self.held
        for path in (LOG_ROOT, WORK):
            shutil.rmtree(path, ignore_errors=True)

    def run_pipeline(self, name, extra=()):
        """Run a fixture pipeline and return {output basename: status}.

        Jobs are keyed by their ``-o`` value rather than by snippet name,
        because two steps may run the same snippet (step_a and step_d both use
        ``lower_fa``).

        A step that was skipped entirely (its own results already exist, or its
        finals are present) registers no job at all and so is absent from the
        returned mapping.
        """
        argv = [
            "--queue",
            "dry_run",
            "--log",
            LOG_ROOT,
            name,
            "--input_fa",
            self.input_fa,
            "--a_fa",
            self.a_fa,
            "--b_fa",
            self.b_fa,
            "--c_fa",
            self.c_fa,
        ] + list(extra)
        pipelines(self.subparsers, None, argv, "test_path")
        run = sorted(os.listdir(LOG_ROOT))[-1]
        with open(os.path.join(LOG_ROOT, run, "pipeline_runtime.yaml")) as fh:
            data = yaml.safe_load(fh)
        jobs = {}
        for key, job in data.items():
            if key.startswith("__"):
                continue
            out = re.search(r"-o (\S+)", job.get("command", ""))
            jobs[os.path.basename(out.group(1)) if out else "?"] = job.get(
                "status"
            )
        return jobs


    def dangling_dependencies(self):
        """Dependencies of the latest run that name a job not in the file."""
        run = sorted(os.listdir(LOG_ROOT))[-1]
        with open(os.path.join(LOG_ROOT, run, "pipeline_runtime.yaml")) as fh:
            data = yaml.safe_load(fh)
        return [
            (key, dep)
            for key, job in data.items()
            if not key.startswith("__")
            for dep in job.get("dependencies") or []
            if dep not in data
        ]


class TestFinalOutputsPruning(PruningCase):

    def test_nothing_exists_every_step_runs(self):
        """Baseline: with no outputs on disk the whole chain is scheduled."""
        jobs = self.run_pipeline("prune_chain_test")
        self.assertEqual(
            {"a.fa": "pending", "b.fa": "pending", "c.fa": "pending"}, jobs
        )

    def test_finals_present_prunes_upstream(self):
        """The core case: deliverable kept, intermediates deleted.

        step_c's final output exists but a.fa/b.fa were cleaned up. step_c must
        be treated as complete and step_a/step_b must not be re-run.
        """
        _touch(self.c_fa)
        jobs = self.run_pipeline("prune_chain_test")
        self.assertNotIn(
            "c.fa", jobs, "step_c should be skipped, not scheduled"
        )
        self.assertNotIn(
            "a.fa", jobs, "step_a only fed the finalized step: pruned"
        )
        self.assertNotIn(
            "b.fa", jobs, "step_b only fed the finalized step: pruned"
        )
        self.assertEqual([], self.dangling_dependencies())

    def test_finals_missing_does_not_prune(self):
        """An intermediate on disk must not be mistaken for a final output."""
        _touch(self.a_fa)
        jobs = self.run_pipeline("prune_chain_test")
        self.assertNotIn(
            "a.fa",
            jobs,
            "step_a output exists, so it is skipped by the file check",
        )
        self.assertEqual("pending", jobs.get("b.fa"))
        self.assertEqual("pending", jobs.get("c.fa"))

    def test_shared_intermediate_still_runs_for_a_new_step(self):
        """Adding a step that consumes a pruned intermediate must rebuild it.

        step_b feeds both step_c (finalized) and step_d (new work). Because
        step_d still needs b.fa, step_b must not be pruned, and step_a must not
        be pruned either since it feeds step_b.
        """
        _touch(self.c_fa)
        jobs = self.run_pipeline("prune_branch_test", ["--d_fa", self.d_fa])
        self.assertNotIn(
            "c.fa", jobs, "step_c finals are present, it should be skipped"
        )
        self.assertEqual(
            "pending",
            jobs.get("b.fa"),
            "step_b is still needed by step_d, it must run",
        )
        self.assertEqual(
            "pending",
            jobs.get("a.fa"),
            "step_a feeds step_b, which must run, so it must run too",
        )

    def test_skipped_step_does_not_prune_what_others_need(self):
        """step_b is skipped, and hands step_a's job on to step_c.

        step_c is finalized, so step_b is not needed, but step_a's job is not
        step_b's own: step_d still needs it.
        """
        _touch(self.b_fa)
        _touch(self.c_fa)
        jobs = self.run_pipeline("prune_fork_test", ["--d_fa", self.d_fa])
        self.assertEqual({"a.fa": "pending", "d.fa": "pending"}, jobs)

    def test_skipped_step_still_prunes_an_unneeded_feeder(self):
        _touch(self.b_fa)
        _touch(self.c_fa)
        jobs = self.run_pipeline("prune_chain_test")
        self.assertEqual({}, jobs)


class TestBatchFinalOutputs(PruningCase):
    """A batch step tags final_outputs once, but each iteration finishes
    independently. Finalisation is recorded per *step*, so a half-finished
    batch is the interesting case."""

    def run_batch(self, outs):
        argv = [
            "--queue",
            "dry_run",
            "--log",
            LOG_ROOT,
            "prune_batch_test",
            "--input_fa",
            self.input_fa,
            "--a_fa",
            self.a_fa,
            "--out_fa",
        ] + outs
        pipelines(self.subparsers, None, argv, "test_path")
        run = sorted(os.listdir(LOG_ROOT))[-1]
        with open(os.path.join(LOG_ROOT, run, "pipeline_runtime.yaml")) as fh:
            data = yaml.safe_load(fh)
        jobs = {}
        for key, job in data.items():
            if key.startswith("__"):
                continue
            out = re.search(r"-o (\S+)", job.get("command", ""))
            jobs[os.path.basename(out.group(1)) if out else "?"] = job.get(
                "status"
            )
        return jobs

    def test_all_iterations_done_prunes_upstream(self):
        out1 = os.path.join(WORK, "o1.fa")
        out2 = os.path.join(WORK, "o2.fa")
        _touch(out1)
        _touch(out2)
        jobs = self.run_batch([out1, out2])
        self.assertNotIn("o1.fa", jobs)
        self.assertNotIn("o2.fa", jobs)
        self.assertNotIn(
            "a.fa", jobs, "whole batch is done, the feeder can be pruned"
        )
        self.assertEqual([], self.dangling_dependencies())

    def test_half_finished_batch_is_harmless_if_intermediate_kept(self):
        """Boundary case: the same half-finished batch, but a.fa still exists.

        step_a is then skipped by the ordinary file-exists check and registers
        no job, so there is no pending job for the premature finalisation to
        cancel. The damage in the test below only materialises once the
        intermediates have been cleaned up.
        """
        out1 = os.path.join(WORK, "o1.fa")
        out2 = os.path.join(WORK, "o2.fa")
        _touch(out1)
        _touch(self.a_fa)
        jobs = self.run_batch([out1, out2])
        self.assertNotIn("o1.fa", jobs, "first item is done")
        self.assertEqual(
            "pending", jobs.get("o2.fa"), "second item is still queued"
        )
        self.assertNotIn(
            "a.fa",
            jobs,
            "step_a is skipped on the file check, nothing to cancel",
        )

    def test_half_finished_batch_keeps_upstream(self):
        """Only the first iteration's deliverable exists.

        The second iteration still has to run, and it consumes step_a's output,
        so step_a must NOT be pruned.
        """
        out1 = os.path.join(WORK, "o1.fa")
        out2 = os.path.join(WORK, "o2.fa")
        _touch(out1)
        jobs = self.run_batch([out1, out2])
        self.assertNotIn("o1.fa", jobs, "first item is done")
        self.assertEqual(
            "pending", jobs.get("o2.fa"), "second item still has to run"
        )
        self.assertEqual(
            "pending",
            jobs.get("a.fa"),
            "step_a feeds the iteration that still has to run",
        )


class TestSharedJob(PruningCase):
    """A job shared by the samples of a batch (same snippet, same outputs)."""

    def run_samples(self, done, n=2):
        outs = [os.path.join(WORK, "o%d.fa" % i) for i in range(n)]
        for i in done:
            _touch(outs[i])
        argv = ["--queue", "dry_run", "--log", LOG_ROOT, "prune_shared_test"]
        argv += ["--input_fa", self.input_fa, "--shared_fa", self.a_fa]
        pipelines(self.subparsers, None, argv + ["--out_fa"] + outs, "test_path")
        run = sorted(os.listdir(LOG_ROOT))[-1]
        with open(os.path.join(LOG_ROOT, run, "pipeline_runtime.yaml")) as fh:
            data = yaml.safe_load(fh) or {}
        return sorted(
            os.path.basename(re.search(r"-o (\S+)", j["command"]).group(1))
            for k, j in data.items()
            if not k.startswith("__")
        )

    def test_first_sample_done(self):
        self.assertEqual(["a.fa", "o1.fa"], self.run_samples([0]))

    def test_last_sample_done(self):
        self.assertEqual(["a.fa", "o0.fa"], self.run_samples([1]))

    def test_all_samples_done(self):
        self.assertEqual([], self.run_samples([0, 1]))


class TestFinalOutputsMisconfiguration(PruningCase):

    def test_unknown_final_output_key_is_not_ignored(self):
        """A final_outputs key the snippet never returns should not be silently
        dropped. Here 'out' exists on disk but 'typo_key_that_does_not_exist'
        can never exist, so the step is not really complete and its upstream
        must not be pruned."""
        _touch(self.c_fa)
        jobs = self.run_pipeline("prune_typo_test")
        self.assertEqual(
            "pending",
            jobs.get("a.fa"),
            "a final_outputs key that cannot be satisfied should "
            "prevent the step from counting as complete",
        )


class TestSubPipelineStepIdCollision(PruningCase):
    """finalized_steps is a flat set of step ids shared by the whole pipeline
    tree, so a sub-pipeline step id can collide with a parent step id."""

    def test_sub_pipeline_final_does_not_finalize_a_parent_step(self):
        sub_out = os.path.join(WORK, "sub.fa")
        _touch(sub_out)
        argv = [
            "--queue",
            "dry_run",
            "--log",
            LOG_ROOT,
            "prune_collision_test",
            "--input_fa",
            self.input_fa,
            "--sub_out",
            sub_out,
            "--a_fa",
            self.a_fa,
            "--b_fa",
            self.b_fa,
        ]
        pipelines(self.subparsers, None, argv, "test_path")
        run = sorted(os.listdir(LOG_ROOT))[-1]
        with open(os.path.join(LOG_ROOT, run, "pipeline_runtime.yaml")) as fh:
            data = yaml.safe_load(fh)
        jobs = {}
        for key, job in data.items():
            if key.startswith("__"):
                continue
            out = re.search(r"-o (\S+)", job.get("command", ""))
            jobs[os.path.basename(out.group(1)) if out else "?"] = (
                key,
                job.get("status"),
                job.get("dependencies") or [],
            )
        self.assertIn("a.fa", jobs, "parent step_shared must be scheduled")
        self.assertIn("b.fa", jobs, "step_after must be scheduled")
        # step_after consumes a.fa, so it must wait for the job producing it.
        self.assertIn(
            jobs["a.fa"][0],
            jobs["b.fa"][2],
            "step_after must depend on the parent step_shared that makes a.fa; "
            "the sub-pipeline step of the same name must not steal its identity",
        )


class TestAlignedBatchInterrupted(PruningCase):
    """The GPU-availability scenario.

    An expensive per-sample producer (alignment) feeds a per-sample consumer
    through batch_align. The producer completes for the first samples, the
    consumer completes for those, then the run dies. On restart the later
    samples have neither an intermediate nor a deliverable: they were never
    started, not cleaned up. Their producer iterations must still run.
    """

    def run_aligned(self, n, done):
        ins = [os.path.join(WORK, "s%d.fa" % i) for i in range(n)]
        crams = [os.path.join(WORK, "c%d.fa" % i) for i in range(n)]
        finals = [os.path.join(WORK, "f%d.fa" % i) for i in range(n)]
        for path in ins:
            _touch(path)
        for i in range(done):
            _touch(crams[i])
            _touch(finals[i])
        argv = (
            [
                "--queue",
                "dry_run",
                "--log",
                LOG_ROOT,
                "prune_aligned_batch_test",
                "--sample_in",
            ]
            + ins
            + ["--cram"]
            + crams
            + ["--final"]
            + finals
        )
        pipelines(self.subparsers, None, argv, "test_path")
        run = sorted(os.listdir(LOG_ROOT))[-1]
        with open(os.path.join(LOG_ROOT, run, "pipeline_runtime.yaml")) as fh:
            data = yaml.safe_load(fh)
        jobs = {}
        for key, job in data.items():
            if key.startswith("__"):
                continue
            out = re.search(r"-o (\S+)", job.get("command", ""))
            jobs[os.path.basename(out.group(1)) if out else "?"] = job.get(
                "status"
            )
        return jobs

    def test_unstarted_samples_keep_their_alignment(self):
        """4 samples, first 2 fully done, samples 3 and 4 never started."""
        jobs = self.run_aligned(4, done=2)
        # Finished samples: nothing to do.
        self.assertNotIn("c0.fa", jobs)
        self.assertNotIn("c1.fa", jobs)
        # Unstarted samples must align, and must not be cancelled.
        self.assertEqual(
            "pending",
            jobs.get("c2.fa"),
            "sample 3 was never aligned; its alignment must run",
        )
        self.assertEqual(
            "pending",
            jobs.get("c3.fa"),
            "sample 4 was never aligned; its alignment must run",
        )
        self.assertEqual("pending", jobs.get("f2.fa"))
        self.assertEqual("pending", jobs.get("f3.fa"))


class TestFeederOutsideFinalizedSubPipeline(PruningCase):
    """The finals sit in a sub-pipeline, the feeder in the calling pipeline.

    Pruning must follow the job graph, not the step tree: a feeder whose every
    consumer was pruned has nothing left to feed, wherever it is declared.
    """

    def test_parent_feeder_is_pruned(self):
        _touch(self.c_fa)
        jobs = self.run_pipeline("prune_parent_feeder_test")
        self.assertNotIn("c.fa", jobs, "the final is present: skipped")
        self.assertNotIn("b.fa", jobs)
        self.assertNotIn(
            "a.fa",
            jobs,
            "the only consumer of a.fa was pruned; the parent feeder must go too",
        )
        self.assertEqual([], self.dangling_dependencies())

    def test_shared_feeder_still_runs(self):
        """A second consumer that still has to run keeps the feeder alive."""
        _touch(self.c_fa)
        jobs = self.run_pipeline(
            "prune_shared_feeder_test", ["--d_fa", self.d_fa]
        )
        self.assertNotIn("b.fa", jobs)
        self.assertEqual("pending", jobs.get("d.fa"))
        self.assertEqual(
            "pending",
            jobs.get("a.fa"),
            "step_other still needs a.fa",
        )
        self.assertEqual([], self.dangling_dependencies())

    def test_step_after_finalized_sub_pipeline_does_not_keep_the_feeder(self):
        """qc after a finalized sub-pipeline must not inherit its feeder.

        The sub-pipeline is skipped (finals present), so the step after it
        used to be handed the feeder's job as a dependency, which kept the
        feeder alive for a deliverable that already exists.
        """
        _touch(self.c_fa)
        jobs = self.run_pipeline(
            "prune_parent_consumer_test", ["--d_fa", self.d_fa]
        )
        self.assertNotIn("a.fa", jobs, "the feeder has no consumer left")
        self.assertNotIn("b.fa", jobs)
        self.assertEqual("pending", jobs.get("d.fa"))
        self.assertEqual([], self.dangling_dependencies())
        run = sorted(os.listdir(LOG_ROOT))[-1]
        with open(os.path.join(LOG_ROOT, run, "pipeline_runtime.yaml")) as fh:
            data = yaml.safe_load(fh)
        self.assertEqual(
            [[]],
            [
                job.get("dependencies") or []
                for key, job in data.items()
                if not key.startswith("__")
            ],
            "the step after the finalized sub-pipeline has nothing to wait for",
        )


class TestMissingFinalInSubPipeline(PruningCase):
    """A missing final runs again even if a later final is present."""

    def test_step_inside_the_sub_pipeline(self):
        _touch(self.c_fa)
        jobs = self.run_pipeline("prune_parent_finals_test")
        self.assertEqual("pending", jobs.get("b.fa"))
        self.assertEqual("pending", jobs.get("a.fa"))

    def test_sub_pipeline_that_feeds_a_finished_step(self):
        _touch(self.c_fa)
        jobs = self.run_pipeline("prune_sub_feeder_test")
        self.assertEqual("pending", jobs.get("b.fa"))


if __name__ == "__main__":
    unittest.main()
