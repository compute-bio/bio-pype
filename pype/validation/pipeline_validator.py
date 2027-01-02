"""Pipeline validation implementation.

Validates bio_pype YAML pipeline configurations (API 2.1.0 only).
Uses the Pipeline class for all structural validation via exceptions.

Structure follows the snippet validator pattern for consistency.
"""

import logging
import os
import re
from copy import copy
from itertools import islice, product
from pathlib import Path
from typing import Any, Optional

from pype.__config__ import reload_pype_pipelines, reload_pype_snippets
from pype.argparse import ArgumentParser
from pype.exceptions import (
    InvalidTemplateVariableMixError,
    PipelineDependencyError,
    PipelineError,
    PipelineItemError,
    PipelineVersionError,
    SnippetNotFoundError,
    SnippetResultsArgumentError,
    SnippetResultsTemplateSobstitutionError,
)
from pype.misc import _DummyLog, _DummyProfile
from pype.utils.arguments import get_arg_from_string, is_unset
from pype.utils.introspect import get_pipeline_interface, get_snippet_interface
from pype.utils.pipeline import (
    Pipeline,
    _walk_arguments,
    argument_uses,
    describe_when,
    pipeline_argparse_ui,
    step_arguments,
)
from pype.utils.queues import snippet_module_description
from pype.utils.snippets import snippets_modules_list
from pype.utils.templates import template_variables
from pype.validation.context import WorkspaceIndex
from pype.validation.core import (
    Diagnostic,
    DiagnosticCollector,
    DiagnosticSeverity,
    ValidationContext,
    ValidationResult,
)

logger = logging.getLogger("bio_pype_lsp.validation")

# A configured module root, or any granular override, is resolved by
# __config__ at import with its own precedence, and must not be replaced by
# the location of the file being validated. Read once, before the first
# validation can set PYPE_MODULES itself.
_MODULE_ENV_VARS = (
    "PYPE_MODULES",
    "PYPE_SNIPPETS",
    "PYPE_PROFILES",
    "PYPE_PIPELINES",
    "PYPE_QUEUES",
)
_MODULES_CONFIGURED = any(os.environ.get(var) for var in _MODULE_ENV_VARS)


def _argument_flags(arg: Any) -> list[str]:
    """Every flag spelling an introspected argument accepts, e.g. ['-i', '--input'].

    ArgumentInfo.flags renders these for display; validation needs them as a
    list to test membership and to report the alternatives.
    """
    flags = []
    if getattr(arg, "alias", None):
        flags.append("-%s" % arg.alias)
    if getattr(arg, "long_alias", None):
        flags.append("--%s" % arg.long_alias)
    flags.append("--%s" % arg.name)
    return flags


class PipelineValidator(DiagnosticCollector):
    """Validator for bio_pype YAML pipelines (API 2.1.0 only).

    Validates:
    - YAML syntax and structure
    - API version (2.1.0 only)
    - Pipeline structure (steps, info section)
    - Item types and required fields
    - Snippet/pipeline references
    - All validation via Pipeline class exceptions

    Structure follows the snippet validator pattern for consistency.
    """

    VALID_APIS = {"2.1.0", "2.0.0"}

    def __init__(
        self, context: ValidationContext, server_caches: Optional[dict] = None
    ) -> None:
        """Initialize pipeline validator.

        Args:
            context: ValidationContext for workspace information
            server_caches: Optional dict with server-level caches:
                - 'snippet_modules': Cache for loaded snippet modules
                - 'snippet_args': Cache for parsed snippet arguments
        """
        self.context = context
        self.diagnostics: list[Diagnostic] = []
        self.file_lines: list[str] = []
        self.pipeline: Optional[Pipeline] = None
        self.workspace_index = WorkspaceIndex(self.context)
        self.pype_snippets_modules: Optional[dict] = None
        self.pype_pipelines: Any = None

        # Server-level caches (shared across all validators)
        if server_caches:
            self._server_snippet_modules_cache = server_caches.get(
                "snippet_modules", {}
            )
            self._server_snippet_args_cache = server_caches.get(
                "snippet_args", {}
            )
        else:
            self._server_snippet_modules_cache = {}
            self._server_snippet_args_cache = {}

        # Pipelines package per module root, resolved beside the snippets.
        self._pipelines_cache: dict[str, Any] = {}

        # Instance-level caches (for backwards compatibility)
        self._snippet_args_cache: dict[str, dict[str, Any]] = {}
        self._results_cache: dict[str, dict[str, Any]] = {}

        # Reusable dummy objects for argument extraction
        self._dummy_log = _DummyLog()
        self._dummy_profile = _DummyProfile()

    def _load_file_lines(self, file_path: Path) -> None:
        """Load file into memory for line number lookup."""
        if not self.file_lines:
            with open(file_path, "r") as f:
                self.file_lines = f.readlines()

    def _get_line_nr(
        self,
        search_str: str,
        context: Optional[str] = None,
        in_step: Optional[str] = None,
        in_arg: Optional[str] = None,
    ) -> int:
        """Find line number containing search string, optionally within a specific step/argument.

        Args:
            search_str: String to search for in file
            context: Optional prefix that should appear before search_str on the same line
                    (e.g., "name:" to find "name: my_snippet")
            in_step: Optional step_id to search within (e.g., "step_reverse_fa")
                    When provided, only searches within that step's YAML block
            in_arg: Optional argument key to search within (e.g., "--bam")
                    When provided along with in_step, narrows search to that argument's block

        Returns:
            Line number (0-based) or 0 if not found
        """
        if not search_str:
            return 0

        # Determine search range
        start_line = 0
        end_line = len(self.file_lines)

        if in_step:
            # Find the step block boundaries
            step_pattern = f"{in_step}:"
            step_found = False
            step_indent = 0

            for i, line in enumerate(self.file_lines):
                if step_pattern in line and not step_found:
                    start_line = i
                    step_found = True
                    # Get the indentation level of this step
                    step_indent = len(line) - len(line.lstrip())
                elif step_found:
                    # Check if we've exited the step block
                    # (another key at same or lower indent level)
                    stripped = line.strip()
                    if stripped and not stripped.startswith("#"):
                        current_indent = len(line) - len(line.lstrip())
                        if current_indent <= step_indent and ":" in stripped:
                            end_line = i
                            break

            if not step_found:
                # Step not found, fall back to full file search
                start_line = 0
                end_line = len(self.file_lines)

        # If in_arg is specified, further narrow to that argument's block
        if in_arg and start_line < end_line:
            arg_pattern = f"{in_arg}:"
            arg_found = False
            arg_indent = 0
            arg_start = start_line
            arg_end = end_line

            for i in range(start_line, end_line):
                line = self.file_lines[i]
                if arg_pattern in line and not arg_found:
                    arg_start = i
                    arg_found = True
                    arg_indent = len(line) - len(line.lstrip())
                elif arg_found:
                    # Check if we've exited the argument block
                    stripped = line.strip()
                    if stripped and not stripped.startswith("#"):
                        current_indent = len(line) - len(line.lstrip())
                        if current_indent <= arg_indent:
                            arg_end = i
                            break

            if arg_found:
                start_line = arg_start
                end_line = arg_end

        # Search within the range
        for line_nr in range(start_line, end_line):
            line = self.file_lines[line_nr]
            if context:
                if context in line and search_str in line:
                    return line_nr
            else:
                if search_str in line:
                    return line_nr

        return 0

    def _load_pipeline(self, file_path: Path) -> None:
        """Load pipeline using Pipeline class. Handles exceptions as diagnostics.

        Args:
            file_path: Path to pipeline file
        """
        # Set PYPE_MODULES environment variable for module loading
        pype_modules_path = str(file_path.parents[1])
        if not _MODULES_CONFIGURED:
            os.environ["PYPE_MODULES"] = pype_modules_path

        # Check server cache first to avoid expensive reload_pype_snippets()
        # __config__ resolved PYPE_PIPELINES at import, before the root above
        # was known, so a dotted dependency (step.sub_step) could not find its
        # sub-pipeline. Resolved per root and handed to Pipeline explicitly,
        # rather than read off the module global.
        if pype_modules_path not in self._pipelines_cache:
            self._pipelines_cache[pype_modules_path] = reload_pype_pipelines()
        self.pype_pipelines = self._pipelines_cache[pype_modules_path]

        if pype_modules_path in self._server_snippet_modules_cache:
            self.pype_snippets_modules = self._server_snippet_modules_cache[
                pype_modules_path
            ]
            logger.debug(
                f"Using cached snippet modules for {pype_modules_path}"
            )
        else:
            pype_snippets = reload_pype_snippets()
            self.pype_snippets_modules = snippets_modules_list(
                {}, pype_snippets
            )
            # Cache for future validations
            self._server_snippet_modules_cache[pype_modules_path] = (
                self.pype_snippets_modules
            )
            logger.debug(
                f"Loaded and cached snippet modules for {pype_modules_path}"
            )

        try:
            self.pipeline = Pipeline(
                str(file_path),
                file_path.stem,
                self.pype_snippets_modules,
                pype_pipelines=self.pype_pipelines,
            )

        except PipelineVersionError as e:
            line = self._get_line_nr("api:")
            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                line,
                0,
                10,
                f"Invalid or unsupported API version. Only API 2.1.0 is supported. {e}",
                "invalid-api-version",
            )

        except SnippetNotFoundError as e:
            snippet_name = e.context.get("snippet_name", "")
            line = self._get_line_nr(snippet_name, context="name:")
            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                line,
                0,
                10,
                f"Snippet '{snippet_name}' not found: {e}",
                "missing-snippet",
            )

        except PipelineItemError as e:
            item_name = e.context.get("item_name", "")
            line = self._get_line_nr(item_name, context="name:")
            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                line,
                0,
                10,
                f"Pipeline item error: {e}",
                "pipeline-item-error",
            )

        except InvalidTemplateVariableMixError as e:
            # Extract the offending value from the error message and find its line
            message = str(e)
            # The error message contains the value in quotes, e.g.:
            # "...in argument '-o': '%(var)s_suffix'..."
            # Look for the pattern: in argument 'KEY': 'VALUE'
            value_match = re.search(r"in argument '[^']+': '([^']+)'", message)
            if value_match:
                offending_value = value_match.group(1)
                # Search for the exact value in the file to find its line
                line = self._get_line_nr(offending_value)
            else:
                line = 0

            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                line,
                0,
                10,
                f"Invalid argument format: {message}",
                "invalid-template-variable-mix",
            )

        except PipelineDependencyError as e:
            dep = e.context.get("dep", "")
            step_id = e.context.get("step_id", "")
            line = self._get_line_nr(dep, in_step=step_id)
            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                line,
                0,
                10,
                f"Invalid dependency: {e}",
                "invalid-dependency",
            )

        except PipelineError as e:
            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                self._get_line_nr(
                    str(e.context.get("key") or ""),
                    in_step=e.context.get("step_id"),
                ),
                0,
                10,
                f"Pipeline structure error: {e}",
                "pipeline-structure-error",
            )

        except Exception as e:
            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                0,
                0,
                10,
                f"Failed to load pipeline: {e}",
                "pipeline-load-error",
            )

    def _validate_pipeline_items(self) -> None:
        """Validate each pipeline item's arguments and composite_args."""
        if not self.pipeline:
            return

        if self.pipeline.switches:
            self._validate_paths()
        else:
            for item in self.pipeline.pipelineitems:
                self._validate_item_arguments(item)
                self._validate_final_outputs(item)
        self._validate_flag_defaults()

    def _validate_paths(self) -> None:
        """Validate each path of a pipeline with switches as its own pipeline.

        A problem of some paths only is reported once, with the switches of
        the first path that has it.
        """
        pipeline = self.pipeline
        names = list(pipeline.switches)
        choices = pipeline.info.get("choices") or {}
        reported, self.diagnostics = self.diagnostics, []
        seen: dict[Any, list[Any]] = {}
        total = 0
        # ponytail: the first 64 combinations, one by one; enough for 6 flags
        for values in islice(
            product(*(choices.get(name, [True, False]) for name in names)), 64
        ):
            total += 1
            path = dict(zip(names, values))
            one = Pipeline(
                pipeline.__path__,
                pipeline.__name__,
                self.pype_snippets_modules,
                pype_pipelines=self.pype_pipelines,
            )
            one.switch_off(path)
            self.diagnostics = []
            for item in one.pipelineitems:
                self._validate_item_arguments(item)
                self._validate_final_outputs(item)
                self._validate_off_snippets(item, one)
            for key, found in {
                (d.code, d.location.line, d.message): d
                for d in self.diagnostics
            }.items():
                seen.setdefault(key, [found, path, 0])[2] += 1
        for found, path, count in seen.values():
            if count < total:
                found.message += " (with %s)" % describe_when(path)
            reported.append(found)
        self.diagnostics = reported
        self._validate_unused_switches()

    def _validate_off_snippets(self, item: Any, path: Pipeline) -> None:
        """Warn if a step reads the result of a step that is switched off.

        Only a warning: the file can be there already, e.g. with a switch that
        skips an alignment.
        """
        running = {step.name for step in path.pipelineitems}
        off = {
            self.pipeline.step_map[step_id].name
            for step_id in path.off_steps
        } - running
        for arg, _ in _walk_arguments(item):
            if arg.type != "composite_arg":
                continue
            snippet = arg.argument["pipeline_arg"]["snippet_name"]
            if snippet in off:
                self._add_diagnostic(
                    DiagnosticSeverity.WARNING,
                    self._get_line_nr(snippet, in_step=item.step_id),
                    0,
                    10,
                    f"Argument '{arg.key}' of step '{item.step_id}' reads a "
                    f"result of '{snippet}', which is switched off: add the "
                    "same 'when' to the argument, unless the file is there "
                    "already",
                    "result-of-switched-off-step",
                )

    def _validate_unused_switches(self) -> None:
        """Warn about a switch that changes nothing."""
        uses = argument_uses(self.pipeline, templates=True)
        used = set(uses)
        for item in self.pipeline.pipelineitems:
            used.update(item.when or {})
            for _, conditions in _walk_arguments(item):
                used.update(*conditions)
        for path in self.pipeline.info.get("template_extra_paths") or []:
            used.update(template_variables(path))
        for name in self.pipeline.switches:
            if name not in used:
                self._add_diagnostic(
                    DiagnosticSeverity.WARNING,
                    self._get_line_nr(f"{name}:", in_step="switches"),
                    0,
                    10,
                    f"Switch '{name}' is not used in any 'when' or argument",
                    "unused-switch",
                )

    def _validate_flag_defaults(self) -> None:
        """A flag (store_true) is off unless given: no default can turn it on.

        ``defaults`` is not read for flags, so a true value there would be
        ignored without a word.
        """
        defaults = self.pipeline.info.get("defaults") or {}
        flags = {
            get_arg_from_string(arg.value)["arg"]
            for item in self.pipeline.pipelineitems
            for arg in step_arguments(item)
            if getattr(arg, "action", None) == "store_true"
            and isinstance(arg.value, str)
        }
        flags |= set(self.pipeline.switches) - set(
            self.pipeline.info.get("choices") or {}
        )
        for name in sorted(flags & set(defaults)):
            value = defaults[name]
            if is_unset(value) or str(value).lower() in ("false", "0", ""):
                continue
            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                self._get_line_nr(f"{name}:", in_step="defaults"),
                0,
                10,
                f"The default of '{name}' is ignored: it is a flag, "
                "false unless it is given",
                "flag-default-ignored",
            )

    def _validate_final_outputs(self, item: Any) -> None:
        """Check every ``final_outputs`` key against the snippet's results.

        A key the snippet never returns can never be satisfied, so the step
        would never be treated as complete and its upstream would never be
        pruned. That is silent at runtime, so catch it here.
        """
        final_outputs = getattr(item, "final_outputs", None)
        if not final_outputs or not self.pype_snippets_modules:
            return
        item_name = getattr(item, "name", "")
        if item_name not in self.pype_snippets_modules:
            return
        try:
            interface = get_snippet_interface(
                self.pype_snippets_modules[item_name], item_name
            )
        except Exception:
            return
        declared = set(interface.results)
        if not declared:
            return
        for key in final_outputs:
            if key in declared:
                continue
            # final_outputs entries are list items on their own line, so scope
            # the search to the step block rather than matching a same-line
            # "final_outputs:" prefix.
            line = self._get_line_nr(
                key, in_step=getattr(item, "step_id", None)
            )
            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                line,
                0,
                10,
                "final_outputs key '%s' is not a result of snippet '%s' "
                "(available: %s)"
                % (key, item_name, ", ".join(sorted(declared)) or "none"),
                "unknown-final-output",
            )

    def _validate_item_arguments(self, item: Any) -> None:
        """Validate a single pipeline item's arguments.

        Args:
            item: PipelineItem instance to validate

        Validates:
        - Arguments defined in pipeline match snippet's argparse interface
        - Composite arguments reference valid snippets
        - Composite arguments have valid result keys
        """
        item_type = getattr(item, "type", "unknown")

        if item_type in ("snippet", "batch_snippet"):
            self._validate_snippet_arguments(item)
        elif item_type in ("pipeline", "batch_pipeline"):
            self._validate_sub_pipeline_arguments(item)

        # Validate each argument
        for argument in item.arguments.arguments:
            # Recursively validate composite arguments
            if hasattr(argument, "type") and argument.type == "composite_arg":
                self._validate_composite_argument(argument, item)

    def _extract_snippet_arguments(
        self, snippet_module: Any, item_name: str
    ) -> dict[str, Any]:
        """Expected arguments of a snippet, keyed by every accepted flag.

        Delegates to :func:`pype.utils.introspect.get_snippet_interface`, which
        is the single canonical place that knows how to inspect a SnippetMd, a
        Snippet wrapper and a raw Python module. Re-deriving this here used to
        return nothing at all for Python-module snippets, which then made every
        argument look unrecognized.

        Results are cached by item_name for performance.

        Args:
            snippet_module: The snippet module (Snippet or SnippetMd instance)
            item_name: Name of the snippet

        Returns:
            Dict mapping each flag ('-i', '--input') to its ArgumentInfo, or an
            empty dict if the snippet cannot be introspected.
        """
        # Check server-level cache first (shared across all validations)
        if item_name in self._server_snippet_args_cache:
            return self._server_snippet_args_cache[item_name]

        # Fall back to instance cache for backwards compatibility
        if item_name in self._snippet_args_cache:
            return self._snippet_args_cache[item_name]

        try:
            interface = get_snippet_interface(snippet_module, item_name)
        except Exception:
            self._server_snippet_args_cache[item_name] = {}
            return {}

        snippet_expected_args: dict[str, Any] = {}
        for arg in interface.arguments:
            for flag in _argument_flags(arg):
                snippet_expected_args[flag] = arg

        # Cache the result in server-level cache (shared across validations)
        self._server_snippet_args_cache[item_name] = snippet_expected_args
        return snippet_expected_args

    def _extract_pipeline_arguments(self) -> dict[str, str]:
        """Extract all pipeline arguments using pipeline_argparse_ui.

        This function uses the pipeline's own argument parsing logic to get all
        variables, including those auto-generated from the YAML structure.

        Returns:
            Dictionary mapping argument names to their descriptions
        """
        if not self.pipeline:
            return {}

        try:
            # Create a temporary parser with subparsers
            temp_parser = ArgumentParser(add_help=False)
            temp_subparsers = temp_parser.add_subparsers()

            # Call pipeline_argparse_ui to build the argument parser
            # This mimics how the pipeline parses arguments at runtime
            parse_snippets = pipeline_argparse_ui(
                self.pipeline, temp_subparsers, self._dummy_log
            )

            # Extract arguments from the parser
            pipeline_args = {}
            if hasattr(parse_snippets, "_action_groups"):
                # Loop through all action groups (Required, Optional, Batches)
                for group in parse_snippets._action_groups:
                    if hasattr(group, "_group_actions"):
                        for action in group._group_actions:
                            if hasattr(action, "dest") and action.dest:
                                # Get the help text from the action
                                help_text = getattr(action, "help", "")
                                if help_text:
                                    pipeline_args[action.dest] = help_text
                                else:
                                    # Fall back to dest name if no help text
                                    pipeline_args[action.dest] = action.dest

            return pipeline_args

        except Exception as e:
            logger.debug(f"Could not extract pipeline arguments: {e}")
            return {}

    def _validate_snippet_arguments(self, item: Any) -> None:
        """Validate pipeline item arguments against snippet's argparse interface.

        Args:
            item: PipelineItem instance (must be snippet or batch_snippet type)
        """
        if not self.pype_snippets_modules:
            return

        item_name = getattr(item, "name", "unknown")
        step_id = getattr(item, "step_id", None)
        item_type = getattr(item, "type", "snippet")

        # Check if snippet exists in loaded modules
        if item_name not in self.pype_snippets_modules:
            # Already caught during Pipeline construction, skip
            return

        try:
            snippet_module = self.pype_snippets_modules[item_name]

            # Extract expected arguments from snippet
            snippet_expected_args = self._extract_snippet_arguments(
                snippet_module, item_name
            )

            # Special batch-related argument keys that are NOT snippet arguments
            # These are pipeline-level arguments for batch processing
            BATCH_SPECIAL_ARGS = {
                "--batch_input",
                "batch_input",
                "input_batch",
                "--input_batch",
            }

            # Get the argument keys defined in pipeline item
            pipeline_arg_keys = set()
            batch_arg_keys = set()  # Arguments found inside batch_list_arg

            for argument in item.arguments.arguments:
                if hasattr(argument, "key"):
                    arg_key = argument.key

                    # For batch_snippet, extract arguments from inside batch_list_arg
                    if (
                        item_type == "batch_snippet"
                        and hasattr(argument, "type")
                        and argument.type == "batch_arg"
                    ):
                        # This is a batch_list_arg or batch_file_arg
                        # Extract the actual snippet arguments from inside it
                        batch_arg_keys.update(
                            self._extract_batch_argument_keys(argument)
                        )
                    elif arg_key in BATCH_SPECIAL_ARGS:
                        # Skip special batch arguments - they're pipeline-level, not snippet args
                        continue
                    else:
                        pipeline_arg_keys.add(arg_key)

            # For batch_snippet, the actual snippet arguments may be inside batch_list_arg
            if item_type == "batch_snippet":
                pipeline_arg_keys.update(batch_arg_keys)

            # Build set of required arguments (one entry per canonical name, so
            # a required argument with a short and a long flag is reported once)
            required_args = {}
            for arg in snippet_expected_args.values():
                if getattr(arg, "required", False):
                    required_args[arg.name] = arg

            # Check if pipeline arguments are recognized by snippet
            for pipeline_key in pipeline_arg_keys:
                if pipeline_key not in snippet_expected_args:
                    # Search for the argument within this step's block
                    line = self._get_line_nr(pipeline_key, in_step=step_id)
                    self._add_diagnostic(
                        DiagnosticSeverity.ERROR,
                        line,
                        0,
                        10,
                        f"Argument '{pipeline_key}' in item '{item_name}' not recognized by snippet. "
                        f"Expected arguments: {sorted(snippet_expected_args.keys())}",
                        "unknown-argument",
                    )

            # Check if required arguments are provided
            for arg in required_args.values():
                option_strings = set(_argument_flags(arg))

                # Check if any variant is provided in pipeline
                if not pipeline_arg_keys.intersection(option_strings):
                    # Report at the step's name line
                    line = self._get_line_nr(
                        item_name, context="name:", in_step=step_id
                    )
                    self._add_diagnostic(
                        DiagnosticSeverity.ERROR,
                        line,
                        0,
                        10,
                        f"Required argument missing in item '{item_name}': {option_strings}",
                        "missing-required-argument",
                    )

        except Exception as e:
            line = self._get_line_nr(
                item_name, context="name:", in_step=step_id
            )
            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                line,
                0,
                10,
                f"Failed to validate arguments for snippet '{item_name}': {e}",
                "snippet-argument-validation-error",
            )

    def _collect_item_arg_keys(self, item: Any) -> set:
        """Argument keys a step passes to its target.

        For batch steps the real arguments live inside the batch argument, so
        they are unwrapped here. Batch plumbing keys are not arguments of the
        target and are dropped.
        """
        BATCH_SPECIAL_ARGS = {
            "--batch_input",
            "batch_input",
            "input_batch",
            "--input_batch",
        }
        item_type = getattr(item, "type", "snippet")
        keys, batch_keys = set(), set()
        for argument in item.arguments.arguments:
            if not hasattr(argument, "key"):
                continue
            arg_key = argument.key
            if (
                item_type in ("batch_snippet", "batch_pipeline")
                and getattr(argument, "type", None) == "batch_arg"
            ):
                batch_keys.update(self._extract_batch_argument_keys(argument))
            elif arg_key in BATCH_SPECIAL_ARGS:
                continue
            else:
                keys.add(arg_key)
        if item_type in ("batch_snippet", "batch_pipeline"):
            keys.update(batch_keys)
        return keys

    def _validate_sub_pipeline_arguments(self, item: Any) -> None:
        """Validate a pipeline/batch_pipeline step against the sub-pipeline's CLI.

        Uses get_pipeline_interface, which resolves the sub-pipeline's arguments
        through pipeline_argparse_ui, the same path the runtime uses. Without
        this a misspelled argument on a pipeline-type step passed validation and
        only failed once the sub-pipeline was actually invoked.
        """
        item_name = getattr(item, "name", "unknown")
        step_id = getattr(item, "step_id", None)

        path = self.workspace_index.get_pipeline_path(item_name)
        if path is None:
            # Unresolvable sub-pipeline is reported during Pipeline construction
            return
        try:
            sub = Pipeline(
                str(path),
                item_name,
                self.pype_snippets_modules or {},
                pype_pipelines=self.pype_pipelines,
            )
            interface = get_pipeline_interface(sub)
        except Exception:
            # A broken sub-pipeline is that file's own problem to report
            return

        expected = {}
        for arg in interface.arguments:
            for flag in _argument_flags(arg):
                expected[flag] = arg
        if not expected:
            return

        for key in self._collect_item_arg_keys(item):
            if key not in expected:
                line = self._get_line_nr(key, in_step=step_id)
                self._add_diagnostic(
                    DiagnosticSeverity.ERROR,
                    line,
                    0,
                    10,
                    f"Argument '{key}' in item '{item_name}' not recognized by "
                    f"pipeline '{item_name}'. Expected arguments: "
                    f"{sorted(expected.keys())}",
                    "unknown-argument",
                )

    def _extract_batch_argument_keys(self, batch_argument: Any) -> set:
        """Extract snippet argument keys from inside a batch_list_arg or batch_file_arg.

        For batch_list_arg with dict-of-arguments format, this extracts the actual
        snippet arguments that are nested inside the batch structure.

        Args:
            batch_argument: A BatchListArgument or BatchFileArgument instance

        Returns:
            Set of argument keys found inside the batch structure
        """
        keys = set()

        # Handle BatchListArgument with arguments attribute (dict-of-arguments mode)
        if hasattr(batch_argument, "arguments") and batch_argument.arguments:
            for inner_arg in batch_argument.arguments.arguments:
                if hasattr(inner_arg, "key"):
                    keys.add(inner_arg.key)

        # Handle inline_list mode (list of dicts)
        if (
            hasattr(batch_argument, "inline_list")
            and batch_argument.inline_list
        ):
            for item_dict in batch_argument.inline_list:
                if isinstance(item_dict, dict):
                    keys.update(item_dict.keys())

        return keys

    def _validate_composite_argument(self, argument: Any, item: Any) -> None:
        """Validate a composite argument's internal structure.

        Args:
            argument: CompositeArgument instance
            item: Parent PipelineItem

        Validates:
        - Snippet referenced in composite_arg exists
        - Result key exists in snippet's results() method
        - Nested result_arguments are valid
        """

        item_name = getattr(item, "name", "unknown")
        step_id = getattr(item, "step_id", None)
        arg_key = getattr(argument, "key", "unknown")

        if not self.pype_snippets_modules:
            return

        try:
            # Get snippet name and result key from the composite argument definition
            if (
                not hasattr(argument, "argument")
                or "pipeline_arg" not in argument.argument
            ):
                return

            composite_def = argument.argument["pipeline_arg"]
            if not isinstance(composite_def, dict):
                return

            snippet_name = composite_def.get("snippet_name")
            result_key = composite_def.get("result_key")

            if not snippet_name or not result_key:
                return

            # Check if snippet exists in the properly loaded modules
            if snippet_name not in self.pype_snippets_modules:
                # Search within the specific argument block for more accurate line
                line = self._get_line_nr(
                    snippet_name, in_step=step_id, in_arg=arg_key
                )
                self._add_diagnostic(
                    DiagnosticSeverity.ERROR,
                    line,
                    0,
                    10,
                    f"Snippet '{snippet_name}' not found (referenced in composite argument '{arg_key}')",
                    "missing-snippet-composite",
                )
                return

            # Authoritative check: does the snippet declare this result key?
            # introspect builds its dummy arguments from the snippet's own
            # interface (and falls back to parsing the results() source), so it
            # works even for the nested composite/batch cases the mock-argument
            # path below has to give up on.
            try:
                interface = get_snippet_interface(
                    self.pype_snippets_modules[snippet_name], snippet_name
                )
            except Exception:
                interface = None
            if interface is not None and interface.results:
                if result_key not in interface.results:
                    line = self._get_line_nr(
                        result_key, in_step=step_id, in_arg=arg_key
                    )
                    self._add_diagnostic(
                        DiagnosticSeverity.ERROR,
                        line,
                        0,
                        10,
                        f"Result key '{result_key}' not found in snippet "
                        f"'{snippet_name}'. Available keys: "
                        f"{sorted(interface.results)} "
                        f"(in composite argument '{arg_key}')",
                        "invalid-result-key",
                    )
                    return

            # Exercise results() with mock data built from result_arguments.
            # The key itself is already checked above; this is what surfaces
            # template-substitution errors in the snippet's results section.
            try:
                # Build minimal mock arguments from result_arguments
                mock_args = {}
                has_nested_composite = False
                if hasattr(argument, "arguments"):
                    for arg_i in argument.arguments.arguments:
                        arg_type_attr = getattr(arg_i, "type", None)

                        # Check for nested composite_args or batch_args - can't validate these properly
                        # Batch args contain nested arguments that may include the actual snippet args
                        if arg_type_attr in (
                            "composite_arg",
                            "batch_arg",
                            "batch_list_arg",
                        ):
                            has_nested_composite = True
                            continue
                        if not isinstance(arg_i.value, str):
                            has_nested_composite = True
                            continue

                        arg_info = get_arg_from_string(arg_i.value)
                        if arg_info["arg"]:
                            # Use correct type for mock value based on format specifier
                            arg_type = arg_info.get("arg_type", "str")
                            if arg_type == "int":
                                mock_args[arg_i.key] = 1  # Mock integer
                            elif arg_type == "float":
                                mock_args[arg_i.key] = 1.0  # Mock float
                            else:
                                mock_args[arg_i.key] = arg_info[
                                    "arg"
                                ].upper()  # Mock string

                # Skip results() validation for nested composite/batch args
                # We can't build proper mock data without running the actual pipeline
                if has_nested_composite:
                    return

                # Try to get results - this will fail if result_key doesn't exist
                if mock_args:
                    # The key itself was already checked above via introspect.
                    # results() is still exercised here so that a broken
                    # results section raises and is reported below.
                    cache_key = f"{snippet_name}:{sorted(mock_args.items())}"
                    if cache_key not in self._results_cache:
                        snippet_module = copy(
                            self.pype_snippets_modules[snippet_name]
                        )
                        self._results_cache[cache_key] = snippet_module.results(
                            mock_args
                        )

            except SnippetResultsTemplateSobstitutionError as e:
                line = self._get_line_nr(
                    snippet_name, in_step=step_id, in_arg=arg_key
                )
                self._add_diagnostic(
                    DiagnosticSeverity.ERROR,
                    line,
                    0,
                    10,
                    f"Template substitution error in composite argument '{arg_key}': {e}",
                    "snippet-template-error",
                )

            except SnippetResultsArgumentError as e:
                line = self._get_line_nr(
                    snippet_name, in_step=step_id, in_arg=arg_key
                )
                self._add_diagnostic(
                    DiagnosticSeverity.ERROR,
                    line,
                    0,
                    10,
                    f"Argument error in composite argument '{arg_key}': {e}",
                    "snippet-results-error",
                )

            except Exception as e:
                line = self._get_line_nr(
                    snippet_name, in_step=step_id, in_arg=arg_key
                )
                self._add_diagnostic(
                    DiagnosticSeverity.ERROR,
                    line,
                    0,
                    10,
                    f"Failed to parse the composite arguments: {e}",
                    "composite-argument-error",
                )

        except Exception as e:
            line = self._get_line_nr(arg_key, in_step=step_id)
            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                line,
                0,
                10,
                f"Error validating composite argument '{arg_key}' in item '{item_name}': {e}",
                "composite-arg-validation-error",
            )

    def validate(self, file_path: Path) -> ValidationResult:
        """Validate a pipeline file.

        Args:
            file_path: Path to the pipeline file to validate

        Returns:
            ValidationResult with diagnostics
        """
        # Reset state for fresh validation. self.pipeline must be cleared too:
        # a single validator instance is reused for every file in
        # `pype validate all`, and _load_pipeline below only parses when it is
        # None, so leaving it set makes every later file be validated against
        # the first file's pipeline.
        self.diagnostics = []
        self.file_lines = []
        self.pipeline = None
        self._snippet_args_cache = {}
        self._results_cache = {}

        # Load file for line number lookup
        try:
            self._load_file_lines(file_path)
        except IOError as e:
            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                0,
                0,
                10,
                f"Failed to read file: {e}",
                "file-read-error",
            )
            return ValidationResult(
                file_path, "pipeline", self.diagnostics, False
            )

        # Load pipeline (handles exceptions internally)
        if self.pipeline is None:
            self._load_pipeline(file_path)

        snippets_descriptions = {}
        for snippet_name, snippet_module in self.pype_snippets_modules.items():
            snippets_descriptions[snippet_name] = snippet_module_description(
                snippet_module
            )
        # Validate pipeline items if loaded successfully
        self._validate_pipeline_items()

        is_valid = not any(
            d.severity == DiagnosticSeverity.ERROR for d in self.diagnostics
        )
        result = ValidationResult(
            file_path,
            "pipeline",
            self.diagnostics,
            is_valid,
            available_snippets=snippets_descriptions,
        )

        # Extract pipeline arguments for completions
        if self.pipeline:
            result.parsed_pipeline_arguments = (
                self._extract_pipeline_arguments()
            )

        return result
