# cSpell:word pype

"""Mistakes in a pipeline that used to be ignored without a word."""

import os
import shutil
import tempfile
import unittest
from pathlib import Path

import yaml

from pype.exceptions import PipelineDependencyError, PipelineError
from pype.utils.pipeline import Pipeline
from pype.validation.core import ValidationContext
from pype.validation.pipeline_validator import PipelineValidator


class TestPipelineKeys(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def write(self, step=None, info=None, arguments=None):
        path = os.path.join(self.tmp, "wrong.yaml")
        first = {
            "name": "lower_fa",
            "type": "snippet",
            "arguments": arguments or {"-i": "%(fa)s", "-o": "%(out)s"},
        }
        first.update(step or {})
        with open(path, "wt") as handle:
            yaml.safe_dump(
                {
                    "info": {"description": "x", "api": "2.1.0", **(info or {})},
                    "steps": {"step_a": first},
                },
                handle,
                sort_keys=False,
            )
        return path

    def diagnostics(self, path):
        context = ValidationContext(workspace_root=Path("test/data"))
        found = PipelineValidator(context).validate(Path(path)).diagnostics
        lines = Path(path).read_text().splitlines()
        return [(d.code, d.message, lines[d.location.line].strip()) for d in found]

    def test_unknown_key(self):
        path = self.write({"final_output": ["out"]})
        with self.assertRaises(PipelineError) as error:
            Pipeline(path, "wrong")
        message = str(error.exception)
        for text in ("step_a", "'final_output'", "'final_outputs'"):
            self.assertIn(text, message)
        ((_, _, line),) = self.diagnostics(path)
        self.assertEqual("final_output:", line)

    def test_unknown_key_that_looks_like_nothing(self):
        with self.assertRaisesRegex(PipelineError, "valid keys are name, type"):
            Pipeline(self.write({"zzz": 1}), "wrong")

    def test_final_outputs_on_a_pipeline_step(self):
        for kind in ("pipeline", "batch_pipeline"):
            step = {"name": "p1_test", "type": kind, "final_outputs": ["out"]}
            with self.assertRaises(PipelineDependencyError):
                Pipeline(self.write(step), "wrong")

    def test_flag_default(self):
        arguments = {
            "-i": "%(fa)s",
            "-o": "%(out)s",
            "--exome": {"value": "%(exome)s", "action": "store_true"},
        }
        for value, wrong in ((True, 1), (False, 0), ("None", 0)):
            path = self.write(
                info={"defaults": {"exome": value}}, arguments=arguments
            )
            found = [
                line
                for code, _, line in self.diagnostics(path)
                if code == "flag-default-ignored"
            ]
            self.assertEqual(["exome: true"] * wrong, found)


if __name__ == "__main__":
    unittest.main()
