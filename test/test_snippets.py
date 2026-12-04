##
# cSpell:word pype

import os
import sys
import unittest
from io import StringIO

from pype import argparse
from pype.misc import generate_uid
from pype.modules import snippets
from pype.utils.logs import SnippetLogDir


class TestSnippets(unittest.TestCase):
    def setUp(self):
        self.held, sys.stdout = sys.stdout, StringIO()
        self.parser = argparse.ArgumentParser(prog="pype", description="Test")
        self.subparsers = self.parser.add_subparsers(dest="modules")

    def test_snippets(self):
        a = generate_uid()
        b = generate_uid()
        c = generate_uid()

        tmp_path = os.path.join("test", "data", "tmp")
        input_a = os.path.join(tmp_path, "%s.txt" % a)
        output_b = os.path.join(tmp_path, "%s.txt" % b)
        output_c = os.path.join(tmp_path, "%s.txt" % c)
        with open(input_a, "wt") as file_in:
            file_in.write(a)

        snippets.snippets(
            self.subparsers,
            None,
            [
                "--log",
                tmp_path,
                "test_base",
                "--input",
                input_a,
                "--output",
                output_b,
            ],
            "test_path",
        )
        with open(output_b, "rt") as file_out:
            self.assertEqual(
                file_out.read(), "%sthis is a dummy file!\n" % a.lower()
            )
        snippets.snippets(
            self.subparsers,
            None,
            [
                "--log",
                tmp_path,
                "test_adv",
                "--input",
                input_a,
                "--output",
                output_c,
            ],
            "test_path",
        )
        with (
            open(output_b, "rt") as file_out1,
            open(output_c, "rt") as file_out2,
        ):
            self.assertEqual(file_out1.read(), file_out2.read())

    def test_friendly_name(self):
        friendly_name = snippets.PYPE_SNIPPETS_MODULES[
            "reverse_fa"
        ].friendly_name({"--input": "test_file.txt"})
        self.assertEqual(friendly_name, "reverse_fa_test_file")

    def test_argument_choices_int_type_cast(self):
        """Regression test: type: int + choices: N N N must accept a
        value present in those choices.

        Before the fix, ArgumentList.add_to_parser() (pype/utils/snippets.py)
        always parsed `choices:` as raw strings while `type:` produced the
        real Python type callable, so argparse compared the type-converted
        (int) CLI value against string choices and rejected every valid
        value with "invalid choice".
        """
        tmp_path = os.path.join("test", "data", "tmp")
        output_file = os.path.join(tmp_path, "test_choice_output.txt")
        if os.path.exists(output_file):
            os.remove(output_file)

        snippets.snippets(
            self.subparsers,
            None,
            [
                "--log",
                tmp_path,
                "test_choice",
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

    def test_argument_choices_int_type_rejects_invalid(self):
        """A value outside the declared choices must still be rejected."""
        tmp_path = os.path.join("test", "data", "tmp")
        output_file = os.path.join(tmp_path, "test_choice_invalid_output.txt")
        if os.path.exists(output_file):
            os.remove(output_file)

        with self.assertRaises(SystemExit):
            snippets.snippets(
                self.subparsers,
                None,
                [
                    "--log",
                    tmp_path,
                    "test_choice",
                    "--bin_size",
                    "999",
                    "--output",
                    output_file,
                ],
                "test_path",
            )

        self.assertFalse(os.path.exists(output_file))

    def test_return_args_fills_defaults(self):
        """Arguments not given take their default at submission, as they
        do when the snippet runs (results and name templates use them)."""
        args = snippets.PYPE_SNIPPETS_MODULES["test_base"].return_args(
            {"--input": "a.txt"}
        )
        self.assertEqual(args["input"], "a.txt")
        self.assertEqual(args["output"], "output.txt")

    def test_snippet_exit_code_failure(self):
        """Test that snippet with non-zero exit code causes sys.exit(1)."""
        tmp_path = os.path.join("test", "data", "tmp")
        input_file = os.path.join(tmp_path, "test_fail_input.txt")
        output_file = os.path.join(tmp_path, "test_fail_output.txt")

        # Create input file
        with open(input_file, "wt") as f:
            f.write("test data\n")

        # Run snippet that exits with code 1
        # Should catch SystemExit with code 1
        with self.assertRaises(SystemExit) as context:
            snippets.snippets(
                self.subparsers,
                None,
                [
                    "--log",
                    tmp_path,
                    "test_fail_exit_code",
                    "--input",
                    input_file,
                    "--output",
                    output_file,
                ],
                "test_path",
            )

        # Verify it exited with code 1 (not 0 or 2)
        self.assertEqual(context.exception.code, 1)

        # Clean up
        if os.path.exists(input_file):
            os.remove(input_file)
        if os.path.exists(output_file):
            os.remove(output_file)

    def test_snippet_missing_output_failure(self):
        """Test that snippet with missing output file causes sys.exit(1)."""
        tmp_path = os.path.join("test", "data", "tmp")
        input_file = os.path.join(tmp_path, "test_missing_input.txt")
        output_file = os.path.join(tmp_path, "test_missing_output.txt")

        # Create input file
        with open(input_file, "wt") as f:
            f.write("test data\n")

        # Ensure output doesn't exist
        if os.path.exists(output_file):
            os.remove(output_file)

        # Run snippet that doesn't create output
        # Should catch SystemExit with code 1
        with self.assertRaises(SystemExit) as context:
            snippets.snippets(
                self.subparsers,
                None,
                [
                    "--log",
                    tmp_path,
                    "test_fail_missing_output",
                    "--input",
                    input_file,
                    "--output",
                    output_file,
                ],
                "test_path",
            )

        # Verify it exited with code 1
        self.assertEqual(context.exception.code, 1)

        # Verify output was NOT created
        self.assertFalse(os.path.exists(output_file))

        # Clean up
        if os.path.exists(input_file):
            os.remove(input_file)

    def test_snippet_skip_check_results_md(self):
        """Test markdown snippet with check_results=False succeeds even with missing output."""
        tmp_path = os.path.join("test", "data", "tmp")
        input_file = os.path.join(tmp_path, "test_skip_input_md.txt")
        output_file = os.path.join(tmp_path, "test_skip_output_md.txt")

        # Create input file
        with open(input_file, "wt") as f:
            f.write("test data\n")

        # Ensure output doesn't exist
        if os.path.exists(output_file):
            os.remove(output_file)

        # Run markdown snippet with check_results=False
        # Should succeed even though output file is not created
        try:
            snippets.snippets(
                self.subparsers,
                None,
                [
                    "--log",
                    tmp_path,
                    "test_skip_check_results_md",
                    "--input",
                    input_file,
                    "--output",
                    output_file,
                ],
                "test_path",
            )
        except SystemExit:
            self.fail(
                "Markdown snippet with check_results=False should not exit with error"
            )

        # Verify output was NOT created
        self.assertFalse(os.path.exists(output_file))

        # Clean up
        if os.path.exists(input_file):
            os.remove(input_file)

    def test_snippet_skip_check_results_py(self):
        """Test Python snippet with check_results() returning False succeeds with missing output."""
        tmp_path = os.path.join("test", "data", "tmp")
        input_file = os.path.join(tmp_path, "test_skip_input_py.txt")
        output_file = os.path.join(tmp_path, "test_skip_output_py.txt")

        # Create input file
        with open(input_file, "wt") as f:
            f.write("test data\n")

        # Ensure output doesn't exist
        if os.path.exists(output_file):
            os.remove(output_file)

        # Run Python snippet with check_results() returning False
        # Should succeed even though output file is not created
        try:
            snippets.snippets(
                self.subparsers,
                None,
                [
                    "--log",
                    tmp_path,
                    "test_skip_check_results_py",
                    "--input",
                    input_file,
                    "--output",
                    output_file,
                ],
                "test_path",
            )
        except SystemExit:
            self.fail(
                "Python snippet with check_results()=False should not exit with error"
            )

        # Verify output was NOT created
        self.assertFalse(os.path.exists(output_file))

        # Clean up
        if os.path.exists(input_file):
            os.remove(input_file)

    def tearDown(self):
        sys.stdout = self.held


class TestSnippetLogDir(unittest.TestCase):
    """Verify that SnippetLogDir.completed_successfully() correctly detects
    completion markers written by pype/modules/snippets.py.

    These tests catch any drift between the marker constants in pype.utils.logs
    and the log lines actually written during snippet execution.
    """

    def setUp(self):
        self.held, sys.stdout = sys.stdout, StringIO()
        self.parser = argparse.ArgumentParser(prog="pype", description="Test")
        self.subparsers = self.parser.add_subparsers(dest="modules")
        self.tmp_path = os.path.join("test", "data", "tmp")

    def tearDown(self):
        sys.stdout = self.held

    def _run(self, snippet_name, extra_args):
        snippets.snippets(
            self.subparsers,
            None,
            ["--log", self.tmp_path, snippet_name] + extra_args,
            "test_path",
        )

    def test_completed_successfully_on_success(self):
        """completed_successfully() returns True after a clean snippet run.
        Also verifies that data_sizes.json is generated and readable — it is
        reliably written on success when result files exist, unlike
        resource_consumption.json which requires monitoring samples (>= 1s run).
        """
        uid = generate_uid()
        input_f = os.path.join(self.tmp_path, f"{uid}_in.txt")
        output_f = os.path.join(self.tmp_path, f"{uid}_out.txt")
        with open(input_f, "wt") as f:
            f.write(uid)

        self._run("test_base", ["--input", input_f, "--output", output_f])

        log_dir = SnippetLogDir(os.path.join(self.tmp_path, "test_base"))
        self.assertTrue(log_dir.completed_successfully())

        data_sizes = log_dir.read_data_sizes()
        self.assertIsNotNone(data_sizes)
        self.assertIn("input_size_bytes", data_sizes)
        self.assertIn("output_size_bytes", data_sizes)
        resource_consumption = log_dir.read_resource_consumption()
        self.assertIn("duration_seconds", resource_consumption)
        self.assertIn("cpu_percent_max", resource_consumption)
        self.assertIn("memory_rss_mb_max", resource_consumption)

        for p in (input_f, output_f):
            if os.path.exists(p):
                os.remove(p)

    def test_completed_successfully_false_on_failure(self):
        """completed_successfully() returns False after a snippet that exits non-zero."""
        input_f = os.path.join(self.tmp_path, "fail_log_in.txt")
        output_f = os.path.join(self.tmp_path, "fail_log_out.txt")
        with open(input_f, "wt") as f:
            f.write("x")

        with self.assertRaises(SystemExit):
            self._run(
                "test_fail_exit_code",
                ["--input", input_f, "--output", output_f],
            )

        log_dir = SnippetLogDir(
            os.path.join(self.tmp_path, "test_fail_exit_code")
        )
        self.assertFalse(log_dir.completed_successfully())

        for p in (input_f, output_f):
            if os.path.exists(p):
                os.remove(p)

    def test_completed_successfully_on_validation_skipped(self):
        """completed_successfully() returns True when result validation is disabled."""
        input_f = os.path.join(self.tmp_path, "skip_log_in.txt")
        output_f = os.path.join(self.tmp_path, "skip_log_out.txt")
        with open(input_f, "wt") as f:
            f.write("x")
        if os.path.exists(output_f):
            os.remove(output_f)

        self._run(
            "test_skip_check_results_md",
            ["--input", input_f, "--output", output_f],
        )

        log_dir = SnippetLogDir(
            os.path.join(self.tmp_path, "test_skip_check_results_md")
        )
        self.assertTrue(log_dir.completed_successfully())

        if os.path.exists(input_f):
            os.remove(input_f)


if __name__ == "__main__":
    unittest.main()
