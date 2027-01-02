"""Path templating for pipelines and profiles.

Canonical home for `info.template_paths` resolution, shared by
`pype/modules/run.py` (simplified pipeline execution) and the profiles
machinery (`pype/modules/profiles.py`, `pype/utils/profiles.py`).

A `template_paths` entry maps an argument name to a template string using
Python `%(name)s` substitution, e.g.::

    template_paths:
      out_qc:
        template: "%(project_dir)s/%(sample_name)s/qc"
        type: directory

`resolve_templates` supports **list expansion** for batch pipelines: when a
template references a variable whose value is a list (a `nargs` batch
argument), it expands element-wise into a list of resolved paths. Templates
referencing only scalars resolve to a single string exactly as before.
"""

import os
import re
from pathlib import Path
from typing import Any, Union

# Matches a Python %-format reference like %(name)s / %(count)i / %(ratio)f.
# Superset of the previously-duplicated patterns in run.py (%(name)s only) and
# utils/profiles.py (%(name)s|i|f).
_TEMPLATE_VAR_RE = re.compile(r"%\((\w+)\)[sif]")


def template_variables(template_str: str) -> list[str]:
    """Return the variable names referenced by a %-format template string.

    Order-preserving and de-duplicated, so the first occurrence order is kept.

    Args:
        template_str: A string possibly containing %(name)s style references

    Returns:
        List of unique variable names in first-seen order
    """
    seen: dict[str, None] = {}
    for name in _TEMPLATE_VAR_RE.findall(template_str or ""):
        seen.setdefault(name, None)
    return list(seen.keys())


def template_counts(info: dict[str, Any]) -> dict[str, str]:
    """Return the counts declared in info.template_arguments.

    An entry `n_tumors: {count: sample_name_tumor}` is not asked to the user:
    it is the number of values given to the nargs argument it names.

    Returns:
        Dictionary of count name -> name of the counted argument

    Raises:
        ValueError: If the counted argument is not a list (nargs '*' or '+')
    """
    counts = {}
    nargs = info.get("nargs") or {}
    for name, spec in (info.get("template_arguments") or {}).items():
        if not isinstance(spec, dict):
            continue  # a plain description
        source = spec.get("count")
        if nargs.get(source) not in ("*", "+"):
            raise ValueError(
                f"template_arguments '{name}' counts '{source}', which needs "
                "nargs '*' or '+' in the info section"
            )
        counts[name] = source
    return counts


def resolve_templates(
    pipeline: Any, vars_dict: dict[str, Any]
) -> dict[str, Union[str, list[str]]]:
    """Resolve template strings using provided variables.

    When a template references one or more list-valued variables (batch
    arguments), the template is expanded element-wise: every referenced list
    must share the same length N, and the result is a list of N resolved
    strings. Scalar variables are held constant across elements. Templates that
    reference only scalars resolve to a single string.

    Args:
        pipeline: Pipeline (or profile spec) object with template_paths in info
        vars_dict: Dictionary of variable_name -> value for template
            substitution; values may be scalars or lists

    Returns:
        Dictionary of arg_name -> resolved path (str) or list of paths

    Raises:
        KeyError: If template uses undefined variable
        ValueError: If template substitution fails or referenced list variables
            have mismatched lengths
    """
    resolved_args: dict[str, Union[str, list[str]]] = {}

    if not hasattr(pipeline, "info") or "template_paths" not in pipeline.info:
        return resolved_args

    template_paths = pipeline.info["template_paths"]

    for arg_name, template_spec in template_paths.items():
        template_str = template_spec.get("template", "")
        # Which referenced variables are lists -> drive element-wise expansion.
        list_refs = [
            ref
            for ref in template_variables(template_str)
            if isinstance(vars_dict.get(ref), (list, tuple))
        ]

        # Validate batch arity before substitution so the error isn't masked as
        # a generic format error below.
        lengths = {len(vars_dict[ref]) for ref in list_refs}
        if len(lengths) > 1:
            raise ValueError(
                "Template for '%s' references batch variables of mismatched "
                "lengths: %s"
                % (
                    arg_name,
                    ", ".join(
                        "%s=%d" % (ref, len(vars_dict[ref]))
                        for ref in list_refs
                    ),
                )
            )

        try:
            if not list_refs:
                # Scalar path: unchanged behaviour.
                resolved_args[arg_name] = template_str % vars_dict
                continue

            (n,) = lengths
            resolved_args[arg_name] = [
                template_str
                % {**vars_dict, **{ref: vars_dict[ref][i] for ref in list_refs}}
                for i in range(n)
            ]
        except KeyError as e:
            raise KeyError(
                f"Template for '{arg_name}' uses undefined variable: {e.args[0]}"
            ) from e
        except ValueError as e:
            raise ValueError(
                f"Template for '{arg_name}' has invalid format: {e}"
            ) from e

    return resolved_args


def create_template_directories(
    resolved_args: dict[str, Union[str, list[str]]],
    template_paths: dict[str, Any],
) -> None:
    """Create directories for templated paths.

    For 'directory' type, creates the path directly.
    For 'file' type, creates parent directories.
    List-valued resolutions (batch expansions) create every element.

    Args:
        resolved_args: Dictionary of arg_name -> resolved path(s) from
            resolve_templates()
        template_paths: Original template_paths from pipeline.info

    Raises:
        OSError: If directory creation fails
    """
    for arg_name, resolved_path in resolved_args.items():
        if arg_name not in template_paths:
            continue

        path_type = template_paths[arg_name].get("type", "file")
        paths = (
            resolved_path
            if isinstance(resolved_path, (list, tuple))
            else [resolved_path]
        )

        for path in paths:
            try:
                if path_type == "directory":
                    # Create the directory itself
                    os.makedirs(path, exist_ok=True)
                elif path_type == "file":
                    # Create parent directories for the file
                    parent_dir = Path(path).parent
                    os.makedirs(parent_dir, exist_ok=True)
            except OSError as e:
                raise OSError(
                    f"Failed to create directory for '{arg_name}': {e}"
                ) from e
