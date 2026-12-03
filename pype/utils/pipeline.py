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
from pathlib import Path
from pydoc import locate
from typing import Any, Optional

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
)
from pype.utils.logs import PipelineLogDir
from pype.utils.overlay import _resolve_backend
from pype.utils.runtime import JobStatus, Runtime
from pype.utils.snippets import Snippet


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
        return {"type": arg_spec["type"], "value": composite_value}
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
        if "requirements" in step:
            item["requirements"] = step["requirements"]
        if "mute" in step:
            item["mute"] = step["mute"]
        if "final_outputs" in step:
            item["final_outputs"] = step["final_outputs"]
        if "batch_align" in step:
            item["batch_align"] = step["batch_align"]
        if "clean_after" in step:
            item["clean_after"] = step["clean_after"]

        items.append(item)

    return items


def build_nested_structure(steps):
    """
    Convert flattened steps into the API 2.0.0 nested structure.
    Each step lists the steps it *depends on* as nested dependencies.

    TODO: API 2.0.0 (nested) and API 2.1.0 (flat DAG) currently use two separate
    execution paths in Pipeline.submit(). The nested path has a latent bug: steps
    shared by multiple dependents (diamond DAGs) are executed more than once.
    Consolidate both APIs onto the flat DAG execution path and remove build_nested_structure.
    """
    step_map = {k: v for k, v in steps.items()}

    # Identify which steps are depended upon by others
    all_steps = set(step_map.keys())
    depended_on = {
        dep for step in step_map.values() for dep in step.get("depends_on", [])
    }
    roots = list(all_steps - depended_on)  # top-level (final output) steps

    def build_item(step_id):
        step = step_map[step_id]
        item = {
            "name": step["name"],
            "type": step["type"],
            "arguments": normalize_arguments(step.get("arguments", {})),
        }

        # Steps it depends on should appear as nested dependencies
        if step.get("depends_on"):
            item["dependencies"] = {
                "items": [build_item(dep) for dep in step["depends_on"]]
            }

        return item

    return {"items": [build_item(r) for r in roots]}


def _resolve_dep(
    dep: str,
    step_results: dict[str, Any],
    step_children: dict[str, Any],
) -> list[Any]:
    """Resolve a (possibly dotted) dependency to a flat list of job ids.

    A bare ``step_id`` looks up this level's results. A dotted
    ``step_id.sub_step`` descends into the referenced sub-pipeline's exposed
    ``(results, children)`` node. Recurses for any depth (depth is capped at
    validation time, not here).
    """
    if "." not in dep:
        result = step_results.get(dep, [])
        return result if isinstance(result, list) else [result]
    head, _, tail = dep.partition(".")
    child = step_children.get(head)
    if child is None:
        return []
    return _resolve_dep(tail, child[0], child[1])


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


def _subpipeline_step_ids(
    pipeline_name: str, pype_pipelines: Any = PYPE_PIPELINES
) -> set:
    """Return the set of top-level step ids of a pipeline referenced by name.

    Args:
        pipeline_name: Name of the pipeline, without the .yaml extension.
        pype_pipelines: Pipelines package to search, defaulting to the
            configured one.

    Returns:
        Set of the pipeline's top-level step ids.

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
    return set((definition.get("steps") or {}).keys())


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
        self.pipelineitems = []
        self.step_map = {}  # Map of step_id -> PipelineItem for DAG execution

        # Handle both API 2.1.0 (steps with depends_on) and API 2.0.0 (items with nested dependencies)
        if hasattr(self, "steps"):
            # API 2.1.0: Use DAG structure for proper execution ordering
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

    def _validate_dependencies(self) -> None:
        """Validate every depends_on entry (API 2.1.0 flat DAG).

        Catches typos and enforces dotted-dependency rules:
        - the top-level (head) step must exist in this pipeline;
        - a dotted dep may only reference a step that is a (batch_)pipeline;
        - the referenced sub-step must exist in that sub-pipeline;
        - references may not go deeper than one level (single dot) for now.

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
                if len(segments) > 2:
                    # Policy gate: lift this bound to allow deeper references.
                    raise PipelineDependencyError(
                        step_id,
                        dep,
                        "references deeper than one level",
                        self.__name__,
                    )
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
                if len(segments) == 1:
                    continue
                if types[head] not in ("pipeline", "batch_pipeline"):
                    raise PipelineDependencyError(
                        step_id,
                        dep,
                        f"'{head}' is a {types[head]}, not a pipeline — "
                        "cannot reference a sub-step",
                        self.__name__,
                    )
                sub_name = self.steps[head]["name"]
                try:
                    sub_steps = _subpipeline_step_ids(
                        sub_name, self.__pipelines__
                    )
                except PipelineError:
                    raise PipelineDependencyError(
                        step_id,
                        dep,
                        f"sub-pipeline '{sub_name}' could not be resolved",
                        self.__name__,
                    )
                if segments[1] not in sub_steps:
                    raise PipelineDependencyError(
                        step_id,
                        dep,
                        f"'{segments[1]}' is not a step of pipeline '{head}'",
                        self.__name__,
                    )

    def _prune_upstream_jobs(
        self,
        finalized_step_id: str,
        step_to_downstream: dict[str, list[str]],
        step_results: dict[str, Any],
        registry: PipelineRegistry,
        runtime_file: str,
        log: Any,
    ) -> None:
        """Cancel pending YAML jobs upstream of a finalized step.

        Walks backward through the pipeline items. A step is prunable when:
        - ALL its downstream steps are already prunable, AND EITHER
          - it has no final_outputs (it only existed to feed downstream), OR
          - all its declared final outputs are present on disk (already done).

        Steps whose finals are missing are never pruned — they still need to run.
        Only jobs with status 'pending' in the YAML are cancelled; submitted or
        running jobs are left alone.
        """

        # Build finals status per step from the registry manifest.
        # Collect all final paths first so check_outputs can group by snapshot
        # (one mount per distinct snapshot rather than one per path).
        final_paths = [
            row.get("path", "")
            for row in registry.manifest
            if row.get("final", "").lower() == "true" and row.get("path", "")
        ]
        presence = (
            _resolve_backend(log).check_outputs(final_paths)
            if final_paths
            else {}
        )

        step_finals_status: dict[str, dict] = {}
        for row in registry.manifest:
            step_name = row.get("step_name", "")
            if row.get("final", "").lower() == "true":
                entry = step_finals_status.setdefault(
                    step_name, {"has_finals": True, "all_present": True}
                )
                if presence.get(row.get("path", "")) is None:
                    entry["all_present"] = False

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
            finals = step_finals_status.get(sid)
            if finals:
                if finals["all_present"]:
                    prunable.add(sid)
                # else: finals missing — step must run, stop propagation
            else:
                prunable.add(
                    sid
                )  # no finals: only purpose was feeding downstream

        prunable.discard(finalized_step_id)
        if not prunable:
            return

        rt = Runtime(runtime_file)
        for sid in prunable:
            run_ids = step_results.get(sid)
            if not run_ids or not isinstance(run_ids, list):
                continue
            for run_id in run_ids:
                if not isinstance(run_id, str):
                    continue
                log.log.info(
                    "Pruning step '%s' (%s): not needed, downstream finals present"
                    % (sid, run_id[:8])
                )
                rt.update(
                    run_id,
                    JobStatus.CANCELLED.value,
                    error_msg="Pruned: downstream finals already present",
                )
        rt.flush()

    @staticmethod
    def _prune_orphan_jobs(
        registry: PipelineRegistry, runtime_file: str, log: Any
    ) -> None:
        """Remove the jobs that pruning made unnecessary from the runtime file.

        Nothing runs before the pipeline is fully assembled, so a pruned job
        is dropped, not left behind as cancelled. First the jobs
        ``_prune_upstream_jobs`` marked cancelled are joined by every pending
        job that owns no final output, has at least one dependent and whose
        dependents are all pruned. This works on the job graph, not on the
        step tree, so it reaches feeders declared outside the sub-pipeline
        that holds the finals. Jobs without dependents (qc, reports) are never
        touched. Then the pruned jobs are deleted and no remaining job keeps
        them as a dependency.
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

        cancelled = JobStatus.CANCELLED.value
        status = {run_id: job.get("status") for run_id, job in jobs.items()}
        changed = True
        while changed:
            changed = False
            for run_id, consumers in dependents.items():
                if (
                    status.get(run_id) == JobStatus.PENDING.value
                    and run_id not in final_run_ids
                    and all(status.get(c) == cancelled for c in consumers)
                ):
                    status[run_id] = cancelled
                    changed = True
        pruned = {r for r, st in status.items() if st == cancelled}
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
                        runtime_file,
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
        if arg is not None:
            try:
                description = "%s, type: %s" % (
                    pipeline.info["arguments"][arg],
                    arg_type,
                )
            except KeyError:
                description = "%s, type: %s" % (arg, arg_type)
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
            )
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
