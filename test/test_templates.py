"""Counts of an nargs argument (template_arguments: {n: {count: arg}})."""

import os
from unittest import mock

import pytest
import yaml

from pype.argparse import ArgumentParser
from pype.exceptions import PipelineError
from pype.modules import run
from pype.utils.pipeline import Pipeline


def _pipeline(tmp_path, nargs="*", defaults=None):
    path = tmp_path / "counted.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "info": {
                    "description": "count",
                    "api": "2.1.0",
                    "nargs": {"word": nargs} if nargs else {},
                    "defaults": defaults or {},
                    "template_arguments": {
                        "dir": "Base folder",
                        "n_words": {"count": "word"},
                    },
                    "template_paths": {
                        "out": {
                            "template": "%(dir)s/joint_%(n_words)s/out",
                            "type": "file",
                        },
                    },
                },
                "steps": {
                    "step_hello": {
                        "name": "hello",
                        "type": "snippet",
                        "arguments": {
                            "--word": "%(word)s",
                            "--output": "%(out)s",
                        },
                    }
                },
            }
        )
    )
    return Pipeline(str(path), "counted")


def _submitted_argv(pipeline, tmp_path, *argv):
    """The arguments that `pype run` gives to the pipeline."""
    with (
        mock.patch.object(
            run, "get_pipelines", return_value={"counted": pipeline}
        ),
        mock.patch.object(pipeline, "submit", create=True) as submit,
        mock.patch.object(run, "_execute_post_pipeline"),
    ):
        run.run_args(
            ArgumentParser(),
            ["--log", str(tmp_path / "log"), "counted"]
            + ["--dir", str(tmp_path), *argv],
            "test_path",
        )
    return submit.call_args[0][1]


def test_adding_a_value_changes_the_folder(tmp_path):
    pipeline = _pipeline(tmp_path)
    for words in (["aa"], ["aa", "bb"], ["aa", "bb", "cc"]):
        folder = tmp_path / f"joint_{len(words)}"
        argv = _submitted_argv(pipeline, tmp_path, "--word", *words)
        assert argv == ["--out", str(folder / "out"), "--word", *words]
        assert os.path.isdir(folder)


def test_plain_string_default_is_one_value(tmp_path):
    pipeline = _pipeline(tmp_path, defaults={"word": "None"})
    argv = _submitted_argv(pipeline, tmp_path)
    assert argv[1] == str(tmp_path / "joint_1" / "out")


def test_count_is_not_asked_to_the_user(tmp_path):
    parser = run.build_run_argparse(_pipeline(tmp_path), ArgumentParser())
    assert {"dir", "word"} == {a.dest for a in parser._actions} - {"help"}


@pytest.mark.parametrize("nargs", [None, "?", 2])
def test_only_lists_can_be_counted(tmp_path, nargs):
    with pytest.raises(PipelineError, match="needs nargs"):
        _pipeline(tmp_path, nargs=nargs)
