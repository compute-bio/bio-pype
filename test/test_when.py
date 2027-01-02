# cSpell:word pype

"""Switches: ``info.switches`` and ``when``.

The chosen path must behave as a pipeline written by hand for it, and a
forgotten or unused argument must stop the run before anything starts.
"""

import os
import re
from pathlib import Path
from unittest import mock

import pytest
import yaml

from pype.argparse import ArgumentParser
from pype.exceptions import PipelineError
from pype.modules import pipelines as pipelines_module
from pype.modules import run as run_module
from pype.utils import pipeline as pipeline_module
from pype.utils.pipeline import Pipeline
from pype.validation.core import ValidationContext
from pype.validation.pipeline_validator import PipelineValidator

TUMOR_NORMAL = {"mode": "tumor_normal"}
TUMOR_ONLY = {"mode": "tumor_only"}
MODE = {
    "switches": {"mode": "With or without the normal"},
    "choices": {"mode": ["tumor_normal", "tumor_only"]},
    "defaults": {"mode": "tumor_normal"},
}


def step(name, given, out, deps=(), **more):
    """A step that makes ``out``, which names its job in the tests."""
    return {
        "name": name,
        "type": "snippet",
        "depends_on": list(deps),
        "arguments": {"-l" if name == "merge_fa" else "-i": given, "-o": out},
        **more,
    }


@pytest.fixture
def world(tmp_path):
    """Write pipelines and run them with the dry_run queue."""
    return World(tmp_path)


class World:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.yaml = tmp_path / "pipelines"
        self.yaml.mkdir()
        self.logs = tmp_path / "logs"

    def write(self, name, steps, **info):
        path = self.yaml / f"{name}.yaml"
        content = {
            "info": {"description": "x", "api": "2.1.0", **info},
            "steps": steps,
        }
        path.write_text(yaml.safe_dump(content, sort_keys=False))
        return str(path)

    def load(self, name):
        with self.pipelines():
            return Pipeline(str(self.yaml / f"{name}.yaml"), name)

    def pipelines(self):
        files = [str(p) for p in self.yaml.glob("*.yaml")]
        return mock.patch.object(
            pipeline_module, "package_files", lambda *_: files
        )

    def run(self, name, *argv, command="pipelines"):
        """Run and return {output: (arguments, outputs it waits for)}."""
        before = set(self.logs.iterdir()) if self.logs.exists() else set()
        parsers = ArgumentParser(prog="pype").add_subparsers(dest="modules")
        module = {"pipelines": pipelines_module, "run": run_module}[command]
        with self.pipelines():
            getattr(module, command)(
                parsers,
                command,
                ["--queue", "dry_run", "--log", str(self.logs), name]
                + [str(a) for a in argv],
                "test_path",
            )
        (log,) = set(self.logs.iterdir()) - before
        runtime = log / "pipeline_runtime.yaml"
        data = yaml.safe_load(runtime.read_text()) or {}
        jobs = {k: j for k, j in data.items() if not k.startswith("__")}
        outputs = {
            k: re.search(r"-o (\S+)", j["command"]).group(1)
            for k, j in jobs.items()
        }
        return {
            outputs[k]: (
                j["command"],
                sorted(outputs[d] for d in j.get("dependencies") or []),
            )
            for k, j in jobs.items()
        }

    def waits(self, *args, **kwargs):
        return {k: deps for k, (_, deps) in self.run(*args, **kwargs).items()}

    def diagnostics(self, name):
        path = self.yaml / f"{name}.yaml"
        validator = PipelineValidator(ValidationContext(workspace_root=self.tmp))
        with self.pipelines():
            found = validator.validate(path).diagnostics
        lines = path.read_text().splitlines()
        return [
            (d.code, d.message, lines[d.location.line].strip()) for d in found
        ]


def calls(world, name="calls", **info):
    """A tumor/normal pipeline that can also run without the normal."""
    steps = {
        "normal": step("lower_fa", "%(normal)s", "%(low_n)s", when=TUMOR_NORMAL),
        "tumor": step("lower_fa", "%(tumor)s", "%(low_t)s"),
        "call": step(
            "merge_fa",
            ["%(low_t)s", {"when": TUMOR_NORMAL, "value": "%(low_n)s"}],
            "%(out)s",
            ["normal", "tumor"],
        ),
    }
    return world.write(name, steps, **{**MODE, **info})


TEMPLATES = {
    "low_n": {"template": "%(dir)s/normal/%(normal)s.fa", "type": "file"},
    "low_t": {"template": "%(dir)s/tumor/%(tumor)s.fa", "type": "file"},
    "out": {"template": "%(dir)s/calls_%(mode)s/out.fa", "type": "file"},
}
TUMOR = ("--tumor", "t", "--low_t", "LT", "--out", "OUT")
NORMAL = ("--normal", "n", "--low_n", "LN")


# The four cases: pype pipelines


def test_default_path(world):
    calls(world)
    jobs = world.run("calls", *TUMOR, *NORMAL)
    assert set(jobs) == {"LN", "LT", "OUT"}
    assert "-l LT LN" in jobs["OUT"][0]
    assert jobs["OUT"][1] == ["LN", "LT"]


def test_other_path_does_not_ask_for_its_arguments(world):
    calls(world)
    jobs = world.run("calls", "--mode", "tumor_only", *TUMOR)
    assert set(jobs) == {"LT", "OUT"}
    assert "LN" not in jobs["OUT"][0]
    assert jobs["OUT"][1] == ["LT"]


def test_forgotten_normal_stops(world, capsys):
    calls(world)
    with pytest.raises(SystemExit):
        world.run("calls", *TUMOR)
    error = capsys.readouterr().err
    assert "required with --mode tumor_normal: --normal, --low_n" in error


def test_normal_given_but_not_used_stops(world, capsys):
    calls(world)
    with pytest.raises(SystemExit):
        world.run("calls", "--mode", "tumor_only", *TUMOR, *NORMAL)
    error = capsys.readouterr().err
    assert "not used with --mode tumor_only: --normal, --low_n" in error


# The four cases: pype run


def test_run_makes_only_the_folders_of_the_path(world):
    calls(
        world,
        template_paths=TEMPLATES,
        template_extra_paths=["%(dir)s/tmp", "%(dir)s/tmp_%(normal)s"],
    )
    out = world.tmp / "project"
    jobs = world.run(
        "calls", "--dir", out, "--tumor", "t", "--normal", "n", command="run"
    )
    assert set(jobs) == {
        f"{out}/normal/n.fa",
        f"{out}/tumor/t.fa",
        f"{out}/calls_tumor_normal/out.fa",
    }
    assert sorted(os.listdir(out)) == [
        "calls_tumor_normal", "normal", "tmp", "tmp_n", "tumor",
    ]

    out = world.tmp / "tumor_only"
    jobs = world.run(
        *("calls", "--dir", out, "--tumor", "t", "--mode", "tumor_only"),
        command="run",
    )
    assert set(jobs) == {f"{out}/tumor/t.fa", f"{out}/calls_tumor_only/out.fa"}
    assert sorted(os.listdir(out)) == ["calls_tumor_only", "tmp", "tumor"]


@pytest.mark.parametrize(
    "argv, message",
    [
        ([], "required with --mode tumor_normal: --normal"),
        (
            ["--mode", "tumor_only", "--normal", "n"],
            "not used with --mode tumor_only: --normal",
        ),
        (["--mode", "tumor_onyl"], "invalid choice"),
    ],
)
def test_run_stops_before_writing_anything(world, capsys, argv, message):
    calls(world, template_paths=TEMPLATES)
    out = world.tmp / "project"
    with pytest.raises(SystemExit):
        world.run("calls", "--dir", out, "--tumor", "t", *argv, command="run")
    assert message in capsys.readouterr().err
    assert not out.exists() and not world.logs.exists()


def test_run_count_of_an_argument_that_is_off(world):
    steps = {
        "a": step("lower_fa", "%(tumor)s", "%(out)s"),
        "b": step("merge_fa", "%(panel)s", "%(joint)s", when={"panel_on": True}),
    }
    world.write(
        "counted",
        steps,
        switches={"panel_on": "Merge the panel"},
        nargs={"panel": "+"},
        template_arguments={"dir": "Base", "n": {"count": "panel"}},
        template_paths={
            "out": {"template": "%(dir)s/out.fa", "type": "file"},
            "joint": {"template": "%(dir)s/joint_%(n)s/o.fa", "type": "file"},
        },
    )
    argv = ("counted", "--dir", world.tmp / "p", "--tumor", "t")
    assert set(world.run(*argv, command="run")) == {f"{world.tmp}/p/out.fa"}
    jobs = world.run(*argv, "--panel_on", "--panel", "x", "y", command="run")
    assert f"{world.tmp}/p/joint_2/o.fa" in jobs


# Kinds of switch


def test_flag_list_and_two_switches(world):
    steps = {
        "a": step("lower_fa", "in", "A", when={"extra": True}),
        "b": step("lower_fa", "in", "B", when={"extra": False}),
        "c": step("lower_fa", "in", "C", when={"kind": ["x", "y"]}),
        "d": step("lower_fa", "in", "D", when={"kind": "x", "extra": True}),
    }
    world.write(
        "flags",
        steps,
        switches={"extra": "More", "kind": "Which one"},
        choices={"kind": ["x", "y", "z"]},
    )
    assert set(world.run("flags", "--kind", "z")) == {"B"}
    assert set(world.run("flags", "--kind", "y", "--extra")) == {"A", "C"}
    assert set(world.run("flags", "--ki", "x", "--ext")) == {"A", "C", "D"}


def test_a_switch_without_default_must_be_given(world, capsys):
    calls(world, defaults={})
    with pytest.raises(SystemExit):
        world.run("calls", *TUMOR, *NORMAL)
    assert "--mode" in capsys.readouterr().err


def test_a_default_is_not_an_argument_given_by_the_user(world):
    steps = {
        "a": step("lower_fa", "in", "A"),
        "b": step("lower_fa", "%(size)i", "B", when={"extra": True}),
    }
    world.write(
        "sized", steps, switches={"extra": "More"}, defaults={"size": 5}
    )
    assert set(world.run("sized")) == {"A"}
    assert "-i 5" in world.run("sized", "--extra")["B"][0]


# Where a `when` can be written


def test_when_on_nested_arguments(world):
    made = {
        "type": "composite_arg",
        "value": {
            "snippet_name": "lower_fa",
            "result_key": "out",
            "result_arguments": {
                "-o": [
                    {"when": TUMOR_NORMAL, "value": "pair"},
                    {"when": TUMOR_ONLY, "value": "alone"},
                ]
            },
        },
    }
    steps = {
        "composite": step("reverse_fa", made, "COMPOSITE"),
        "whole": step("merge_fa", ["x", {**made, "when": TUMOR_ONLY}], "WHOLE"),
        "batch": {
            "name": "merge_fa",
            "type": "batch_snippet",
            "arguments": {
                "--input_batch": {
                    "type": "batch_list_arg",
                    "value": {
                        "-l": {**made, "when": TUMOR_ONLY},
                        "-o": "%(outs)s",
                    },
                }
            },
        },
        "clean": step(
            "lower_fa",
            "x",
            "CLEAN",
            clean_after=["always", {"when": TUMOR_ONLY, "value": "sometimes"}],
        ),
    }
    world.write("nested", steps, **MODE, nargs={"outs": "+"})
    jobs = world.run("nested", "--outs", "B1")
    assert "-i pair" in jobs["COMPOSITE"][0]
    assert "-l x " in jobs["WHOLE"][0] and "alone" not in jobs["WHOLE"][0]
    assert "-l" not in jobs["B1"][0].split()
    jobs = world.run("nested", "--outs", "B1", "--mode", "tumor_only")
    assert "-i alone" in jobs["COMPOSITE"][0]
    assert "-l x alone" in jobs["WHOLE"][0]
    assert "-l alone" in jobs["B1"][0]
    for mode, kept in ((TUMOR_NORMAL, 1), (TUMOR_ONLY, 2)):
        pipeline = world.load("nested")
        pipeline.switch_off(mode)
        cleaned = pipeline.step_map["clean"].clean_after.arguments
        assert len(cleaned) == kept


# Dependencies on a step that is off

OFF = {"extra": True}
EXTRA = {"switches": {"extra": "One more step"}}


def test_dependents_wait_for_what_comes_before(world):
    steps = {
        "a": step("lower_fa", "in", "A"),
        "b": step("lower_fa", "A", "B", ["a"], when=OFF),
        "b2": step("lower_fa", "B", "B2", ["b"], when=OFF),
        "c": step("lower_fa", "A", "C", ["b2"]),
    }
    world.write("chain", steps, **EXTRA)
    assert world.waits("chain") == {"A": [], "C": ["A"]}
    assert world.waits("chain", "--extra")["C"] == ["B2"]


@pytest.mark.parametrize("dependency", ["sub", "sub.first", "sub.last"])
def test_step_off_inside_a_sub_pipeline(world, dependency):
    world.write(
        "sub",
        {
            "first": step("lower_fa", "A", "FIRST", when=OFF),
            "middle": step("lower_fa", "A", "MIDDLE", ["first"]),
            "last": step("lower_fa", "MIDDLE", "LAST", ["middle"], when=OFF),
        },
        **EXTRA,
    )
    extra = {"action": "store_true", "value": "%(more)s"}
    steps = {
        "a": step("lower_fa", "in", "A"),
        "sub": {
            "name": "sub",
            "type": "pipeline",
            "depends_on": ["a"],
            "arguments": {"--extra": extra},
        },
        "c": step("lower_fa", "MIDDLE", "C", [dependency]),
    }
    world.write("parent", steps, switches={"more": "Passed with another name"})
    waits = world.waits("parent")
    assert set(waits) == {"A", "MIDDLE", "C"}
    assert waits["MIDDLE"] == ["A"]
    assert waits["C"] == (["A"] if dependency == "sub.first" else ["MIDDLE"])
    on = {"sub": "LAST", "sub.first": "FIRST", "sub.last": "LAST"}
    assert world.waits("parent", "--more")["C"] == [on[dependency]]


@pytest.mark.parametrize("dependency", ["sub", "sub.only"])
def test_sub_pipeline_off_or_empty(world, dependency):
    world.write("sub", {"only": step("lower_fa", "A", "ONLY", when=OFF)}, **EXTRA)
    sub = {"name": "sub", "type": "pipeline", "depends_on": ["a"]}
    flag = {"--extra": {"action": "store_true", "value": "%(extra)s"}}
    for name, one in {
        "empty": {**sub, "arguments": flag},
        "off": {**sub, "arguments": {"--extra": True}, "when": OFF},
    }.items():
        steps = {
            "a": step("lower_fa", "in", "A"),
            "sub": one,
            "c": step("lower_fa", "A", "C", [dependency]),
        }
        world.write(name, steps, **EXTRA)
        assert world.waits(name) == {"A": [], "C": ["A"]}
        assert world.waits(name, "--extra")["C"] == ["ONLY"]


def test_dotted_reference_into_a_nested_sub_pipeline_that_is_off(world):
    world.write("low", {"x": step("lower_fa", "A", "X")})
    world.write(
        "mid", {"low": {"name": "low", "type": "pipeline", "when": OFF}}, **EXTRA
    )
    flag = {"--extra": {"action": "store_true", "value": "%(extra)s"}}
    steps = {
        "a": step("lower_fa", "in", "A"),
        "mid": {
            "name": "mid",
            "type": "pipeline",
            "depends_on": ["a"],
            "arguments": flag,
        },
        "c": step("lower_fa", "A", "C", ["mid.low.x"]),
    }
    world.write("top", steps, **EXTRA)
    assert world.waits("top") == {"A": [], "C": ["A"]}
    assert world.waits("top", "--extra")["C"] == ["X"]


def test_a_different_path_for_each_sample_of_a_batch(world):
    calls(world)
    table = world.tmp / "samples.tsv"
    table.write_text(
        "--tumor\t--low_t\t--normal\t--low_n\t--mode\t--out\n"
        "t1\tLT1\tn1\tLN1\ttumor_normal\tOUT1\n"
        "t2\tLT2\tNone\tNone\ttumor_only\tOUT2\n"
    )
    steps = {
        "first": step("lower_fa", "in", "FIRST"),
        "samples": {
            "name": "calls",
            "type": "batch_pipeline",
            "depends_on": ["first"],
            "arguments": {
                "--input_batch": {
                    "type": "batch_file_arg",
                    "value": "%(samples)s",
                }
            },
        },
        "normals": step("lower_fa", "x", "NORMALS", ["samples.normal"]),
    }
    world.write("cohort", steps)
    waits = world.waits("cohort", "--samples", table)
    assert set(waits) == {
        *("FIRST", "LN1", "LT1", "OUT1", "LT2", "OUT2", "NORMALS")
    }
    assert waits["OUT1"] == ["LN1", "LT1"] and waits["OUT2"] == ["LT2"]
    # sample 2 has no normal: what its step would have waited for
    assert waits["NORMALS"] == ["FIRST", "LN1"]


def test_aligned_step_that_is_off(world):
    def batch(given, out, deps, **more):
        value = {"--input": given, "-o": out}
        return {
            "name": "lower_fa",
            "type": "batch_snippet",
            "depends_on": deps,
            "arguments": {"-b": {"type": "batch_list_arg", "value": value}},
            **more,
        }

    steps = {
        "a": batch("%(fa)s", "%(one)s", []),
        "b": batch("%(fa)s", "%(two)s", ["a"], batch_align=["a"], when=OFF),
        "c": batch("%(fa)s", "%(three)s", ["b"], batch_align=["b"]),
    }
    nargs = dict.fromkeys(("fa", "one", "two", "three"), "+")
    world.write("aligned", steps, **EXTRA, nargs=nargs)
    argv = ("--fa", "f1", "f2", "--one", "A1", "A2", "--three", "C1", "C2")
    waits = world.waits("aligned", *argv)
    assert waits["C1"] == waits["C2"] == ["A1", "A2"]
    waits = world.waits("aligned", *argv, "--two", "B1", "B2", "--extra")
    assert waits["C1"] == ["B1"] and waits["C2"] == ["B2"]


def test_finished_path_is_still_pruned(world):
    final = world.tmp / "final.fa"
    steps = {
        "a": step("lower_fa", "in", "A"),
        "b": step("lower_fa", "A", str(final), ["a"], final_outputs=["out"]),
        "c": step("lower_fa", str(final), "C", ["b"], when=OFF),
    }
    world.write("done", steps, **EXTRA)
    assert set(world.run("done")) == {"A", str(final)}
    final.write_text(">x\nACGT\n")
    assert world.run("done") == {}
    assert world.waits("done", "--extra") == {"C": []}


# A switch through two levels


@pytest.mark.parametrize("command", ["pipelines", "run"])
def test_switch_passed_down(world, command):
    calls(world, "sub")
    both = {"low_t": "LT", "tumor": "t", "low_n": "LN", "out": "OUT"}
    arguments = {f"--{k}": v for k, v in both.items()}
    arguments["--low_n"] = {"when": TUMOR_NORMAL, "value": "LN"}
    arguments["--normal"] = {"when": TUMOR_NORMAL, "value": "%(normal)s"}
    sub = {"name": "sub", "type": "pipeline"}
    passed = {**arguments, "--mode": "%(mode)s"}
    template = {"logs": {"template": str(world.logs), "type": "directory"}}
    world.write(
        "top", {"s": {**sub, "arguments": passed}}, **MODE, template_paths=template
    )
    assert set(world.run("top", "--normal", "n", command=command)) == {
        *("LN", "LT", "OUT")
    }
    assert set(world.run("top", "--mode", "tumor_only", command=command)) == {
        *("LT", "OUT")
    }
    # fixed by the upper pipeline
    fixed = {**both, "mode": "tumor_only"}
    del fixed["low_n"]
    world.write(
        "fixed",
        {"s": {**sub, "arguments": {f"--{k}": v for k, v in fixed.items()}}},
    )
    assert set(world.run("fixed")) == {"LT", "OUT"}


def test_switch_not_passed_down_stops(world, capsys):
    calls(world, "sub")
    arguments = {"--tumor": "t", "--low_t": "LT", "--out": "OUT"}
    sub = {"name": "sub", "type": "pipeline", "arguments": arguments}
    world.write("top", {"s": sub, "x": step("lower_fa", "a", "X", when=OFF)}, **EXTRA)
    with pytest.raises(SystemExit):
        world.run("top")
    error = capsys.readouterr().err
    assert "required with --mode tumor_normal: --normal, --low_n" in error


# Mistakes


@pytest.mark.parametrize(
    "info, when, message",
    [
        ({}, {"mdoe": "tumor_only"}, "'mdoe' is not declared.*mean 'mode'"),
        ({}, {"mode": "tumor"}, "can't be 'tumor', only: tumor_normal, tu"),
        ({}, {"mode": True}, "can't be 'True'"),
        ({}, {"mode": []}, "can't be ''"),
        ({}, {}, "must map a switch to its value"),
        ({}, "tumor_only", "must map a switch to its value"),
        ({}, None, "in a place where it is not read"),
        ({"choices": {}, "defaults": {}}, TUMOR_ONLY, "only: true, false"),
    ],
)
def test_wrong_when(world, info, when, message):
    for name, steps in {
        "on_step": {"a_step": step("lower_fa", "a", "A", when=when)},
        "on_argument": {
            "a_step": step("lower_fa", {"when": when, "value": "a"}, "A")
        },
    }.items():
        world.write(name, steps, **{**MODE, **info})
        with pytest.raises(PipelineError, match=message) as error:
            world.load(name)
        assert "a_step" in str(error.value)


def test_when_where_it_would_be_ignored(world):
    made = {"snippet_name": "lower_fa", "result_key": "out", "when": TUMOR_ONLY}
    made["result_arguments"] = {"-o": "x"}
    composite = {"type": "composite_arg", "value": made}
    world.write("lost", {"s": step("lower_fa", composite, "A")}, **MODE)
    with pytest.raises(PipelineError, match="in a place where it is not read"):
        world.load("lost")
    batch = {"type": "batch_file_arg", "value": "%(f)s", "when": TUMOR_ONLY}
    steps = {"s": {"name": "lower_fa", "type": "batch_snippet"}}
    steps["s"]["arguments"] = {"--input_batch": batch}
    world.write("batch", steps, **MODE)
    with pytest.raises(PipelineError, match="whole batch argument"):
        world.load("batch")


@pytest.mark.parametrize(
    "info, message",
    [
        ({"switches": {"mode": None}}, "needs a description"),
        ({"switches": ["mode"]}, "must map each name"),
        ({"arguments": {"mode": "x"}}, "can't be in 'arguments' too"),
        ({"nargs": {"mode": "+"}}, "can't be in 'nargs' too"),
        ({"defaults": {"mode": "tumor"}}, "default of switch 'mode' is 'tumor'"),
        ({"choices": {"mode": [True, False]}}, "with quotes for words like yes"),
    ],
)
def test_wrong_switches(world, info, message):
    world.write("wrong", {"s": step("lower_fa", "a", "A")}, **{**MODE, **info})
    with pytest.raises(PipelineError, match=message):
        world.load("wrong")


# Help and validation


@pytest.mark.parametrize("command", ["pipelines", "run"])
def test_help(world, command):
    calls(world, template_paths=TEMPLATES)
    pipeline = world.load("calls")
    if command == "run":
        parser = ArgumentParser(prog="x")
        run_module.build_run_argparse(pipeline, parser)
    else:
        parser = pipeline_module.pipeline_argparse_ui(
            pipeline, ArgumentParser(prog="x").add_subparsers(), mock.Mock()
        )
    text = " ".join(parser.format_help().split())
    switches = text.index("Switches:")
    assert switches < text.index("With or without the normal")
    assert text.count("--mode {tumor_normal,tumor_only}") == 2  # usage, group
    (normal,) = [a for a in parser._actions if a.dest == "normal"]
    (tumor,) = [a for a in parser._actions if a.dest == "tumor"]
    assert "(only with --mode tumor_normal)" in normal.help
    assert "only with" not in tumor.help


def test_validate_every_path(world):
    assert calls(world) and world.diagnostics("calls") == []
    out = {"when": TUMOR_NORMAL, "value": "%(out)s"}
    for name, snippet, arguments in (
        ("python", "lower_fa", {"-i": "%(fa)s", "-o": out}),
        ("markdown", "test_choice", {"--bin_size": "%(n)i", "-o": out}),
    ):
        one = {"name": snippet, "type": "snippet", "arguments": arguments}
        world.write(name, {"s": one}, **MODE)
        ((code, message, _),) = world.diagnostics(name)
        assert code == "missing-required-argument"
        assert "--output" in message
        assert "(with --mode tumor_only)" in message


def test_validate_reads_a_result_that_is_off(world):
    made = {
        "type": "composite_arg",
        "value": {
            "snippet_name": "reverse_fa",
            "result_key": "out",
            "result_arguments": {"-o": "N"},
        },
    }
    steps = {
        "normal": step("reverse_fa", "n", "N", when=TUMOR_NORMAL),
        "call": step("merge_fa", ["T", made], "OUT", ["normal"]),
    }
    world.write("reads", steps, **MODE)
    ((code, message, line),) = world.diagnostics("reads")
    assert code == "result-of-switched-off-step"
    assert "(with --mode tumor_only)" in message and "reverse_fa" in line
    made["when"] = TUMOR_NORMAL
    world.write("reads", steps, **MODE)
    assert world.diagnostics("reads") == []


def test_validate_switch_that_does_nothing(world):
    world.write("idle", {"s": step("lower_fa", "a", "A")}, **MODE)
    ((code, _, line),) = world.diagnostics("idle")
    assert code == "unused-switch" and line.startswith("mode:")
    # passed on or used in a path is enough
    world.write("used", {"s": step("lower_fa", "%(mode)s", "A")}, **MODE)
    assert world.diagnostics("used") == []
