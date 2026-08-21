"""Profile resolution is fully explicit for pipelines/run, and only softly
required for snippets.

pype/commands.py no longer guesses a default profile (see test_commands.py
for that side). What's left to verify is the two module-level policies that
replaced it:

- pype.modules.pipelines._get_profile_object (shared by `pype pipelines` and
  `pype run`) must raise ProfileError, never guess, whether no profile was
  requested or the requested one doesn't exist.
- pype.modules.snippets falls back to a warned-about dummy profile only when
  no profile was requested at all; a named-but-unknown profile still raises.
"""

import os
import sys
import unittest
from io import StringIO

from pype import argparse
from pype.exceptions import ProfileError
from pype.modules import snippets
from pype.modules.pipelines import _get_profile_object


class TestPipelineProfileResolution(unittest.TestCase):
    """Covers both `pype pipelines` and `pype run`, which share this
    helper."""

    def test_no_profile_requested_raises(self):
        with self.assertRaises(ProfileError) as caught:
            _get_profile_object(None)
        self.assertIn("required", str(caught.exception))

    def test_unknown_profile_raises_naming_it(self):
        with self.assertRaises(ProfileError) as caught:
            _get_profile_object("definitely_not_a_real_profile")
        message = str(caught.exception)
        self.assertIn("definitely_not_a_real_profile", message)
        self.assertIn("not found", message)

    def test_valid_profile_resolves(self):
        profile = _get_profile_object("test_path")
        self.assertEqual(profile.__name__, "test_path")


class TestSnippetsProfileResolution(unittest.TestCase):

    def setUp(self):
        self.held, sys.stdout = sys.stdout, StringIO()
        self.parser = argparse.ArgumentParser(prog="pype", description="Test")
        self.subparsers = self.parser.add_subparsers(dest="modules")

    def tearDown(self):
        sys.stdout = self.held

    def test_no_profile_requested_runs_with_warned_dummy(self):
        tmp_path = os.path.join("test", "data", "tmp")
        output = os.path.join(tmp_path, "hello_no_profile.txt")

        with self.assertLogs("hello", level="WARNING") as caught:
            snippets.snippets(
                self.subparsers,
                None,
                [
                    "--log",
                    tmp_path,
                    "hello",
                    "--word",
                    "world",
                    "-o",
                    output,
                ],
                None,
            )
        self.assertTrue(
            any("No profile selected" in message for message in caught.output)
        )
        with open(output, "rt") as file_out:
            self.assertEqual(file_out.read(), "WORLD\n")

    def test_unknown_profile_raises_naming_it(self):
        tmp_path = os.path.join("test", "data", "tmp")
        output = os.path.join(tmp_path, "hello_unknown_profile.txt")

        with self.assertRaises(ProfileError) as caught:
            snippets.snippets(
                self.subparsers,
                None,
                [
                    "--log",
                    tmp_path,
                    "hello",
                    "--word",
                    "world",
                    "-o",
                    output,
                ],
                "definitely_not_a_real_profile",
            )
        message = str(caught.exception)
        self.assertIn("definitely_not_a_real_profile", message)
        self.assertIn("not found", message)

    def test_known_profile_resolves_without_dummy(self):
        tmp_path = os.path.join("test", "data", "tmp")
        output = os.path.join(tmp_path, "hello_with_profile.txt")

        # A real profile in use never logs the dummy-fallback warning.
        with self.assertRaises(AssertionError):
            with self.assertLogs("hello", level="WARNING"):
                snippets.snippets(
                    self.subparsers,
                    None,
                    [
                        "--log",
                        tmp_path,
                        "hello",
                        "--word",
                        "world",
                        "-o",
                        output,
                    ],
                    "test_path",
                )


if __name__ == "__main__":
    unittest.main()
