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
