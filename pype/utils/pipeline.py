"""Pipeline configuration and execution system.

This module manages the complete pipeline lifecycle:
- Loading pipeline definitions from YAML
- Validating pipeline configurations
- Resolving dependencies between components
- Processing pipeline arguments
- Executing pipeline components
- Managing job submission and tracking

Key classes:
- Pipeline: Main pipeline configuration container
- PipelineItem: Individual executable pipeline component
- PipelineConfig: Configuration validation and loading
- JobState: Pipeline execution state tracking
"""

import csv
import hashlib
import json
import os
import re
import shlex
from copy import copy
from difflib import get_close_matches
from pathlib import Path
from pydoc import locate
from typing import Any, Callable, Optional

import yaml

from pype.__config__ import PYPE_PIPELINES, PYPE_QUEUES
from pype.__version__ import PIPELINES_API
from pype.argparse import ArgumentParser, RawTextHelpFormatter
from pype.exceptions import (
    ArgumentError,
    PipelineDependencyError,
    PipelineError,
    PipelineItemError,
    PipelineVersionError,
    SnippetNotFoundError,
)
from pype.misc import generate_uid, get_module_method, package_files
from pype.modules.snippets import PYPE_SNIPPETS_MODULES
from pype.utils.arguments import (
    PipelineItemArguments,
    compose_batch_description,
    get_arg_from_string,
    is_unset,
    when_matches,
)
from pype.utils.logs import PipelineLogDir
from pype.utils.overlay import _resolve_backend
from pype.utils.runtime import JobStatus, Runtime
from pype.utils.snippets import Snippet
from pype.utils.templates import template_counts, template_variables


class PipelineRegistry:
    """Per-run registry for deduplication and manifest tracking."""

    def __init__(self):
        self.manifest: list[dict] = []
        self.jobs_by_hash: dict[str, Optional[str]] = {}  # hash -> run_id
        self.jobs_by_path: dict[str, str] = {}  # path -> hash
        # Qualified step paths whose finals are present. Qualified, not bare
        # step ids: one registry is shared by the whole pipeline tree, so a
        # sub-pipeline step must not be confused with a parent step of the
        # same name.
        self.finalized_steps: set = set()
        # Count of iterations whose finals are present, per qualified step. A
        # batch step only counts as finalised once *every* iteration is done:
        # promoting on the first one would prune feeders that the remaining
        # iterations still need. Promotion happens in Pipeline.submit, which
        # knows the iteration count.
        self.finalized_iterations: dict[str, int] = {}
        # Qualified steps with at least one final output missing: they have to
        # run, so neither they nor what feeds them can be pruned.
        self.missing_finals: set = set()
        # Jobs of the steps found unnecessary. Only candidates: a job can have
        # consumers that are not submitted yet, so _prune_orphan_jobs decides.
        self.prunable_jobs: set = set()
        # Stack of enclosing step ids, pushed by exec_pipeline_unit around a
        # sub-pipeline run. Registration is sequential, so a plain stack is
        # enough; nothing here is touched once jobs are executing.
        self.step_path: list[str] = []

    def qualified(self, step_id: str) -> str:
        """Return ``step_id`` prefixed with the enclosing sub-pipeline steps.

        Uses the same dotted notation as ``depends_on`` references, so
        ``step_sub.step_align`` means the same thing in both places.
        """
        return ".".join(self.step_path + [step_id])

    def misses_finals(self, path: str) -> bool:
        """True if the step, or any step inside it, misses a final output."""
        return any(
            name == path or name.startswith(path + ".")
            for name in self.missing_finals
        )

    def write_tsv(self, path: str) -> None:
        if not self.manifest:
            return
        with open(path, "w", newline="") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=[
                    "snippet_name",
                    "step_name",
                    "result_key",
                    "path",
                    "final",
                ],
                delimiter="\t",
                lineterminator="\n",
            )
            writer.writeheader()
            writer.writerows(self.manifest)


def _results_hash(snippet_name: str, results_dict: dict) -> str:
    payload = json.dumps(
        {"snippet": snippet_name, "results": results_dict}, sort_keys=True
    )
    return hashlib.md5(payload.encode()).hexdigest()


def get_visible_pipelines(pype_pipelines: Any = PYPE_PIPELINES) -> list[str]:
    """Get list of available pipeline names.

    Args:
        pype_pipelines: Pipelines package to list, defaulting to the
            configured one.

    Returns:
        list of pipeline names, excluding those starting with __

    Raises:
        PipelineError: If pipeline directory cannot be read
    """
    try:
        visible_pipelines = []
        pipelines = package_files(pype_pipelines, ".yaml")
        for pipeline in sorted(pipelines):
            pipe_name = Path(pipeline).stem
            if not pipe_name.startswith("__"):
                visible_pipelines.append(pipe_name)
        return visible_pipelines
    except Exception as e:
        # Catches FileNotFoundError, PermissionError, and other I/O errors
        # when accessing pipeline package files
        raise PipelineError(f"Failed to list pipelines: {str(e)}") from e


def get_pipelines(
    subparsers,
    pipes: dict[str, Any],
    pype_pipelines: Any = PYPE_PIPELINES,
) -> dict[str, Any]:
    """Get all available pipelines and add them to parser.

    Args:
        subparsers: Subparsers to register each pipeline on, or None.
        pipes: Dictionary to store the loaded Pipeline objects in.
        pype_pipelines: Pipelines package to load from, defaulting to the
            configured one.

    Returns:
        Updated dictionary of pipeline name to Pipeline.
    """
    pipelines = package_files(pype_pipelines, ".yaml")
    for pipeline in sorted(pipelines):
        try:
            with open(pipeline, "rb") as pipe:
                pipe_dict = yaml.safe_load(pipe)
                pipe_name = os.path.basename(os.path.splitext(pipeline)[0])
                if subparsers:
                    if pipe_name.startswith("__"):
                        subparsers.add_parser(pipe_name, add_help=False)
                    else:
                        help_parser = pipe_dict["info"]["description"]
                        subparsers.add_parser(
                            pipe_name, help=help_parser, add_help=False
                        )
                pipes[pipe_name] = Pipeline(
                    pipeline, pipe_name, pype_pipelines=pype_pipelines
                )
        except AttributeError:
            pass
        except Exception as e:
            # Name the file and the reason: one bad pipeline stops every
            # pipeline command, and "Failed to load pipelines" alone left its
            # author looking for which one and why.
            raise PipelineError(
                f"Failed to load pipeline {pipeline}: {e}",
                context={"error": str(e)},
            ) from e
    return pipes


def cmp(a: Any, b: Any) -> int:
    return (a > b) - (a < b)


def compare_version(version1: str, version2: str) -> int:
    def normalize(v: str) -> list[int]:
        return [int(x) for x in re.sub(r"(\.0+)*$", "", v).split(".")]

    return cmp(normalize(version1), normalize(version2))


def normalize_arg_spec(arg_spec: Any) -> Any:
    """Normalize a single argument spec (handles composite_arg recursively)."""
    if (
        isinstance(arg_spec, dict)
        and arg_spec.get("type") == "composite_arg"
        and "value" in arg_spec
    ):
        composite_value = arg_spec["value"].copy()
        if "result_arguments" in composite_value:
            composite_value["result_arguments"] = normalize_arguments(
                composite_value["result_arguments"]
            )
        return {**arg_spec, "value": composite_value}
    return arg_spec


def normalize_arguments(arg_dict: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Convert compact arguments format into 2.0.0 API compatible
    list of objects. Supports recursive composite arguments.
    """
    result = []
    for prefix, value in arg_dict.items():
        # Case 1: simple string/number
        if isinstance(value, str):
            result.append({"prefix": prefix, "pipeline_arg": value})
        elif isinstance(value, bool):  # before int: bool is an int subclass
            result.append({"prefix": prefix, "pipeline_arg": value})
        elif isinstance(value, int):
            result.append({"prefix": prefix, "pipeline_arg": str(value)})
        elif isinstance(value, float):
            result.append({"prefix": prefix, "pipeline_arg": str(value)})
        # Case 2: list of values (multiple same-prefix args)
        # Can contain strings, numbers, or composite arguments (dicts)
        elif isinstance(value, list):
            for v in value:
                # Handle dict items in list (composite arguments)
                if isinstance(v, dict):
                    entry = {"prefix": prefix}

                    # composite arguments
                    if v.get("type") == "composite_arg" and isinstance(
                        v.get("value"), dict
                    ):
                        normalized = normalize_arg_spec(v)
                        entry["pipeline_arg"] = normalized["value"]
                    elif "value" in v:
                        entry["pipeline_arg"] = v["value"]
                    else:
                        raise ValueError(
                            f"Invalid argument object in list for {prefix}: {v}"
                        )

                    # copy over extra metadata (e.g., type, required)
                    entry.update(
                        {k: val for k, val in v.items() if k not in ("value")}
                    )
                    result.append(entry)
                # Handle simple values in list (strings, numbers)
                else:
                    result.append({"prefix": prefix, "pipeline_arg": v})

        # Case 3: dictionary with metadata (extended form)
        elif isinstance(value, dict):
            entry = {"prefix": prefix}

            # composite arguments
            if value.get("type") == "composite_arg" and isinstance(
                value.get("value"), dict
            ):
                normalized = normalize_arg_spec(value)
                entry["pipeline_arg"] = normalized["value"]
            # batch_list arguments with dict format (new dict-of-arguments)
            elif value.get("type") == "batch_list_arg" and isinstance(
                value.get("value"), dict
            ):
                batch_list_value = value["value"].copy()
                if isinstance(batch_list_value, dict):
                    entry["pipeline_arg"] = {
                        k: normalize_arg_spec(v)
                        for k, v in batch_list_value.items()
                    }
                else:
                    # Legacy list format - keep as-is
                    entry["pipeline_arg"] = batch_list_value
            elif "value" in value:
                entry["pipeline_arg"] = value["value"]
            else:
                raise ValueError(
                    f"Invalid argument object for {prefix}: {value}"
                )

            # copy over extra metadata (e.g., type, required)
            entry.update({k: v for k, v in value.items() if k not in ("value")})
            result.append(entry)

        else:
            raise ValueError(
                f"Unsupported argument format for {prefix}: {value}"
            )
    return result


def topological_sort(steps_dict: dict[str, Any]) -> list[str]:
    """Perform topological sort on pipeline steps.

    Args:
        steps_dict: Dictionary of step_id -> step definition

    Returns:
        list of step IDs in execution order (dependencies before dependents)
    """
    # Build adjacency list and in-degree map
    graph = {step_id: [] for step_id in steps_dict}
    in_degree = {step_id: 0 for step_id in steps_dict}

    for step_id, step_def in steps_dict.items():
        for dep_id in step_def.get("depends_on", []):
            # A dotted dep (step.substep) still orders after its top-level step.
            root_dep = dep_id.split(".", 1)[0]
            if root_dep in graph:
                graph[root_dep].append(step_id)
                in_degree[step_id] += 1

    # Kahn's algorithm
    queue = [step_id for step_id in steps_dict if in_degree[step_id] == 0]
    sorted_steps = []

    while queue:
        current = queue.pop(0)
        sorted_steps.append(current)

        for neighbor in graph[current]:
            in_degree[neighbor] -= 1
            if in_degree[neighbor] == 0:
                queue.append(neighbor)

    if len(sorted_steps) != len(steps_dict):
        raise ValueError("Circular dependency detected in pipeline")

    return sorted_steps


OPTIONAL_STEP_KEYS = (
    "requirements",
    "mute",
    "final_outputs",
    "batch_align",
    "clean_after",
    "when",
)
STEP_KEYS = ("name", "type", "arguments", "depends_on") + OPTIONAL_STEP_KEYS


def check_step_keys(steps: dict[str, Any], pipeline_name: str) -> None:
    """Raise a PipelineError on a step key that does not exist.

    A misspelled key would otherwise be ignored, and the pipeline would run
    without what it asks for (a dependency, a final output).
    """
    for step_id, step in steps.items():
        for key in step:
            if key in STEP_KEYS:
                continue
            close = get_close_matches(str(key), STEP_KEYS, 1)
            hint = (
                "did you mean '%s'?" % close[0]
                if close
                else "the valid keys are %s" % ", ".join(STEP_KEYS)
            )
            raise PipelineError(
                "Unknown key '%s' in step '%s': %s" % (key, step_id, hint),
                pipeline_name,
                step_id=step_id,
                key=key,
            )


def build_dag_structure(steps: dict[str, Any]) -> list[dict[str, Any]]:
    """Build flat DAG structure for pipeline execution.

    Instead of nested dependencies, creates a flat list of steps
    with explicit dependency tracking. Each step appears exactly once.

    Args:
        steps: Dictionary of step_id -> step definition from YAML

    Returns:
        list of step items in topological order (ready for execution)
    """
    step_map = {k: v for k, v in steps.items()}
    sorted_steps = topological_sort(step_map)

    items = []
    for step_id in sorted_steps:
        step = step_map[step_id]
        item = {
            "step_id": step_id,  # Track original step ID
            "name": step["name"],
            "type": step["type"],
            "arguments": normalize_arguments(step.get("arguments", {})),
            "depends_on": step.get("depends_on", []),  # Store as flat list
        }
        # Copy optional fields
        item.update({k: step[k] for k in OPTIONAL_STEP_KEYS if k in step})

        items.append(item)

    return items


# In the results of a switched off sub-pipeline: the jobs all its steps stand for
OFF_STEP = "*"


def _resolve_dep(
    dep: str,
    step_results: dict[str, Any],
    step_children: dict[str, Any],
) -> list[Any]:
    """Resolve a (possibly dotted) dependency to a flat list of job ids.

    A bare ``step_id`` looks up this level's results. A dotted
    ``step_id.sub_step`` descends into the referenced sub-pipeline's exposed
    ``(results, children)`` node. Recurses for any depth (depth is capped at
    validation time, not here). Any step of a switched off sub-pipeline
    resolves to what that sub-pipeline depended on.
    """
    inherited = step_results.get(OFF_STEP, [])
    if "." not in dep:
        result = step_results.get(dep, [])
        return (result if isinstance(result, list) else [result]) + inherited
    head, _, tail = dep.partition(".")
    child = step_children.get(head)
    if child is None:
        return list(inherited)
    return _resolve_dep(tail, child[0], child[1]) + inherited


def _normalize_batch_align(spec: Any) -> dict[str, Optional[str]]:
    """Normalize a step's ``batch_align`` spec to ``{dep: key or None}``.

    list form (``[dep, ...]``) means positional alignment (iteration i of this
    step pairs with iteration i of the producer) and maps every dep to None.
    Dict form (``{dep: key}``) means keyed alignment on a batch argument; the
    key is stored without its leading dashes. Mirrors the list/dict duality of
    ``columns`` on batch_file_arg.
    """
    if not spec:
        return {}
    if isinstance(spec, dict):
        return {dep: str(key).lstrip("-") for dep, key in spec.items()}
    if isinstance(spec, list):
        return {dep: None for dep in spec}
    raise PipelineError(
        "batch_align must be a list or a dict, got %s" % type(spec).__name__,
        str(spec),
    )


def _resolve_dep_groups(
    dep: str,
    step_map: dict[str, Any],
) -> Optional[list[tuple[dict[str, Any], list[Any]]]]:
    """Resolve a dependency to per-iteration ``(arg_dict, job_ids)`` groups.

    Unlike :func:`_resolve_dep`, which flattens a batch step's jobs into a
    single list, this keeps one group per batch iteration so a downstream batch
    step can depend on just the matching iteration.

    Returns None if the referenced step is not a batch step (nothing to align
    against); the caller turns that into a located error.
    """
    head, _, tail = dep.partition(".")
    item = step_map.get(head)
    groups = getattr(item, "batch_groups", None)
    if groups is None:
        return None
    if not tail:
        return groups
    nodes = getattr(item, "batch_sub_nodes", None) or []
    return [
        (arg_dict, _resolve_dep(tail, node[0], node[1]))
        for (arg_dict, _), node in zip(groups, nodes)
    ]


def _merge_node(dst: Any, src: Any) -> Any:
    """Union a ``(results, children)`` node into ``dst`` in place, recursively.

    Used to aggregate a sub-pipeline's per-step jobs across the iterations of a
    batch_pipeline so that ``batch_step.sub_step`` collects every iteration's
    jobs for that sub-step.
    """
    dst_results, dst_children = dst
    src_results, src_children = src
    for key, value in src_results.items():
        dst_results.setdefault(key, [])
        dst_results[key].extend(value if isinstance(value, list) else [value])
    for key, child in src_children.items():
        dst_children.setdefault(key, ({}, {}))
        _merge_node(dst_children[key], child)
    return dst


def _subpipeline_steps(
    pipeline_name: str, pype_pipelines: Any = PYPE_PIPELINES
) -> dict[str, Any]:
    """Return the top-level step definitions of a pipeline referenced by name.

    Args:
        pipeline_name: Name of the pipeline, without the .yaml extension.
        pype_pipelines: Pipelines package to search, defaulting to the
            configured one.

    Returns:
        Dict of the pipeline's top-level step id to its definition.

    Raises:
        PipelineError: If the pipeline cannot be found or read.
    """
    path = None
    for candidate in package_files(pype_pipelines, ".yaml"):
        if Path(candidate).stem == pipeline_name:
            path = candidate
            break
    if path is None:
        raise PipelineError(
            f"Referenced sub-pipeline '{pipeline_name}' not found",
            pipeline_name,
        )
    with open(path, "rb") as handle:
        definition = yaml.safe_load(handle)
    return definition.get("steps") or {}


def resolve_item_arguments(item: "PipelineItem", argv: list[str]) -> Any:
    """Resolve a pipeline item's arguments, adding step context on failure.

    Wraps ``item.arguments.to_dict(argv)`` so an ``ArgumentError`` raised
    deep inside argument resolution (e.g. a batch file's ``columns`` filter
    matching none of the file's header) is reported with the failing step's
    name and type, instead of surfacing as a bare, hard-to-place error.
    """
    try:
        return item.arguments.to_dict(argv)
    except ArgumentError as e:
        raise PipelineItemError(str(e), item.name, item.type) from e


def step_arguments(item: Any) -> list:
    """Arguments a step reads from its pipeline.

    Its ``arguments``, the ``clean_after`` paths (a value used only there is
    still a pipeline argument) and the legacy (API 2.0.0) dependencies.
    """
    arguments = dump_arguments(item.arguments)
    if getattr(item, "clean_after", None) is not None:
        arguments += dump_arguments(item.clean_after)
    for dep in getattr(item, "deps", None) or []:
        arguments += dump_arguments(dep.arguments, dep)
    return arguments


def _walk_arguments(item: Any) -> Any:
    """Yield every argument of a step, nested ones too, with its conditions.

    The conditions are the ``when`` of the step, of the arguments around it
    and its own.
    """

    def walk(container: Any, outer: list[Any]) -> Any:
        for arg in container.arguments:
            conditions = outer + ([arg.when] if arg.when else [])
            yield arg, conditions
            if getattr(arg, "arguments", None) is not None:
                yield from walk(arg.arguments, conditions)

    outer = [item.when] if item.when else []
    yield from walk(item.arguments, outer)
    if item.clean_after is not None:
        yield from walk(item.clean_after, outer)


def _count_when(node: Any) -> int:
    """Number of ``when`` keys anywhere in a step as written in the YAML."""
    if isinstance(node, dict):
        return sum(
            1 if key == "when" else _count_when(value)
            for key, value in node.items()
        )
    if isinstance(node, list):
        return sum(_count_when(value) for value in node)
    return 0


def argument_uses(
    pipeline: Any, templates: bool = False
) -> dict[str, list[list[Any]]]:
    """Names of the arguments a pipeline uses, with the conditions of each use.

    Args:
        pipeline: Pipeline object
        templates: Also the variables of the templates and of the counts, as
            asked by ``pype run``. They follow the argument they make.

    Returns:
        Dictionary of argument name -> one list of ``when`` for each use, empty
        where it is always used
    """
    uses: dict[str, list[list[Any]]] = {}
    for item in pipeline.pipelineitems:
        for arg, conditions in _walk_arguments(item):
            if isinstance(arg.value, str):
                name = get_arg_from_string(arg.value)["arg"]
                if name:
                    uses.setdefault(name, []).append(conditions)
    if templates:
        made_from = [
            (name, template_variables(spec.get("template", "")))
            for name, spec in (pipeline.info.get("template_paths") or {}).items()
        ]
        for name, variables in made_from:
            for variable in variables:
                uses.setdefault(variable, []).extend(uses.get(name, [[]]))
        for name, counted in template_counts(pipeline.info).items():
            if name in uses:
                uses.setdefault(counted, []).extend(uses[name])
    return uses


def describe_when(when: dict[str, Any]) -> str:
    """A ``when`` as the options to write on the command line."""
    words = []
    for name, wanted in when.items():
        wanted = wanted if isinstance(wanted, list) else [wanted]
        if not all(isinstance(v, bool) for v in wanted):
            words.append("--%s %s" % (name, "/".join(map(str, wanted))))
        elif len(set(wanted)) == 1:
            words.append(("--%s" if wanted[0] else "no --%s") % name)
    return ", ".join(words)


def path_notes(pipeline: Any, templates: bool = False) -> dict[str, str]:
    """Help text for the arguments that are used only with some switches."""
    if not getattr(pipeline, "switches", None):
        return {}
    notes = {}
    for name, uses in argument_uses(pipeline, templates).items():
        if all(uses):
            paths = dict.fromkeys(
                ", ".join(dict.fromkeys(map(describe_when, conditions)))
                for conditions in uses
            )
            notes[name] = " (only with %s)" % " or ".join(paths)
    return notes


def add_switches(pipeline: Any, parser: ArgumentParser) -> None:
    """Add ``info.switches`` to a parser, in their own group."""
    if not getattr(pipeline, "switches", None):
        return
    group = parser.add_argument_group(
        title="Switches", description="Choose what the pipeline runs"
    )
    for name, description in pipeline.switches.items():
        choices = (pipeline.info.get("choices") or {}).get(name)
        if choices is None:
            group.add_argument(
                "--%s" % name, dest=name, help=description, action="store_true"
            )
            continue
        choices = [str(choice) for choice in choices]
        default = (pipeline.info.get("defaults") or {}).get(name)
        description = "%s. Choices: %s" % (description, ", ".join(choices))
        if default is not None:
            description = "%s. Default: %s" % (description, default)
        group.add_argument(
            "--%s" % name,
            dest=name,
            help=description,
            choices=choices,
            default=None if default is None else str(default),
            required=default is None,
        )


def choose_path(
    pipeline: Any,
    build_parser: Callable[[], ArgumentParser],
    argv: list[str],
    templates: bool = False,
) -> None:
    """Read the switches from the command line and keep only their path.

    An argument is required only if something that is switched on uses it, and
    refused if nothing does: a forgotten normal sample, or a forgotten switch,
    stops here and never changes the analysis silently. Does nothing for a
    pipeline without switches.

    Args:
        pipeline: Pipeline object, changed in place
        build_parser: Returns a new parser for the pipeline as it is now
        argv: Command line arguments of the pipeline
        templates: True if the parser asks for the template variables
    """
    if not getattr(pipeline, "switches", None):
        return
    parser = build_parser()
    for action in parser._actions:
        if action.dest not in pipeline.switches:
            action.required = False
    values = vars(parser.parse_args(argv))

    before = argument_uses(pipeline, templates)
    pipeline.switch_off(values)
    off = set(before) - set(argument_uses(pipeline, templates))

    chosen = describe_when({name: values[name] for name in pipeline.switches})
    unused = [
        "--%s" % action.dest
        for action in parser._actions
        if action.dest in off
        and action.dest not in pipeline.switches
        and not is_unset(values[action.dest])
        and str(values[action.dest]) != str(action.default)
    ]
    if unused:
        parser.error("not used with %s: %s" % (chosen, ", ".join(unused)))
    missing = [
        "--%s" % action.dest
        for action in build_parser()._actions
        if action.required and values.get(action.dest) is None
    ]
    if missing:
        parser.error("required with %s: %s" % (chosen, ", ".join(missing)))


def dump_arguments(
    item_arguments: PipelineItemArguments, pipeline_item: Optional[Any] = None
) -> list[Any]:
    """Extract all arguments from pipeline items recursively.

    Args:
        item_arguments: Arguments container to process
        pipeline_item: Optional parent pipeline item for dependency processing

    Returns:
        list of processed arguments

    Raises:
        PipelineError: If argument processing fails
    """
    try:
        arguments = []
        for argument in item_arguments.arguments:
            # Skip composite and batch_list arguments - their internal arguments
            # shouldn't be extracted to pipeline level (they may contain literals
            # or embedded defs, or be None for inline lists)
            if hasattr(argument, "type") and argument.type in (
                "composite_arg",
                "batch_arg",
            ):
                arguments.append(argument)
                if (
                    hasattr(argument, "arguments")
                    and argument.arguments is not None
                ):
                    arguments += dump_arguments(argument.arguments)
                continue

            try:
                arguments += dump_arguments(argument.arguments)
            except AttributeError:
                arguments.append(argument)
            if pipeline_item is not None:
                try:
                    for dep in pipeline_item.deps:
                        arguments += dump_arguments(dep.arguments, dep)
                except AttributeError:
                    pass
        return arguments
    except Exception as e:
        # Catches KeyError, ValueError, TypeError, and other processing errors
        # during argument extraction and normalization
        raise PipelineError(f"Failed to process arguments: {str(e)}") from e


class PipelineItem:
    def __init__(
        self,
        item: dict[str, Any],
        pype_snippets_modules: dict = PYPE_SNIPPETS_MODULES,
    ):
        self.name = item["name"]
        self.step_id = item.get("step_id")  # For DAG execution tracking
        self.arguments = PipelineItemArguments()
        self.batch_id = None
        for argument in item["arguments"]:
            try:
                arg_type = argument["type"]
            except KeyError:
                arg_type = "argv_arg"
            self.arguments.add_argument(argument, arg_type)

        self.type = item["type"]
        # Switch values this step needs, see Pipeline.switch_off
        self.when: Optional[dict[str, Any]] = item.get("when")
        self.jobs = []
        self.requirements = {}
        self.depends_on = item.get("depends_on", [])
        self.final_outputs: list[str] = item.get("final_outputs", [])
        # Paths removed once this step's job completes. Same value syntax as
        # arguments (templates, composite_arg); the key is an internal label.
        self.clean_after: Optional[PipelineItemArguments] = None
        if item.get("clean_after"):
            self.clean_after = PipelineItemArguments()
            for argument in normalize_arguments(
                {"clean_after": item["clean_after"]}
            ):
                self.clean_after.add_argument(
                    argument, argument.get("type", "argv_arg")
                )
        self.snippet: Optional[Snippet] = (
            None  # Flat list of dependency step IDs
        )
        # For pipeline/batch_pipeline items: the sub-pipeline's exposed
        # (step_id -> jobs) and (step_id -> child node) maps, used to resolve
        # dotted dependencies (step.sub_step). None until the item has run.
        self.sub_step_results: Optional[dict[str, Any]] = None
        self.sub_step_children: Optional[dict[str, Any]] = None
        # True when every leaf step of a sub-pipeline has its finals present
        self.sub_finalized: bool = False
        # Opt-in per-iteration dependency alignment: {dep -> batch key or None
        # for positional}. Empty (the default) keeps the legacy fan-in where
        # every iteration waits for every iteration of the producer.
        self.batch_align = _normalize_batch_align(item.get("batch_align"))
        # Per-iteration provenance, populated by batch_exec_unit: a list of
        # (arg_dict, job_ids) for this batch step, and for batch_pipeline the
        # per-iteration (sub_step_results, sub_step_children) nodes. None for
        # non-batch items.
        self.batch_groups: Optional[list[tuple[dict[str, Any], list[Any]]]] = (
            None
        )
        self.batch_sub_nodes: Optional[list[tuple[dict, dict]]] = None
        # Set by Pipeline.submit before run() for aligned deps: {dep -> groups}
        self.aligned_dep_groups: dict[str, Any] = {}

        if self.type == "snippet" or self.type == "batch_snippet":
            # At least print the missing snippet to
            # be fixed within issue #3
            try:
                self.snippet = copy(pype_snippets_modules[self.name])
            except KeyError:
                raise SnippetNotFoundError(self.name)
            self.requirements = self.snippet.requirements()
        # step-level requirements override the snippet ones, key by key
        self.requirements = {
            **self.requirements,
            **item.get("requirements", {}),
        }

        # Support deprecated nested dependencies (for backwards compatibility)
        self.deps = []
        try:
            self.deps = [PipelineItem(x) for x in item["dependencies"]["items"]]
        except KeyError:
            pass

        try:
            self.mute = item["mute"]
            if not self.mute:
                self.mute = False
        except KeyError:
            self.mute = False

    def generate_batch_id(
        self,
    ):
        self.batch_id = generate_uid(10)[-10:]

    def run(
        self,
        argv: list[str],
        queue: str,
        profile: str,
        log: Any,
        jobs: list[Any],
        progress: Optional[Any] = None,
        registry: Optional[PipelineRegistry] = None,
    ) -> Optional[list[Any]]:
        """Run pipeline item (without recursively running dependencies).

        In DAG execution model, dependencies are handled by Pipeline.submit(),
        so this method just executes the current step.

        For backwards compatibility, still supports deprecated nested deps.

        Args:
            argv: Command line arguments
            queue: Queue system to use
            profile: Profile name
            log: Logger instance
            jobs: list of submitted jobs (job IDs of dependencies)
            progress: Optional Progress tracker for resumable execution

        Returns:
            list of job results
        """
        self.jobs: list = []
        item_run: Optional[list[Any]] = None

        # Support deprecated nested dependencies (for backwards compatibility)
        try:
            for dep in self.deps:
                res = dep.run(argv, queue, profile, log, jobs, progress)
                if res:
                    self.jobs += res
        except AttributeError:
            pass

        # jobs parameter contains dependency job IDs from DAG execution
        self.jobs += jobs

        possible_types = (
            "snippet",
            "pipeline",
            "batch_snippet",
            "batch_pipeline",
        )
        if self.type in possible_types:
            if self.type == "snippet":
                item_run = exec_snippet(
                    self, argv, queue, profile, log, progress, registry=registry
                )
            elif self.type == "pipeline":
                item_run = exec_pipeline(
                    self, argv, queue, profile, log, progress, registry=registry
                )
            elif self.type == "batch_snippet":
                item_run = batch_exec_unit(
                    self,
                    argv,
                    queue,
                    profile,
                    log,
                    exec_snippet_unit,
                    progress,
                    registry=registry,
                )
            elif self.type == "batch_pipeline":
                self.batch_id = None
                item_run = batch_exec_unit(
                    self,
                    argv,
                    queue,
                    profile,
                    log,
                    exec_pipeline_unit,
                    progress,
                    registry=registry,
                )
            if self.mute:
                return self.jobs
            return item_run
        raise PipelineItemError(
            f"Item type '{self.type}' is not in the possible types {possible_types}",
            self.name,
            self.type,
        )


class Pipeline:
    def __init__(
        self,
        path: str,
        name: str,
        pype_snippets_module: dict = PYPE_SNIPPETS_MODULES,
        pype_pipelines: Any = PYPE_PIPELINES,
    ):
        self.__path__ = path
        self.__name__ = name
        self.__pipelines__ = pype_pipelines
        self.__results__ = []
        with open(self.__path__, "rb") as file:
            pipeline = yaml.safe_load(file)
            for key in pipeline:
                setattr(self, key, pipeline[key])
        try:
            api_version = self.info["api"]
        except KeyError:
            raise PipelineVersionError(
                "unknown", PIPELINES_API[0], self.__name__
            )
        version_diffs = map(
            compare_version,
            PIPELINES_API,
            [api_version for i in range(len(PIPELINES_API))],
        )
        if all([version_diff != 0 for version_diff in version_diffs]):
            raise PipelineVersionError(
                api_version, PIPELINES_API[0], self.__name__
            )
        try:
            template_counts(self.info)
        except ValueError as e:
            raise PipelineError(str(e), self.__name__) from e
        # Arguments that choose which steps and arguments are part of the run
        self.switches: dict[str, str] = self.info.get("switches") or {}
        # Steps removed by switch_off -> what they depended on
        self.off_steps: dict[str, list[str]] = {}
        self.pipelineitems = []
        self.step_map = {}  # Map of step_id -> PipelineItem for DAG execution

        # Handle both API 2.1.0 (steps with depends_on) and API 2.0.0 (items with nested dependencies)
        if hasattr(self, "steps"):
            # API 2.1.0: Use DAG structure for proper execution ordering
            check_step_keys(self.steps, self.__name__)
            self.items = build_dag_structure(self.steps)
        elif hasattr(self, "items"):
            # API 2.0.0: items are already in the correct nested structure, keep as-is
            pass  # self.items is already set from YAML loading
        else:
            raise PipelineError(
                "Pipeline must have either 'steps' (API 2.1.0) or 'items' (API 2.0.0)",
                self.__name__,
            )

        for x in self.items:
            item = PipelineItem(x, pype_snippets_module)
            self.pipelineitems.append(item)
            # Track by step_id for DAG dependency resolution
            if hasattr(item, "step_id") and item.step_id:
                self.step_map[item.step_id] = item

        if hasattr(self, "steps"):
            self._validate_dependencies()
        self._validate_switches()

    def _validate_switches(self) -> None:
        """Check ``info.switches`` and every ``when``, so a typo stops the load.

        Raises:
            PipelineError: With the step in its context, for the line number
        """

        def fail(message: str, step_id: Any = None, key: Any = None) -> None:
            raise PipelineError(
                message, self.__name__, step_id=step_id, key=key
            )

        if not isinstance(self.switches, dict):
            fail("switches must map each name to its description")
        if self.switches and not hasattr(self, "steps"):
            fail("switches need 'steps' (API 2.1.0)")
        choices = self.info.get("choices") or {}
        defaults = self.info.get("defaults") or {}
        for name, description in self.switches.items():
            if not isinstance(description, str) or not description.strip():
                fail("Switch '%s' needs a description" % name, key=name)
            for section in (
                "arguments",
                "template_arguments",
                "template_paths",
                "nargs",
                "batches",
            ):
                if name in (self.info.get(section) or {}):
                    fail(
                        "Switch '%s' can't be in '%s' too" % (name, section),
                        key=name,
                    )
            if name not in choices:
                continue
            values = choices[name]
            if (
                not isinstance(values, list)
                or not values
                or any(isinstance(v, (bool, type(None))) for v in values)
            ):
                fail(
                    "The choices of switch '%s' must be a list of names, with "
                    "quotes for words like yes, no, on and off" % name,
                    key=name,
                )
            if name in defaults and str(defaults[name]) not in map(str, values):
                fail(
                    "The default of switch '%s' is '%s', not one of its "
                    "choices: %s"
                    % (name, defaults[name], ", ".join(map(str, values))),
                    key=name,
                )

        if not hasattr(self, "steps"):
            return
        for item in self.pipelineitems:
            found = [(item.when, "")] if item.when is not None else []
            for arg, _ in _walk_arguments(item):
                if arg.when is None:
                    continue
                if arg.type == "batch_arg":
                    fail(
                        "Step '%s': 'when' can't be on a whole batch argument "
                        "('%s'), use two steps" % (item.step_id, arg.key),
                        item.step_id,
                        arg.key,
                    )
                found.append((arg.when, " ('%s')" % arg.key))
            for when, where in found:
                where = "Step '%s'%s: " % (item.step_id, where)
                if not isinstance(when, dict) or not when:
                    fail(
                        where + "'when' must map a switch to its value",
                        item.step_id,
                        "when",
                    )
                for name, wanted in when.items():
                    if name not in self.switches:
                        close = get_close_matches(str(name), self.switches, 1)
                        fail(
                            where
                            + "'%s' is not declared in info.switches" % name
                            + (", did you mean '%s'?" % close[0] if close else ""),
                            item.step_id,
                            name,
                        )
                    wanted = wanted if isinstance(wanted, list) else [wanted]
                    if name in choices:
                        allowed = [str(v) for v in choices[name]]
                        wrong = [v for v in wanted if str(v) not in allowed]
                    else:
                        allowed = ["true", "false"]
                        wrong = [v for v in wanted if not isinstance(v, bool)]
                    if wrong or not wanted:
                        fail(
                            where
                            + "switch '%s' can't be '%s', only: %s"
                            % (
                                name,
                                ", ".join(map(str, wrong)),
                                ", ".join(allowed),
                            ),
                            item.step_id,
                            name,
                        )
            if _count_when(self.steps[item.step_id]) != len(found):
                fail(
                    "Step '%s' has a 'when' in a place where it is not read: "
                    "it goes on the step or next to the 'value' of an argument"
                    % item.step_id,
                    item.step_id,
                    "when",
                )

    def switch_off(self, values: dict[str, Any]) -> None:
        """Keep only the steps and arguments of the chosen path.

        What is left is the pipeline as if it was written for these values, so
        nothing after this has to know about ``when``. A step that depended on
        a removed one depends on what that one depended on.

        Args:
            values: Value of each switch
        """
        before = set(argument_uses(self, templates=True))
        before_steps = set(argument_uses(self))

        def inherit(deps: list[str]) -> list[str]:
            kept: list[str] = []
            for dep in deps:
                head = dep.split(".", 1)[0]
                kept += self.off_steps.get(head, [dep])
            return list(dict.fromkeys(kept))

        items = []
        for item in self.pipelineitems:  # dependencies first
            deps = inherit(item.depends_on)
            if not when_matches(item.when, values):
                self.off_steps[item.step_id] = deps
                self.step_map.pop(item.step_id, None)
                continue
            item.depends_on = deps
            # ponytail: the steps inherited from a removed aligned one are not
            # aligned, every iteration waits for all of theirs
            item.batch_align = {
                dep: key
                for dep, key in item.batch_align.items()
                if dep.split(".", 1)[0] not in self.off_steps
            }
            item.arguments.switch_off(values)
            if item.clean_after is not None:
                item.clean_after.switch_off(values)
            items.append(item)
        self.pipelineitems = items

        info = dict(self.info)
        off = before_steps - set(argument_uses(self))
        if "template_paths" in info:
            info["template_paths"] = {
                k: v for k, v in info["template_paths"].items() if k not in off
            }
        self.info = info
        off = before - set(argument_uses(self, templates=True))
        if info.get("template_extra_paths"):
            info["template_extra_paths"] = [
                path
                for path in info["template_extra_paths"]
                if off.isdisjoint(template_variables(path))
            ]
        counts = template_counts(info)
        if off.intersection(counts.values()):
            info["template_arguments"] = {
                k: v
                for k, v in info["template_arguments"].items()
                if counts.get(k) not in off
            }

    def _validate_dependencies(self) -> None:
        """Validate every depends_on entry (API 2.1.0 flat DAG).

        Catches typos and enforces dotted-dependency rules:
        - the top-level (head) step must exist in this pipeline;
        - every segment of a dotted dep but the last must be a
          (batch_)pipeline step, at any depth;
        - each segment must be a step of the pipeline the previous one runs.

        Also enforces the batch_align rules:
        - only a batch step may align its dependencies;
        - every aligned dep must also be listed in depends_on.

        Raises PipelineDependencyError so callers (runtime and the LSP/validator)
        get a single, located error.
        """
        types = {sid: self.steps[sid].get("type") for sid in self.steps}
        for step_id in self.steps:
            if self.steps[step_id].get("clean_after") and types[step_id] != (
                "snippet"
            ):
                raise PipelineDependencyError(
                    step_id,
                    "clean_after",
                    "clean_after is only valid on a snippet, not a %s"
                    % types[step_id],
                    self.__name__,
                )
            if self.steps[step_id].get("final_outputs") and types[
                step_id
            ] in ("pipeline", "batch_pipeline"):
                raise PipelineDependencyError(
                    step_id,
                    "final_outputs",
                    "final_outputs is only valid on a snippet or "
                    "batch_snippet, not a %s: declare it on the steps of the "
                    "pipeline it runs" % types[step_id],
                    self.__name__,
                )
            align = _normalize_batch_align(
                self.steps[step_id].get("batch_align")
            )
            if align and types[step_id] not in (
                "batch_snippet",
                "batch_pipeline",
            ):
                raise PipelineDependencyError(
                    step_id,
                    sorted(align)[0],
                    "batch_align is only valid on a batch_snippet or "
                    "batch_pipeline, not a %s" % types[step_id],
                    self.__name__,
                )
            for dep in align:
                if dep not in self.steps[step_id].get("depends_on", []):
                    raise PipelineDependencyError(
                        step_id,
                        dep,
                        "listed in batch_align but not in depends_on",
                        self.__name__,
                    )
            for dep in self.steps[step_id].get("depends_on", []):
                segments = dep.split(".")
                head = segments[0]
                if head not in self.steps:
                    raise PipelineDependencyError(
                        step_id, dep, f"unknown step '{head}'", self.__name__
                    )
                if dep in align and types[head] not in (
                    "batch_snippet",
                    "batch_pipeline",
                ):
                    raise PipelineDependencyError(
                        step_id,
                        dep,
                        f"cannot batch_align on '{head}': it is a "
                        f"{types[head]}, not a batch step",
                        self.__name__,
                    )
                parent, level_steps = head, self.steps
                for segment in segments[1:]:
                    parent_type = level_steps[parent].get("type")
                    if parent_type not in ("pipeline", "batch_pipeline"):
                        raise PipelineDependencyError(
                            step_id,
                            dep,
                            f"'{parent}' is a {parent_type}, not a pipeline — "
                            "cannot reference a sub-step",
                            self.__name__,
                        )
                    sub_name = level_steps[parent]["name"]
                    try:
                        level_steps = _subpipeline_steps(
                            sub_name, self.__pipelines__
                        )
                    except PipelineError:
                        raise PipelineDependencyError(
                            step_id,
                            dep,
                            f"sub-pipeline '{sub_name}' could not be resolved",
                            self.__name__,
                        )
                    if segment not in level_steps:
                        raise PipelineDependencyError(
                            step_id,
                            dep,
                            f"'{segment}' is not a step of pipeline '{parent}'",
                            self.__name__,
                        )
                    parent = segment

    def _prune_upstream_jobs(
        self,
        finalized_step_id: str,
        step_to_downstream: dict[str, list[str]],
        step_results: dict[str, Any],
        registry: PipelineRegistry,
        log: Any,
    ) -> None:
        """Mark the jobs upstream of a finalized step as candidates to prune.

        Walks backward through the pipeline items. A step is prunable when:
        - ALL its downstream steps are already prunable, AND EITHER
          - it has no final_outputs (it only existed to feed downstream), OR
          - all its declared final outputs are present on disk (already done).

        Steps whose finals are missing are never pruned — they still need to run.
        The jobs are only marked here: a step can hold a job that others need
        too (a shared job, or the upstream job a skipped step hands on), and
        those others may not be submitted yet.
        """

        # Collect all steps reachable backward from finalized_step_id
        step_to_upstream = {
            item.step_id: [d.split(".", 1)[0] for d in item.depends_on]
            for item in self.pipelineitems
            if item.step_id
        }
        reachable: set = set()
        queue_bfs = list(step_to_upstream.get(finalized_step_id, []))
        while queue_bfs:
            sid = queue_bfs.pop(0)
            if sid in reachable:
                continue
            reachable.add(sid)
            queue_bfs.extend(step_to_upstream.get(sid, []))

        if not reachable:
            return

        # Single reverse-topological pass (pipelineitems is deps-first; reversed = deps-last)
        prunable: set = {finalized_step_id}
        for item in reversed(self.pipelineitems):
            sid = item.step_id
            if not sid or sid not in reachable or sid in prunable:
                continue
            downstream = step_to_downstream.get(sid, [])
            if not all(d in prunable for d in downstream):
                continue
            # finals missing: the step must run, stop propagation
            if not registry.misses_finals(registry.qualified(sid)):
                prunable.add(sid)

        prunable.discard(finalized_step_id)
        if not prunable:
            return

        for sid in prunable:
            run_ids = step_results.get(sid)
            if not run_ids or not isinstance(run_ids, list):
                continue
            log.log.info(
                "Step '%s' is not needed: downstream finals present" % sid
            )
            registry.prunable_jobs.update(run_ids)

    @staticmethod
    def _prune_orphan_jobs(
        registry: PipelineRegistry, runtime_file: str, log: Any
    ) -> None:
        """Remove the jobs that pruning made unnecessary from the runtime file.

        Nothing runs before the pipeline is fully assembled, so a pruned job
        is dropped, not left behind as cancelled. A pending job is pruned when
        it owns no final output, all its dependents are pruned, and it either
        has dependents or was marked by ``_prune_upstream_jobs``. This
        works on the job graph, not on the step tree, so it reaches feeders
        declared outside the sub-pipeline that holds the finals, and it keeps
        a marked job that something else still needs. Unmarked jobs without
        dependents (qc, reports) are never touched. Then the pruned jobs are
        deleted and no remaining job keeps them as a dependency.
        """
        final_run_ids = set()
        for row in registry.manifest:
            if row.get("final", "").lower() != "true":
                continue
            h = registry.jobs_by_path.get(row.get("path", ""))
            if h and registry.jobs_by_hash.get(h):
                final_run_ids.add(registry.jobs_by_hash[h])

        rt = Runtime(runtime_file)
        jobs = rt.job_entries()
        dependents: dict[str, list[str]] = {}
        for run_id, job in jobs.items():
            for dep in job.get("dependencies") or []:
                dependents.setdefault(dep, []).append(run_id)

        candidates = registry.prunable_jobs.union(dependents)
        pruned: set = set()
        changed = True
        while changed:
            changed = False
            for run_id in candidates - pruned - final_run_ids:
                status = jobs.get(run_id, {}).get("status")
                if status == JobStatus.PENDING.value and pruned.issuperset(
                    dependents.get(run_id, [])
                ):
                    pruned.add(run_id)
                    changed = True
        if not pruned:
            return

        def drop(data):
            for run_id in pruned:
                data.pop(run_id, None)
            for job in data.values():
                if isinstance(job, dict) and job.get("dependencies"):
                    job["dependencies"] = [
                        d for d in job["dependencies"] if d not in pruned
                    ]

        rt.apply(drop)
        rt.flush()
        for h, run_id in registry.jobs_by_hash.items():
            if run_id in pruned:
                registry.jobs_by_hash[h] = None
        for run_id in sorted(pruned):
            log.log.info(
                "Pruned job %s (%s) removed from the runtime file"
                % (run_id[:8], jobs[run_id].get("name", ""))
            )

    def submit(
        self,
        parser: ArgumentParser,
        argv: list[str],
        queue: str,
        profile: str,
        log: Any,
        progress: Optional[Any] = None,
        jobs: Optional[list[Any]] = None,
        registry: Optional[PipelineRegistry] = None,
    ):
        """Submit pipeline for execution using DAG-based dependency ordering.

        Args:
            parser: Argument parser
            argv: Command line arguments
            queue: Queue system to use
            profile: Profile name
            log: Logger instance
            progress: Optional Progress tracker for resumable execution
            jobs: Optional list of jobs
            registry: Optional PipelineRegistry from parent pipeline (sub-pipeline calls only)
        """
        if jobs is None:
            jobs = []

        choose_path(
            self,
            lambda: pipeline_argparse_ui(
                self, ArgumentParser(prog="pype").add_subparsers(), log
            ),
            argv,
        )
        for step_id in self.off_steps:
            log.log.info("Step '%s' is switched off" % step_id)

        log.log.info("Prepare argument parser for pipeline")
        parse_snippets = pipeline_argparse_ui(self, parser, log)
        log.log.info("Parse arguments %s" % ", ".join(str(a) for a in argv))
        args = parse_snippets.parse_args(argv)
        args = vars(args)
        log.log.info("Run all snippets with arguments %s" % args)

        # Root call creates the registry; sub-pipeline calls receive it from parent
        is_root = registry is None
        if is_root:
            registry = PipelineRegistry()

        # DAG-based execution: execute items in order with proper dependency tracking
        step_results = {}  # Map of step_id -> job_ids
        # Map of step_id -> (sub_results, sub_children) for pipeline items,
        # used to resolve dotted dependencies (step.sub_step).
        step_children: dict[str, Any] = {}
        # Pre-compute which step_ids are depended on by others; only leaf steps emit
        # results. Dotted deps are normalized to their top-level (head) step.
        depended_step_ids = {
            dep.split(".", 1)[0]
            for item in self.pipelineitems
            for dep in getattr(item, "depends_on", [])
        }
        # Map step_id -> downstream step_ids (used for upstream pruning)
        step_to_downstream: dict[str, list[str]] = {}
        for _item in self.pipelineitems:
            for _dep in getattr(_item, "depends_on", []):
                step_to_downstream.setdefault(_dep.split(".", 1)[0], []).append(
                    _item.step_id
                )
        runtime_file = PipelineLogDir(log.__path__).runtime_yaml

        for item in self.pipelineitems:
            # Collect job IDs from dependencies. A dep may be a bare step id
            # (whole sub-pipeline) or a dotted step.sub_step reference.
            dep_jobs = []
            if hasattr(item, "depends_on") and item.depends_on:
                for dep_step_id in item.depends_on:
                    if dep_step_id in item.batch_align:
                        # Aligned: hand the producer's per-iteration groups to
                        # the item; batch_exec_unit picks the matching ones.
                        groups = _resolve_dep_groups(dep_step_id, self.step_map)
                        if groups is None:
                            raise PipelineDependencyError(
                                item.step_id,
                                dep_step_id,
                                "batch_align requires a batch step, but "
                                "'%s' produced no iterations"
                                % dep_step_id.split(".", 1)[0],
                                self.__name__,
                            )
                        item.aligned_dep_groups[dep_step_id] = groups
                        continue
                    dep_jobs.extend(
                        _resolve_dep(dep_step_id, step_results, step_children)
                    )
                # Drop duplicates (e.g. a bare dep plus a dotted dep it subsumes)
                # while preserving order.
                dep_jobs = list(dict.fromkeys(dep_jobs))
            else:
                # If this item has no internal dependencies (root item in this pipeline),
                # inherit external dependencies from parent pipeline (if nested)
                if jobs:
                    if isinstance(jobs, list):
                        dep_jobs.extend(jobs)
                    else:
                        dep_jobs.append(jobs)

            # Execute step with dependency job IDs
            results = item.run(
                args, queue, profile, log, dep_jobs, progress, registry=registry
            )

            # Capture the sub-pipeline's exposed step map so downstream steps can
            # resolve dotted deps (step.sub_step) against it.
            if item.step_id and item.sub_step_results is not None:
                step_children[item.step_id] = (
                    item.sub_step_results,
                    item.sub_step_children or {},
                )

            # Promote a step to "finalised" only when every one of its
            # iterations had its finals present. A batch step that is only
            # partly done still needs its feeders: promoting on the first
            # finished iteration cancels the alignment for samples that were
            # never started, which no restart can recover from.
            if item.step_id:
                qualified = registry.qualified(item.step_id)
                done = registry.finalized_iterations.get(qualified, 0)
                # batch_groups has one entry per iteration, including the
                # skipped ones; a non-batch step is a single iteration.
                total = (
                    len(item.batch_groups)
                    if item.batch_groups is not None
                    else 1
                )
                if (done and done == total) or item.sub_finalized:
                    # a sub-pipeline counts as finalized when all its leaf
                    # steps are: nothing downstream has to wait for it
                    registry.finalized_steps.add(qualified)
                elif done:
                    log.log.info(
                        "Step %s: %d of %d iterations complete, keeping "
                        "upstream jobs for the rest" % (qualified, done, total)
                    )

            # Track results for this step.
            if hasattr(item, "step_id") and item.step_id:
                if registry.qualified(item.step_id) in registry.finalized_steps:
                    # Finals present: prune upstream pending jobs and cut dep chain so
                    # downstream steps don't wait for work that no longer needs doing.
                    self._prune_upstream_jobs(
                        item.step_id,
                        step_to_downstream,
                        step_results,
                        registry,
                        log,
                    )
                    step_results[item.step_id] = []
                else:
                    # Normal: propagate dep_jobs when step was skipped (files exist)
                    step_results[item.step_id] = (
                        results if results else dep_jobs
                    )

            # Only accumulate results for leaf steps (not depended on by any other step)
            if not item.step_id or item.step_id not in depended_step_ids:
                self.__results__ += results if results else []

        # A parent can depend on a step that is switched off: it waits for what
        # that step depended on.
        for step_id, deps in self.off_steps.items():
            inherited: list[Any] = []
            for dep in deps:
                inherited += _resolve_dep(dep, step_results, step_children)
            if not deps:
                inherited = list(jobs) if isinstance(jobs, list) else [jobs]
            step_results[step_id] = list(dict.fromkeys(inherited))
            step_children[step_id] = ({OFF_STEP: step_results[step_id]}, {})

        # Expose this pipeline's step maps so a parent pipeline can resolve dotted
        # dependencies that reference our steps.
        self.__step_results__ = step_results
        self.__step_children__ = step_children

        if is_root:
            self._prune_orphan_jobs(registry, runtime_file, log)
            manifest_path = PipelineLogDir(log.__path__).pipeline_outputs_tsv
            registry.write_tsv(manifest_path)
            log.log.info("Pipeline manifest written to %s" % manifest_path)


def pipeline_argparse_ui(
    pipeline: Pipeline, parser: ArgumentParser, log: Any
) -> ArgumentParser:
    parse_snippets = parser.add_parser(
        pipeline.__name__,
        help=pipeline.info["description"],
        add_help=False,
        formatter_class=RawTextHelpFormatter,
    )
    add_switches(pipeline, parse_snippets)
    notes = path_notes(pipeline)
    log.log.info("Retrieve all arguments required in the pipeline snippets")
    arguments = []
    arguments_items = []
    arguments_values = []
    parser_batch = None
    parser_opt = None
    for item in pipeline.pipelineitems:
        arguments_items += step_arguments(item)
    for arg in arguments_items:
        # Skip composite arguments (they have value=None and shouldn't be counted as pipeline args)
        if hasattr(arg, "type") and arg.type == "composite_arg":
            continue
        if arg.value not in arguments_values:
            arguments_values.append(arg.value)
            arguments.append(arg)
    log.log.info(
        (
            "Use unique tags %s with specified type to the pipeline argument parser"
        )
        % ", ".join([str(a.value) for a in arguments])
    )
    parser_req = parse_snippets.add_argument_group(
        title="Required", description="Required pipeline arguments"
    )
    try:
        batch_args = len(pipeline.info["batches"].keys())
        if batch_args >= 1:
            parser_batch = parse_snippets.add_argument_group(
                title="Batches",
                description=("Arguments requiring a batch file"),
            )
    except KeyError:
        pass
    try:
        default_args = len(pipeline.info["defaults"].keys())
        if default_args >= 1:
            parser_opt = parse_snippets.add_argument_group(
                title="Optional", description=("Optional pipeline arguments")
            )
    except KeyError:
        pass

    for arg_obj in arguments:
        arg = arg_obj.value
        if not isinstance(arg, str):
            continue
        # DEPRECATED: arg_obj.nargs from step-level definitions
        # This is kept for backward compatibility but will be phased out.
        # Use pipeline.info["nargs"][arg] instead (see below).
        nargs_deprecated = arg_obj.nargs
        arg_str_dict = get_arg_from_string(arg)
        arg = arg_str_dict["arg"]
        arg_type = arg_str_dict["arg_type"]
        if arg is not None and arg not in getattr(pipeline, "switches", {}):
            try:
                description = "%s, type: %s" % (
                    pipeline.info["arguments"][arg],
                    arg_type,
                )
            except KeyError:
                description = "%s, type: %s" % (arg, arg_type)
            description += notes.get(arg, "")
            try:
                default_val = pipeline.info["defaults"][arg]
                description = "%s. Default: %s" % (description, default_val)
            except KeyError:
                default_val = None
            try:
                batch_description = pipeline.info["batches"][arg]
                description = compose_batch_description(
                    batch_description, description
                )
            except KeyError:
                batch_description = False

            # Get nargs from normalized info section (preferred) or fall back to deprecated step-level
            try:
                nargs = pipeline.info["nargs"][arg]
            except KeyError:
                # Fall back to deprecated step-level nargs for backward compatibility
                nargs = nargs_deprecated

            # Get choices from normalized info section
            try:
                choices = pipeline.info["choices"][arg]
                if arg_type is not None:
                    # Cast choices through the same type as the argument,
                    # so e.g. type: int compares the parsed int against
                    # int choices instead of the raw (often string) YAML
                    # values.
                    cast_fn = locate(arg_type)
                    choices = [cast_fn(choice) for choice in choices]
                description = "%s. Choices: %s" % (
                    description,
                    ", ".join(map(str, choices)),
                )
            except KeyError:
                choices = None

            if arg_obj.action in ["store_true", "store_false"]:
                parser_req.add_argument(
                    "--%s" % arg,
                    dest=arg,
                    help=description,
                    action=arg_obj.action,
                )
            elif default_val is None:
                if not batch_description:
                    parser_req.add_argument(
                        "--%s" % arg,
                        dest=arg,
                        help=description,
                        type=locate(arg_type),
                        nargs=nargs,
                        choices=choices,
                        action=arg_obj.action,
                        required=True,
                    )
                else:
                    parser_batch.add_argument(
                        "--%s" % arg,
                        dest=arg,
                        help=description,
                        type=locate(arg_type),
                        nargs=nargs,
                        required=True,
                    )
            else:
                parser_opt.add_argument(
                    "--%s" % arg,
                    dest=arg,
                    help=description,
                    type=locate(arg_type),
                    nargs=nargs,
                    choices=choices,
                    action=arg_obj.action,
                    default=default_val,
                )
    return parse_snippets


def flat_list(S: list[Any]) -> list[Any]:
    """Flatten a nested list structure into a single-level list.

    Recursively flattens lists that may contain nested lists, returning
    a single flat list containing all non-list elements.

    Args:
        S: A list that may contain nested lists and other elements.

    Returns:
        A flattened list with all nested lists expanded into a single level.

    Example:
        >>> flat_list([[1, 2], 3, [4, [5, 6]]])
        [1, 2, 3, 4, 5, 6]
    """
    if S == []:
        return S
    if isinstance(S[0], list):
        return flat_list(S[0]) + flat_list(S[1:])
    return S[:1] + flat_list(S[1:])


def arg_dict_to_str(arg_dict: dict[str, Any], arg_str: list[str]) -> list[str]:
    """Convert an argument dictionary to command-line argument list.

    Transforms a dictionary of arguments into a flat list suitable for shell
    command execution. Handles various argument types including booleans,
    strings, numbers, and lists. Boolean values are handled specially:
    - False values are skipped entirely
    - True values are added as flags (key only, no value)
    - Other values are added as key-value pairs

    Args:
        arg_dict: Dictionary where keys are argument names (e.g., '-o', '--param')
            and values can be strings, numbers, booleans, or lists.
        arg_str: Existing argument list to append to (typically starts as []).

    Returns:
        The modified arg_str list with all arguments appended.

    Example:
        >>> arg_dict = {'-o': 'output.txt', '-v': True, '--skip': False}
        >>> arg_dict_to_str(arg_dict, [])
        ['-o', 'output.txt', '-v']
    """
    # FIXME: This eems to breaks volume bindings by creating a quoted string with multiple
    # arguments, they are not recognized as different object to bind separately.
    # however commenting this out doesn't seems to fix it without undesired side effect.
    # for key in arg_dict:
    #     if isinstance(arg_dict[key], list):
    #         # Only join if all items are strings/numbers (not dicts/composite args)
    #         if all(isinstance(item, (str, int, float)) for item in arg_dict[key]):
    #             arg_dict[key] = " ".join(str(item) for item in arg_dict[key])
    #         # Otherwise keep as list (for composite arguments or other complex types)
    for key in arg_dict:
        if arg_dict[key] is not False:
            arg_str.append(key)
            if arg_dict[key] is not True:
                # Handle both string values and lists (for repeated args)
                if isinstance(arg_dict[key], list):
                    arg_str.extend(str(v) for v in flat_list(arg_dict[key]))
                else:
                    arg_str.append(str(arg_dict[key]))
    return arg_str


def exec_snippet_unit(
    item: PipelineItem,
    arg_dict: dict[str, Any],
    queue: str,
    profile: str,
    log: Any,
    progress: Optional[Any] = None,
    registry: Optional[PipelineRegistry] = None,
) -> list[Any]:
    """Execute a single snippet with two-layer skip strategy.

    Two-layer skip strategy:
    1. Layer 1 (Progress): Check if snippet completed in previous run
    2. Layer 2 (Files): Check if result files exist

    Args:
        item: Pipeline item to execute
        arg_dict: Argument dictionary
        queue: Queue system
        profile: Profile name
        log: Logger instance
        progress: Optional Progress tracker

    Returns:
        list of job results
    """
    arg_str = []
    results = None

    if not isinstance(arg_dict, dict):
        raise ArgumentError(
            f"Argument must be a dictionary, got {type(arg_dict).__name__}",
            argument="arg_dict",
        )

    arg_str = arg_dict_to_str(arg_dict, arg_str)
    log.log.info(
        "Snippet %s relevant item.arguments: %s" % (item.name, arg_dict)
    )
    snippet = copy(item.snippet)
    friendly_name = snippet.friendly_name(arg_dict)

    # Generate unique job ID for this snippet execution
    # job_id = "%s_%s" % (item.name, generate_uid(10)[-10:])

    results_dict: dict[str, Any] = {}
    try:
        results_dict = snippet.results(arg_dict)
        results = flat_list(list(results_dict.values()))
        log.log.info(
            "Results file(s) for snippet %s: %s"
            % (item.name, ", ".join(results))
        )
    except AttributeError:
        results = []

    # Deduplication and manifest registration
    if registry is not None and results_dict:
        h = _results_hash(item.name, results_dict)
        # Qualified so nested steps stay distinguishable in the manifest.
        step_name = (
            registry.qualified(item.step_id) if item.step_id else item.name
        )
        # Flatten list-valued results (e.g. scattered interval lists) to individual paths
        flat_results = [
            (key, str(p))
            for key, value in results_dict.items()
            for p in (flat_list(value) if isinstance(value, list) else [value])
        ]
        if h in registry.jobs_by_hash:
            # Identical snippet+outputs already scheduled: reuse the existing job.
            # Still record manifest rows so every step appears in the TSV.
            existing_run_id = registry.jobs_by_hash[h]
            for key, path in flat_results:
                registry.manifest.append(
                    {
                        "snippet_name": item.name,
                        "step_name": step_name,
                        "result_key": key,
                        "path": path,
                        "final": str(key in item.final_outputs).lower(),
                    }
                )
            log.log.info(
                "Dedup: snippet %s outputs already scheduled, reusing job %s"
                % (item.name, existing_run_id)
            )
            if existing_run_id and item.jobs:
                # The shared job is still pending in the runtime file: widen
                # its dependencies so it runs once, after every consumer's
                # upstream is done.
                rt = Runtime(PipelineLogDir(log.__path__).runtime_yaml)
                deps = rt.read()[existing_run_id].get("dependencies") or []
                merged = list(dict.fromkeys(deps + list(item.jobs)))
                rt.update(
                    existing_run_id,
                    dependencies=[j for j in merged if j != existing_run_id],
                )
                rt.flush()
            return [existing_run_id] if existing_run_id else []
        # Conflict check: different snippet claiming same path
        for key, path in flat_results:
            existing_h = registry.jobs_by_path.get(path)
            if existing_h and existing_h != h:
                raise PipelineError(
                    f"Output path conflict: {item.name} result '{key}' -> {path} "
                    f"already claimed by a different snippet"
                )
        # Register paths and add manifest rows
        registry.jobs_by_hash[h] = None  # placeholder; updated after submission
        for key, path in flat_results:
            registry.jobs_by_path[path] = h
            registry.manifest.append(
                {
                    "snippet_name": item.name,
                    "step_name": step_name,
                    "result_key": key,
                    "path": path,
                    "final": str(key in item.final_outputs).lower(),
                }
            )

    # NOTE: Progress tracking is deprecated and no longer supported
    # Job resumption and state tracking is now handled by queue modules via pipeline_runtime.yaml
    # The progress parameter is kept for backwards compatibility but not used

    # LAYER 2a: Check if all declared final outputs exist.
    # When finals are present, the step is treated as permanently complete even if non-final
    # (temporary) outputs were cleaned up.  Records step_id in registry.finalized_steps so
    # Pipeline.submit() can prune upstream pending jobs from the YAML.
    storage = _resolve_backend(log)
    if (
        registry is not None
        and item.step_id
        and item.final_outputs
        and results_dict
    ):
        # A key the snippet never returns can never be satisfied, so the step
        # is not complete. Skipping such keys instead would silently weaken the
        # condition to whichever keys happen to be spelled correctly.
        unknown_finals = [
            k for k in item.final_outputs if k not in results_dict
        ]
        final_paths_flat = [
            str(p)
            for k in item.final_outputs
            if k in results_dict
            for p in (
                flat_list(results_dict[k])
                if isinstance(results_dict[k], list)
                else [results_dict[k]]
            )
        ]
        if unknown_finals:
            log.log.warning(
                "Step %s declares final_outputs %s which snippet %s does not "
                "return (it returns %s): not treating the step as complete"
                % (
                    item.step_id,
                    ", ".join(sorted(unknown_finals)),
                    item.name,
                    ", ".join(sorted(results_dict)),
                )
            )
        if (
            not unknown_finals
            and final_paths_flat
            and all(
                size is not None
                for size in storage.check_outputs(final_paths_flat).values()
            )
        ):
            qualified = registry.qualified(item.step_id)
            registry.finalized_iterations[qualified] = (
                registry.finalized_iterations.get(qualified, 0) + 1
            )
            log.log.info(
                "Final outputs present for snippet %s: skipping this iteration"
                % item.name
            )
            return []
        registry.missing_finals.add(registry.qualified(item.step_id))

    # LAYER 2b: Check if all result files exist (standard skip)
    files_exist = bool(results) and all(
        size is not None
        for size in storage.check_outputs(list(results)).values()
    )
    if files_exist:
        log.log.info(
            ("Found results file(s) %s: skipping execution of snippet %s")
            % (", ".join(results), item.name)
        )
        return []

    # Neither layer says skip - execute the snippet
    log.log.info("Submit Snippet %s with queue : %s" % (item.name, queue))
    queue_name = "%s_%s_%s" % (generate_uid(), friendly_name, queue)
    log.add_log(queue_name)
    queuelog = log.programs_logs[queue_name]
    log.log.info(
        ("Add log information for snippets %s (for results %s) to folder %s")
        % (item.name, ", ".join(results), queuelog.__path__)
    )
    queuelog.log.info("Execute snippet %s with queue %s" % (item.name, queue))
    queue_exec = get_module_method(PYPE_QUEUES, queue, "register")
    if item.jobs:
        log.log.info(
            "Snippets %s on queue %s depends on jobs: %s"
            % (item.name, queue, ", ".join(map(str, item.jobs)))
        )
    try:
        res_queue = queue_exec(
            item.name
            + " "
            + " ".join(shlex.quote(str(arg)) for arg in arg_str),
            friendly_name,
            item.requirements,
            item.jobs,
            queuelog,
            profile,
            batch_id=item.batch_id,
        )
    except TypeError as e:
        if "batch_id" in str(e):
            # Old queue module without batch_id support
            log.log.warning(
                f"Queue module doesn't support batch_id, retrying without it"
            )
            res_queue = queue_exec(
                item.name
                + " "
                + " ".join(shlex.quote(str(arg)) for arg in arg_str),
                friendly_name,
                item.requirements,
                item.jobs,
                queuelog,
                profile,
            )
        else:
            raise
    log.log.info("Snippets %s returned %s" % (item.name, res_queue))

    # Update hash placeholder with the actual run_id
    if registry is not None and results_dict:
        h = _results_hash(item.name, results_dict)
        registry.jobs_by_hash[h] = res_queue

    return [res_queue]


def exec_pipeline_unit(
    item: PipelineItem,
    arg_dict: dict[str, Any],
    queue: str,
    profile: str,
    log: Any,
    progress: Optional[Any] = None,
    registry: Optional[PipelineRegistry] = None,
) -> list[Any]:
    """Execute sub-pipeline unit.

    Args:
        item: Pipeline item
        arg_dict: Argument dictionary
        queue: Queue system
        profile: Profile name
        log: Logger
        progress: Optional Progress tracker
        registry: Optional PipelineRegistry shared with parent pipeline

    Returns:
        list of pipeline results
    """
    parser = ArgumentParser(prog="pype", description="exec_pipeline")
    subparsers = parser.add_subparsers(dest="modules")
    this_pipeline = get_pipelines(subparsers, {})[item.name]
    arg_str = []

    if not isinstance(arg_dict, dict):
        raise ArgumentError(
            f"Argument must be a dictionary, got {type(arg_dict).__name__}",
            argument="arg_dict",
        )

    arg_str = arg_dict_to_str(arg_dict, arg_str)
    # may as well try to change pype.utils.arguments.Argument.to_argv
    # return in case of store_true/false
    log.log.info(
        "Pipeline %s relevant item.arguments: %s" % (item.name, arg_dict)
    )
    # Qualify every step the sub-pipeline registers with this step's id, so its
    # step ids cannot collide with the caller's in the shared registry.
    if registry is not None and item.step_id:
        registry.step_path.append(item.step_id)
    try:
        this_pipeline.submit(
            subparsers,
            arg_str,
            queue,
            profile,
            log,
            progress,
            item.jobs,
            registry=registry,
        )
        if registry is not None:
            depended = {
                dep.split(".", 1)[0]
                for sub in this_pipeline.pipelineitems
                for dep in getattr(sub, "depends_on", [])
            }
            leaves = [
                sub.step_id
                for sub in this_pipeline.pipelineitems
                if sub.step_id and sub.step_id not in depended
            ]
            item.sub_finalized = bool(leaves) and all(
                registry.qualified(leaf) in registry.finalized_steps
                for leaf in leaves
            ) and not registry.misses_finals(".".join(registry.step_path))
    finally:
        if registry is not None and item.step_id:
            registry.step_path.pop()
    # Expose the sub-pipeline's per-step jobs so the parent can resolve dotted
    # dependencies (step.sub_step) against this run.
    item.sub_step_results = getattr(this_pipeline, "__step_results__", {})
    item.sub_step_children = getattr(this_pipeline, "__step_children__", {})
    return this_pipeline.__results__


def exec_snippet(
    item: PipelineItem,
    argv: list[str],
    queue: str,
    profile: str,
    log: Any,
    progress: Optional[Any] = None,
    registry: Optional[PipelineRegistry] = None,
) -> list[Any]:
    """Execute snippet with Progress tracking.

    Args:
        item: Pipeline item
        argv: Arguments
        queue: Queue system
        profile: Profile name
        log: Logger
        progress: Optional Progress tracker
        registry: Optional PipelineRegistry for dedup and manifest tracking

    Returns:
        list of job results
    """
    arg_dict = resolve_item_arguments(item, argv)
    results = exec_snippet_unit(
        item, arg_dict, queue, profile, log, progress, registry=registry
    )
    if item.clean_after and results:
        # The queue removes these once the job completes (BaseQueue).
        cleaned = item.clean_after.to_dict(argv).get("clean_after", [])
        if not isinstance(cleaned, list):
            cleaned = [cleaned]
        paths = [str(p) for p in flat_list(cleaned)]
        rt = Runtime(PipelineLogDir(log.__path__).runtime_yaml)
        for run_id in results:
            rt.update(run_id, clean_after=paths)
        rt.flush()
    return results


def exec_pipeline(
    item: PipelineItem,
    argv: list[str],
    queue: str,
    profile: str,
    log: Any,
    progress: Optional[Any] = None,
    registry: Optional[PipelineRegistry] = None,
) -> list[Any]:
    """Execute sub-pipeline with Progress tracking.

    Args:
        item: Pipeline item
        argv: Arguments
        queue: Queue system
        profile: Profile name
        log: Logger
        progress: Optional Progress tracker
        registry: Optional PipelineRegistry shared with parent pipeline

    Returns:
        list of pipeline results
    """
    arg_dict = resolve_item_arguments(item, argv)
    results = exec_pipeline_unit(
        item, arg_dict, queue, profile, log, progress, registry=registry
    )
    return results


def _batch_key_prefix(arg_dict: dict[str, Any], key: str) -> Optional[str]:
    """Find the flag in ``arg_dict`` that carries batch_align key ``key``.

    batch_align keys are written without dashes; a batch may declare either
    short ('-i') or long ('--sample_name') flags, so try both.
    """
    for prefix in ("--%s" % key, "-%s" % key, key):
        if prefix in arg_dict:
            return prefix
    return None


def _aligned_jobs(
    item: PipelineItem,
    arg_dict: dict[str, Any],
    index: int,
    total: int,
) -> list[Any]:
    """Return the dependency jobs for one iteration of an aligned batch step.

    ``item.aligned_dep_groups`` was populated by Pipeline.submit with the
    producer's per-iteration groups; matching happens here because it needs
    this iteration's own resolved arguments.

    Raises:
        PipelineItemError: if a positional alignment has mismatched lengths, or
            a keyed alignment finds no producer iteration for this key value.
    """
    jobs: list[Any] = []
    for dep, groups in getattr(item, "aligned_dep_groups", {}).items():
        key = item.batch_align[dep]
        if key is None:
            if len(groups) != total:
                raise PipelineItemError(
                    "batch_align on '%s' is positional but '%s' has %d "
                    "iterations against this step's %d — align on a batch key "
                    "instead" % (dep, dep, len(groups), total),
                    item.name,
                    item.type,
                )
            jobs += groups[index][1]
            continue
        prefix = _batch_key_prefix(arg_dict, key)
        if prefix is None:
            raise PipelineItemError(
                "batch_align key '%s' for dependency '%s' is not a batch "
                "argument of this step" % (key, dep),
                item.name,
                item.type,
            )
        value = arg_dict[prefix]
        matched = []
        for group_argv, group_jobs in groups:
            group_prefix = _batch_key_prefix(group_argv, key)
            if group_prefix is not None and group_argv[group_prefix] == value:
                matched.append((group_argv, group_jobs))
        if not matched:
            raise PipelineItemError(
                "batch_align on '%s' found no iteration with %s '%s'"
                % (dep, prefix, value),
                item.name,
                item.type,
            )
        for _, group_jobs in matched:
            jobs += group_jobs
    # Drop duplicates while preserving order (a dep may be listed twice)
    return list(dict.fromkeys(jobs))


def batch_exec_unit(
    item: PipelineItem,
    argv: list[str],
    queue: str,
    profile: str,
    log: Any,
    exec_unit: Any,
    progress: Optional[Any] = None,
    registry: Optional[PipelineRegistry] = None,
) -> list[Any]:
    """Execute batch unit.

    Args:
        item: Pipeline item
        argv: Arguments
        queue: Queue system
        profile: Profile name
        log: Logger
        exec_unit: Execution function
        progress: Optional Progress tracker
        registry: Optional PipelineRegistry for dedup and manifest tracking

    Returns:
        list of results
    """
    results = []
    arg_dict = resolve_item_arguments(item, argv)
    item.generate_batch_id()
    # For batch_pipeline, each iteration runs a fresh sub-pipeline and overwrites
    # item.sub_step_* — merge them so a dotted dep (batch_step.sub_step) collects
    # that sub-step's jobs across every iteration. batch_snippet never sets these.
    merged: Any = ({}, {})
    saw_sub_steps = False
    # Per-iteration provenance, so a downstream batch step can align on us.
    item.batch_groups = []
    item.batch_sub_nodes = []
    base_jobs = list(item.jobs)
    for index, tmp_argv in enumerate(arg_dict):
        # Aligned deps contribute only the jobs of the matching producer
        # iteration; unaligned deps are already in base_jobs.
        item.jobs = base_jobs + _aligned_jobs(
            item, tmp_argv, index, len(arg_dict)
        )
        item_jobs = exec_unit(
            item, tmp_argv, queue, profile, log, progress, registry=registry
        )
        results += item_jobs
        item.batch_groups.append((tmp_argv, list(item_jobs)))
        if getattr(item, "sub_step_results", None) is not None:
            saw_sub_steps = True
            item.batch_sub_nodes.append(
                (item.sub_step_results, item.sub_step_children or {})
            )
            _merge_node(
                merged, (item.sub_step_results, item.sub_step_children or {})
            )
    item.jobs = base_jobs
    if saw_sub_steps:
        item.sub_step_results, item.sub_step_children = merged
    return results
