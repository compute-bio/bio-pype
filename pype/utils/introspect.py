"""Introspection module for bio-pype snippets and pipelines.

Provides a single, canonical interface for inspecting the CLI interface of
snippets (both .md and .py) and pipelines, returning plain dataclass objects
reusable across validation, registry, and external API contexts.

Principle: use argparse output wherever possible. Fall back to source parsing
only for information argparse cannot express — namespace references and profile
variable references, which live in the code body, not the CLI interface.

Public API:
    get_snippet_interface(snippet_module, name) -> SnippetInterface
    get_pipeline_interface(pipeline, log=None) -> PipelineInterface
    get_profile_interface(profile) -> ProfileInterface

Shared dummy objects (safe to import and reuse):
    DUMMY_LOG     -- no-op log object accepted by snippets and pipeline_argparse_ui
    DUMMY_PROFILE -- minimal profile object for snippet instantiation
"""

import inspect
import re
import sys
from dataclasses import dataclass, field
from io import StringIO
from typing import Any, Dict, List, Optional

from pype.argparse import ArgumentParser
from pype.utils.pipeline import pipeline_argparse_ui

# ---------------------------------------------------------------------------
# Output dataclasses
# ---------------------------------------------------------------------------


@dataclass
class ArgumentInfo:
    """Describes a single CLI argument from a snippet or pipeline."""

    name: str  # canonical name from argparse dest, e.g. "input"
    alias: Optional[str] = None  # single-char short flag without -, e.g. "i"
    long_alias: Optional[str] = (
        None  # secondary long flag without --, e.g. "bn"
    )
    type: str = "str"  # "str" | "int" | "float" | "bool"
    required: bool = False
    help: str = ""
    default: Any = None
    choices: Optional[List] = None  # valid values, e.g. ["a", "b"] or None
    nargs: Optional[Any] = None  # e.g. "*", "+", "?", int, or None

    @property
    def flags(self) -> str:
        """Combined flag notation, e.g. '-i/--input', '--bn/--normal', or '--output'."""
        parts = []
        if self.alias:
            parts.append(f"-{self.alias}")
        if self.long_alias:
            parts.append(f"--{self.long_alias}")
        parts.append(f"--{self.name}")
        return "/".join(parts)


@dataclass
class SnippetInterface:
    """Full introspected interface of a snippet (markdown or Python)."""

    name: str
    description: str = ""
    arguments: List[ArgumentInfo] = field(default_factory=list)
    results: List[str] = field(default_factory=list)  # result dict keys
    requirements: Dict[str, Any] = field(default_factory=dict)
    namespaces: List[str] = field(
        default_factory=list
    )  # profile program keys referenced
    profile_vars: List[str] = field(
        default_factory=list
    )  # profile file/variable keys referenced
    inputs: List[str] = field(
        default_factory=list
    )  # _input_ declaration keys (bare, no wildcards)
    outputs: List[str] = field(
        default_factory=list
    )  # _output_ declaration keys


@dataclass
class PipelineInterface:
    """Full introspected interface of a pipeline."""

    name: str
    description: str = ""
    arguments: List[ArgumentInfo] = field(default_factory=list)


@dataclass
class ProfileInterface:
    """Introspected interface of a profile YAML."""

    description: str = ""
    genome_build: str = ""
    programs_load: str = ""
    provides_vars: List[str] = field(default_factory=list)
    programs: Dict[str, dict] = field(
        default_factory=dict
    )  # {name: {type, tool, dependencies}}
    tools: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Shared dummy objects
# ---------------------------------------------------------------------------


class _DummyLogger:
    def info(self, msg):
        pass

    def error(self, msg):
        pass

    def warning(self, msg):
        pass

    def debug(self, msg):
        pass


class _DummyLog:
    def __init__(self):
        self.log = _DummyLogger()
        self.__path__ = "/tmp"


class _DummyProfile:
    def __init__(self):
        self.files = {}
        self.genome_build = "unknown"
        self.programs = {}


DUMMY_LOG = _DummyLog()
DUMMY_PROFILE = _DummyProfile()

# ---------------------------------------------------------------------------
# Body-level reference patterns (not expressible via argparse)
# ---------------------------------------------------------------------------

# Matches: _input_ / _output_ declaration lines in SnippetMd snippet section
_IO_INPUT_PATTERN = re.compile(r"_input_\s*:\s*(.*)")
_IO_OUTPUT_PATTERN = re.compile(r"_output_\s*:\s*(.*)")

# Matches: namespace=program_name in SnippetMd chunk headers
_NAMESPACE_PATTERN = re.compile(r"namespace=(\w+)")

# Matches: %(profile_xxx)s in SnippetMd template strings
_PROFILE_TEMPLATE_PATTERN = re.compile(r"%\(profile_(\w+)\)s")

# Matches: profile.programs['xxx'] in Python snippet source
_PROFILE_PROGRAMS_PATTERN = re.compile(r"profile\.programs\[['\"](\w+)['\"]\]")

# Matches: profile.files['xxx'] and profile.variables['xxx'] in Python source
_PROFILE_FILES_PATTERN = re.compile(r"profile\.files\[['\"](\w+)['\"]\]")
_PROFILE_VARIABLES_PATTERN = re.compile(
    r"profile\.variables\[['\"](\w+)['\"]\]"
)


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _get_mod(snippet_module):
    """Return the underlying Python module object from a snippet.

    Handles both Snippet wrappers (which store the module as .mod) and raw
    Python modules passed directly. SnippetMd also has .mod but it is a dict,
    so callers should only call this on the Python branch.
    """
    return getattr(snippet_module, "mod", snippet_module)


def _scan_body(
    snippet_module, md_patterns: list, py_patterns: list
) -> List[str]:
    """Scan the snippet code body with regex patterns and return sorted unique matches.

    For SnippetMd: scans the raw text of the ## snippet section.
    For Python snippets: scans the module source via inspect.getsource.

    Args:
        snippet_module: SnippetMd instance, Snippet wrapper, or raw Python module.
        md_patterns: Patterns to apply to the SnippetMd snippet text.
        py_patterns: Patterns to apply to the Python module source.
    """
    if hasattr(snippet_module, "argparse"):
        text = snippet_module.mod.get("snippet", "") or ""
        matches: set = set()
        for pattern in md_patterns:
            matches.update(pattern.findall(text))
        return sorted(matches)

    try:
        source = inspect.getsource(_get_mod(snippet_module))
        matches = set()
        for pattern in py_patterns:
            matches.update(pattern.findall(source))
        return sorted(matches)
    except Exception:
        return []


def _create_temp_parser():
    """Return a throwaway (ArgumentParser, subparsers) pair."""
    parser = ArgumentParser(add_help=False)
    subparsers = parser.add_subparsers()
    return parser, subparsers


def _extract_arguments_from_parser(parser) -> List[ArgumentInfo]:
    """Build an ArgumentInfo list by inspecting parser._actions.

    This is the single place in the project that touches _actions directly.
    The use of _actions is an acknowledged hack (see FIXME in snippets.py).
    """
    if parser is None or not hasattr(parser, "_actions"):
        return []

    arguments = []
    for action in parser._actions:
        if not getattr(action, "option_strings", None):
            continue

        if not action.option_strings:
            continue

        # Longest flag = canonical name, shortest = alias.
        # Works for -i/--input (short alias) and --bn/--normal (long alias).
        sorted_opts = sorted(action.option_strings, key=len, reverse=True)
        name = sorted_opts[0].lstrip("-")
        alias = None
        long_alias = None
        if len(sorted_opts) > 1:
            shorter = sorted_opts[-1]
            if shorter.startswith("--"):
                long_alias = shorter[2:]
            else:
                alias = shorter[1:]

        action_class = type(action).__name__
        if action_class in ("_StoreTrueAction", "_StoreFalseAction"):
            arg_type = "bool"
        elif action.type is not None:
            arg_type = getattr(action.type, "__name__", "str")
        else:
            arg_type = "str"

        arguments.append(
            ArgumentInfo(
                name=name,
                alias=alias,
                long_alias=long_alias,
                type=arg_type,
                required=getattr(action, "required", False),
                help=getattr(action, "help", "") or "",
                default=getattr(action, "default", None),
                choices=(
                    list(action.choices)
                    if getattr(action, "choices", None) is not None
                    else None
                ),
                nargs=getattr(action, "nargs", None),
            )
        )

    return arguments


def _call_args_function(mod, parser, name: str) -> None:
    """Find and call the *_args function that registers arguments on parser.

    Python snippet convention: a function named `{name}_args(parser, argv)`
    (or `args`, or any `*_args` callable) adds arguments to the subparser.
    Errors and SystemExit are suppressed — we only care about the side effect
    of arguments being registered on the parser.
    """
    args_func = None
    if hasattr(mod, f"{name}_args"):
        args_func = getattr(mod, f"{name}_args")
    elif hasattr(mod, "args"):
        args_func = mod.args
    else:
        for attr_name in dir(mod):
            if attr_name.endswith("_args") and callable(
                getattr(mod, attr_name, None)
            ):
                args_func = getattr(mod, attr_name)
                break

    if args_func is None:
        return

    old_stderr = sys.stderr
    sys.stderr = StringIO()
    try:
        args_func(parser, [])
    except SystemExit:
        pass
    except Exception:
        pass
    finally:
        sys.stderr = old_stderr


def _extract_snippet_description(snippet_module, name: str) -> str:
    """Extract description string from a snippet module."""
    if hasattr(snippet_module, "argparse"):
        # SnippetMd: description section is already parsed into mod['description']
        raw = snippet_module.mod.get("description", "") or ""
        return " ".join(line for line in raw.splitlines() if line.strip())

    # Python snippet: extract from the add_parser help string
    mod = _get_mod(snippet_module)
    try:
        _, subparsers = _create_temp_parser()
        mod.add_parser(subparsers, name)
        for choice in subparsers._choices_actions:
            if choice.dest == name:
                return choice.help or ""
    except Exception:
        pass

    # Last resort: module docstring first line
    doc = getattr(mod, "__doc__", "") or ""
    return doc.split("\n")[0].strip()


def _extract_snippet_results(
    snippet_module, arguments: List[ArgumentInfo]
) -> List[str]:
    """Extract result keys by calling snippet_module.results() with typed dummy args.

    Builds dummy values matching each argument's declared type so that
    template substitution in results() succeeds. Falls back to source
    inspection only if results() raises.
    """
    dummy_args: Dict[str, Any] = {}
    for arg in arguments:
        if arg.type == "int":
            value: Any = 1
        elif arg.type == "float":
            value = 1.0
        else:
            value = (arg.name or "VALUE").upper()
        dummy_args[f"--{arg.name}"] = value
        if arg.alias:
            dummy_args[f"-{arg.alias}"] = value

    try:
        result = snippet_module.results(dummy_args)
        if isinstance(result, dict):
            return list(result.keys())
    except Exception:
        pass

    # Source fallback: parse result dict literal keys from function source
    try:
        source = inspect.getsource(_get_mod(snippet_module).results)
        keys = re.findall(r"['\"](\w+)['\"]:\s*", source)
        return list(dict.fromkeys(keys))  # deduplicate, preserve order
    except Exception:
        pass

    return []


def _extract_snippet_io(snippet_module) -> "tuple[List[str], List[str]]":
    """Extract bare _input_ and _output_ key names from a SnippetMd snippet section.

    Returns (inputs, outputs). Both are empty lists for Python snippets (which
    declare IO via argparse + results(), not inline declarations).
    Wildcards (*~.) are stripped from each key, matching CodeChunk.set_io behaviour.

    # TODO: support Python-based snippets — derive inputs from required arguments
    # whose names match known input naming conventions, and outputs from results() keys.
    """
    if not hasattr(snippet_module, "argparse"):
        return [], []

    text = snippet_module.mod.get("snippet", "") or ""
    inputs: List[str] = []
    outputs: List[str] = []
    for line in text.splitlines():
        line = line.strip().lstrip(">").strip()
        m = _IO_INPUT_PATTERN.match(line)
        if m:
            inputs = [item.rstrip("*~.") for item in m.group(1).split() if item]
        m = _IO_OUTPUT_PATTERN.match(line)
        if m:
            outputs = [
                item.rstrip("*~.") for item in m.group(1).split() if item
            ]
    return inputs, outputs


def _extract_snippet_namespaces(snippet_module) -> List[str]:
    """Extract program namespace keys referenced in the snippet code body."""
    return _scan_body(
        snippet_module,
        md_patterns=[_NAMESPACE_PATTERN],
        py_patterns=[_PROFILE_PROGRAMS_PATTERN],
    )


def _extract_profile_vars(snippet_module) -> List[str]:
    """Extract profile file/variable keys referenced in the snippet code body."""
    return _scan_body(
        snippet_module,
        md_patterns=[_PROFILE_TEMPLATE_PATTERN],
        py_patterns=[_PROFILE_FILES_PATTERN, _PROFILE_VARIABLES_PATTERN],
    )


def _extract_py_inputs(
    snippet_module, arguments: List[ArgumentInfo], profile_vars: List[str]
) -> List[str]:
    """Find which arguments and profile_vars are fed into add_input() calls.

    Two-pass approach:
    1. Build an assignment map from local variable names back to their source
       (args.X or profile.files/variables['X']).
    2. Scan add_input() call expressions; resolve indirect references via the map.

    Cross-references against the already-known arguments and profile_vars so only
    valid, declared inputs are returned.
    """
    try:
        source = inspect.getsource(_get_mod(snippet_module))
    except Exception:
        return []

    # Pass 1: assignment map  local_var → (kind, source_name)
    assign_map: Dict[str, tuple] = {}
    for m in re.finditer(
        r'(\w+)\s*=\s*profile\.(?:files|variables)\[["\'](\w+)["\']\]', source
    ):
        assign_map[m.group(1)] = ("profile_var", m.group(2))
    for m in re.finditer(r"(\w+)\s*=\s*args\.(\w+)", source):
        assign_map[m.group(1)] = ("arg", m.group(2))
    for m in re.finditer(r"for\s+(\w+)\s+in\s+args\.(\w+)", source):
        assign_map[m.group(1)] = ("arg", m.group(2))

    # Pass 2: collect (kind, name) from add_input call expressions
    found: set = set()
    for m in re.finditer(r"\.add_input\(\s*args\.(\w+)", source):
        found.add(("arg", m.group(1)))
    for m in re.finditer(
        r'\.add_input\(\s*profile\.(?:files|variables)\[["\'](\w+)["\']\]',
        source,
    ):
        found.add(("profile_var", m.group(1)))
    for m in re.finditer(r"\.add_input\(\s*(\w+)", source):
        var = m.group(1)
        if var in assign_map:
            found.add(assign_map[var])

    # Cross-reference against known arguments and profile_vars
    arg_names = {arg.name for arg in arguments}
    alias_to_name = {arg.alias: arg.name for arg in arguments if arg.alias}
    profile_var_set = set(profile_vars)

    result = []
    for kind, name in found:
        if kind == "arg":
            canonical = alias_to_name.get(name, name)
            if canonical in arg_names:
                result.append(canonical)
        elif kind == "profile_var" and name in profile_var_set:
            result.append(name)

    return sorted(set(result))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def get_snippet_interface(snippet_module, name: str) -> SnippetInterface:
    """Inspect a loaded snippet module and return a SnippetInterface.

    Accepts any of:
    - SnippetMd instance  (markdown snippet, has .argparse() method)
    - Snippet instance    (Python snippet wrapper, has .add_parser() and .mod)
    - raw Python module   (as loaded directly by registry/extractors)

    Args:
        snippet_module: The snippet object to inspect.
        name: Snippet name (module name without extension).

    Returns:
        SnippetInterface populated from the argparse interface and, for
        body-level references, from source inspection.
    """
    _, subparsers = _create_temp_parser()
    parser = None

    try:
        if hasattr(snippet_module, "argparse"):
            # SnippetMd: argparse() fully registers all arguments on the subparser
            parser = snippet_module.argparse(subparsers)

        else:
            # Python snippet: add_parser() only creates the subparser;
            # arguments are registered separately by the *_args function.
            mod = _get_mod(snippet_module)
            try:
                # Snippet wrapper: add_parser(subparsers) — name stored internally
                parser = snippet_module.add_parser(subparsers)
            except TypeError:
                # Raw Python module: add_parser(subparsers, name)
                parser = mod.add_parser(subparsers, name)
            _call_args_function(mod, parser, name)

    except Exception:
        pass

    arguments = _extract_arguments_from_parser(parser)

    try:
        requirements = snippet_module.requirements() or {}
    except Exception:
        requirements = {}

    profile_vars = _extract_profile_vars(snippet_module)
    inputs, outputs = _extract_snippet_io(snippet_module)
    if not hasattr(snippet_module, "argparse") and not inputs:
        inputs = _extract_py_inputs(snippet_module, arguments, profile_vars)

    return SnippetInterface(
        name=name,
        description=_extract_snippet_description(snippet_module, name),
        arguments=arguments,
        results=_extract_snippet_results(snippet_module, arguments),
        requirements=requirements,
        namespaces=_extract_snippet_namespaces(snippet_module),
        profile_vars=profile_vars,
        inputs=inputs,
        outputs=outputs,
    )


def get_profile_interface(profile) -> ProfileInterface:
    """Inspect a loaded Profile object and return a ProfileInterface.

    Centralises the defensive attribute access needed because Profile.info
    can be either a dict or an object depending on the YAML structure.

    Args:
        profile: A Profile instance.

    Returns:
        ProfileInterface with description, genome_build, provides_vars,
        programs, tools, and programs_load.
    """
    info = getattr(profile, "info", {}) or {}
    if hasattr(info, "get"):
        description = info.get("description", "")
        programs_load = info.get("programs_load", "")
    else:
        description = getattr(info, "description", "")
        programs_load = getattr(info, "programs_load", "")

    provides_vars = list((getattr(profile, "files", None) or {}).keys())

    programs: Dict[str, dict] = {}
    tools: List[str] = []
    for prog_name, prog_info in (
        getattr(profile, "programs", None) or {}
    ).items():
        ns = getattr(prog_info, "namespace", "")
        ns_type, ns_tool = ("", prog_name)
        if "@" in ns:
            ns_type, ns_tool = ns.split("@", 1)
        programs[prog_name] = {
            "type": ns_type,
            "tool": ns_tool,
            "dependencies": getattr(prog_info, "dependencies", []) or [],
        }
        tools.append(prog_name)

    return ProfileInterface(
        description=description,
        genome_build=getattr(profile, "genome_build", ""),
        programs_load=programs_load,
        provides_vars=provides_vars,
        programs=programs,
        tools=tools,
    )


def get_pipeline_interface(pipeline, log=None) -> PipelineInterface:
    """Inspect a loaded Pipeline object and return a PipelineInterface.

    Uses pipeline_argparse_ui to resolve the full argument set including
    defaults, batch arguments, and auto-generated arguments — the same
    resolution the pipeline applies at runtime.

    Args:
        pipeline: A Pipeline instance.
        log: Optional log object (needs .log.info/error/warning/debug and
             .__path__). Uses DUMMY_LOG if not provided.

    Returns:
        PipelineInterface with name, description, and arguments as ArgumentInfo list.
    """
    log = log or DUMMY_LOG
    pipeline_name = getattr(pipeline, "__name__", None) or getattr(
        pipeline, "name", ""
    )
    _, subparsers = _create_temp_parser()

    try:
        parsed = pipeline_argparse_ui(pipeline, subparsers, log)
    except Exception:
        return PipelineInterface(name=pipeline_name)

    info = getattr(pipeline, "info", None) or {}
    description = info.get("description", "") if isinstance(info, dict) else ""
    return PipelineInterface(
        name=pipeline_name,
        description=description,
        arguments=_extract_arguments_from_parser(parsed),
    )
