##
# cSpell:word pype, compl, fasta

import sys
import unittest
from io import StringIO

from pype import argparse
from pype.modules.pipelines import pipelines
from pype.utils.pipeline import get_pipelines


class TestPipelines(unittest.TestCase):

    def setUp(self):
        self.held, sys.stdout = sys.stdout, StringIO()
        self.parser = argparse.ArgumentParser(prog="pype", description="Test")
        self.subparsers = self.parser.add_subparsers(dest="modules")

    def test_get_pipelines(self):
        pip_dict = get_pipelines(self.subparsers, {})
        self.assertEqual(type(pip_dict), dict)
        self.assertEqual(
            pip_dict["rev_compl_low_fa"].info["description"],
            "Reverse Complement Lower case a fasta",
        )

    def test_pipelines(self):
        input_fa = "test/data/files/input.fa"
        rev_fa = "test/data/tmp/rev.fa"
        compl_fa = "test/data/tmp/rev_comp.fa"
        out_fa = "test/data/tmp/rev_comp_low.fa"
        pipelines(
            self.subparsers,
            None,
            [
                "--queue",
                "none",
                "--log",
                "test/data/tmp",
                "rev_compl_low_fa",
                "--input_fa",
                input_fa,
                "--reverse_fa",
                rev_fa,
                "--complement_fa",
                compl_fa,
                "--output",
                out_fa,
            ],
            "test_path",
        )
        with (
            open(input_fa, "rt") as orig_fa,
            open(rev_fa, "rt") as orig_rev_fa,
            open(compl_fa, "rt") as orig_rev_compl_fa,
            open(out_fa, "rt") as orig_rev_compl_low_fa,
        ):
            orig_entries = []
            rev_entries = []
            compl_entries = []
            low_entries = []
            for line in orig_fa:
                if line.startswith(">"):
                    orig_entries.append(line.rstrip())
            for line in orig_rev_fa:
                if line.startswith(">"):
                    rev_entries.append(line.rstrip())
            for line in orig_rev_compl_fa:
                if line.startswith(">"):
                    compl_entries.append(line.rstrip())
            for line in orig_rev_compl_low_fa:
                if line.startswith(">"):
                    low_entries.append(line.rstrip())
        self.assertEqual("%s reverse" % orig_entries[0], rev_entries[0])
        self.assertEqual(
            "%s reverse complement" % orig_entries[1], compl_entries[1]
        )
        self.assertEqual(
            "%s reverse complement lowered" % orig_entries[0], low_entries[0]
        )

    def test_pipeline_choices_int_type_cast(self):
        """Regression test: a pipeline-level `choices:` entry for a
        `%(name)i`-typed step argument must accept a value present in
        those choices.

        Before the fix, pipeline_argparse_ui() (pype/utils/pipeline.py)
        passed `pipeline.info["choices"][arg]` straight to argparse's
        `choices=` while `type=locate(arg_type)` converted the CLI value
        to an int, so any valid choice was rejected as "invalid choice"
        (same root cause as the analogous snippet-level bug, but in the
        pipeline argument parser).
        """
        import os

        output_file = os.path.join(
            "test", "data", "tmp", "test_choice_pipeline_output.txt"
        )
        if os.path.exists(output_file):
            os.remove(output_file)

        pipelines(
            self.subparsers,
            None,
            [
                "--queue",
                "none",
                "--log",
                "test/data/tmp",
                "test_choice_pipeline",
                "--bin_size",
                "500",
                "--output",
                output_file,
            ],
            "test_path",
        )

        with open(output_file, "rt") as f:
            self.assertEqual(f.read().strip(), "500")

        if os.path.exists(output_file):
            os.remove(output_file)

    def test_pipeline_choices_int_type_rejects_invalid(self):
        """A value outside the declared pipeline-level choices must still
        be rejected."""
        import os

        output_file = os.path.join(
            "test", "data", "tmp", "test_choice_pipeline_invalid_output.txt"
        )
        if os.path.exists(output_file):
            os.remove(output_file)

        with self.assertRaises(SystemExit):
            pipelines(
                self.subparsers,
                None,
                [
                    "--queue",
                    "none",
                    "--log",
                    "test/data/tmp",
                    "test_choice_pipeline",
                    "--bin_size",
                    "999",
                    "--output",
                    output_file,
                ],
                "test_path",
            )

        self.assertFalse(os.path.exists(output_file))

    def test_batch_description_keeps_nargs(self):
        """info.batches only adds help text: an argument it describes must
        keep its info.nargs in both the pipelines and the run parser."""
        import logging
        from types import SimpleNamespace

        from pype.modules.run import build_run_argparse
        from pype.utils.pipeline import pipeline_argparse_ui

        pipeline = get_pipelines(self.subparsers, {})["rev_compl_low_fa_210"]
        pipeline.info["nargs"] = {"input_fa": "*"}
        pipeline.info["batches"] = {
            "input_fa": {"snippet": "reverse_fa", "required": ["-i"]}
        }
        log = SimpleNamespace(log=logging.getLogger("test"))
        parsers = {
            "pipelines": pipeline_argparse_ui(
                pipeline, argparse.ArgumentParser().add_subparsers(), log
            ),
            "run": build_run_argparse(pipeline, argparse.ArgumentParser()),
        }
        for name, parser in parsers.items():
            action = next(a for a in parser._actions if a.dest == "input_fa")
            self.assertEqual(action.nargs, "*", name)

    def test_run_parser_keeps_types_and_choices(self):
        """`pype run` must type and cast choices like `pype pipelines`, for a
        required argument and for one with a default (optional group)."""
        import logging
        from types import SimpleNamespace

        from pype.modules.run import build_run_argparse
        from pype.utils.pipeline import pipeline_argparse_ui

        log = SimpleNamespace(log=logging.getLogger("test"))
        for defaults in ({}, {"bin_size": 500}):
            pipeline = get_pipelines(self.subparsers, {})["test_choice_pipeline"]
            pipeline.info["defaults"] = defaults
            parsers = {
                "pipelines": pipeline_argparse_ui(
                    pipeline, argparse.ArgumentParser().add_subparsers(), log
                ),
                "run": build_run_argparse(pipeline, argparse.ArgumentParser()),
            }
            for name, parser in parsers.items():
                action = next(a for a in parser._actions if a.dest == "bin_size")
                self.assertIs(action.type, int, (name, defaults))
                self.assertEqual(action.choices, [100, 500, 1000], (name, defaults))
                self.assertEqual(
                    parser.parse_known_args(
                        ["--bin_size", "500", "--output", "x"]
                    )[0].bin_size,
                    500,
                    (name, defaults),
                )

    def test_pipelines210(self):
        input_fa = "test/data/files/input.fa"
        rev_fa = "test/data/tmp/rev210.fa"
        compl_fa = "test/data/tmp/rev_comp210.fa"
        out_fa = "test/data/tmp/rev_comp_low210.fa"
        pipelines(
            self.subparsers,
            None,
            [
                "--queue",
                "none",
                "--log",
                "test/data/tmp",
                "rev_compl_low_fa_210",
                "--input_fa",
                input_fa,
                "--reverse_fa",
                rev_fa,
                "--complement_fa",
                compl_fa,
                "--output",
                out_fa,
            ],
            "test_path",
        )
        with (
            open(input_fa, "rt") as orig_fa,
            open(rev_fa, "rt") as orig_rev_fa,
            open(compl_fa, "rt") as orig_rev_compl_fa,
            open(out_fa, "rt") as orig_rev_compl_low_fa,
        ):
            orig_entries = []
            rev_entries = []
            compl_entries = []
            low_entries = []
            for line in orig_fa:
                if line.startswith(">"):
                    orig_entries.append(line.rstrip())
            for line in orig_rev_fa:
                if line.startswith(">"):
                    rev_entries.append(line.rstrip())
            for line in orig_rev_compl_fa:
                if line.startswith(">"):
                    compl_entries.append(line.rstrip())
            for line in orig_rev_compl_low_fa:
                if line.startswith(">"):
                    low_entries.append(line.rstrip())
        self.assertEqual("%s reverse" % orig_entries[0], rev_entries[0])
        self.assertEqual(
            "%s reverse complement" % orig_entries[1], compl_entries[1]
        )
        self.assertEqual(
            "%s reverse complement lowered" % orig_entries[0], low_entries[0]
        )

    # def test_parallel_pipelines(self):
    #     input_fa = 'test/data/files/input.fa'
    #     rev_fa = 'test/data/tmp/rev_par.fa'
    #     compl_fa = 'test/data/tmp/rev_comp_par.fa'
    #     out_fa = 'test/data/tmp/rev_comp_low_par.fa'
    #     pipelines(self.subparsers, None, [
    #               '--queue', 'parallel', '--log', 'test/data/tmp',
    #               'rev_compl_low_fa', '--input_fa', input_fa,
    #               '--reverse_fa', rev_fa, '--complement_fa',
    #               compl_fa, '--output', out_fa], 'test_path')
    #     with open(input_fa, 'rt') as orig_fa, open(
    #         rev_fa, 'rt') as orig_rev_fa, open(
    #             compl_fa, 'rt') as orig_rev_compl_fa, open(
    #                 out_fa, 'rt') as orig_rev_compl_low_fa:
    #         orig_entries = []
    #         rev_entries = []
    #         compl_entries = []
    #         low_entries = []
    #         for line in orig_fa:
    #             if line.startswith('>'):
    #                 orig_entries.append(line.rstrip())
    #         for line in orig_rev_fa:
    #             if line.startswith('>'):
    #                 rev_entries.append(line.rstrip())
    #         for line in orig_rev_compl_fa:
    #             if line.startswith('>'):
    #                 compl_entries.append(line.rstrip())
    #         for line in orig_rev_compl_low_fa:
    #             if line.startswith('>'):
    #                 low_entries.append(line.rstrip())
    #     self.assertEqual("%s reverse" % orig_entries[0], rev_entries[0])
    #     self.assertEqual("%s reverse complement" %
    #                      orig_entries[1], compl_entries[1])
    #     self.assertEqual("%s reverse complement lowered" %
    #                      orig_entries[0], low_entries[0])

    def tearDown(self):
        sys.stdout = self.held


if __name__ == "__main__":
    unittest.main()
