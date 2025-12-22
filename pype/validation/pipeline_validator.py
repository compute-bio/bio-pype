"""Pipeline validation implementation.

Validates bio_pype YAML pipeline configurations (API 2.1.0 only).
Uses the Pipeline class for all structural validation via exceptions.
"""

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from pype.__config__ import reload_pype_snippets
from pype.exceptions import (
    PipelineError,
    PipelineItemError,
    PipelineVersionError,
    SnippetNotFoundError,
    SnippetResultsArgumentError,
    SnippetResultsTemplateSobstitutionError,
)
from pype.utils.arguments import get_arg_from_string
from pype.utils.pipeline import Pipeline
from pype.utils.snippets import snippets_modules_list
from pype.validation.context import WorkspaceIndex
from pype.validation.core import (
    Diagnostic,
    DiagnosticSeverity,
    Location,
    ValidationContext,
    ValidationResult,
)


class PipelineValidator:
    """Validator for bio_pype YAML pipelines (API 2.1.0 only).

    Validates:
    - YAML syntax and structure
    - API version (2.1.0 only)
    - Pipeline structure (steps, info section)
    - Item types and required fields
    - Snippet/pipeline references
    - All validation via Pipeline class exceptions
    """

    VALID_APIS = {"2.1.0", "2.0.0"}

    def __init__(self, context: ValidationContext) -> None:
        """Initialize pipeline validator.

        Args:
            context: ValidationContext for workspace information
        """
        self.context = context
        self.diagnostics: List[Diagnostic] = []
        self.pipeline: Optional[Pipeline] = None
        self.file_lines: List[str] = []
        self.workspace_index = WorkspaceIndex(self.context)
        self.pype_snippets_modules: Optional[dict] = None

    def validate(self, file_path: Path) -> ValidationResult:
        """Validate a pipeline file.

        Args:
            file_path: Path to the pipeline file to validate

        Returns:
            ValidationResult with diagnostics
        """
        self.diagnostics = []
        self.pipeline = None

        # Load file into memory for line number lookup
        try:
            with open(file_path, "r") as f:
                self.file_lines = f.readlines()
        except Exception as e:
            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                0,
                0,
                10,
                f"Failed to read file: {e}",
                "file-read-error",
            )
            return ValidationResult(file_path, "pipeline", self.diagnostics, False)

        # Load pipeline - all validation happens via exceptions
        self._load_pipeline(file_path)

        is_valid = not any(
            d.severity == DiagnosticSeverity.ERROR for d in self.diagnostics
        )
        return ValidationResult(file_path, "pipeline", self.diagnostics, is_valid)

    def _add_diagnostic(
        self,
        severity: DiagnosticSeverity,
        line: int,
        start_char: int,
        end_char: int,
        message: str,
        code: str,
    ) -> None:
        """Add a diagnostic to the list.

        Args:
            severity: Diagnostic severity level
            line: Line number (0-based)
            start_char: Starting character position
            end_char: Ending character position
            message: Diagnostic message
            code: Diagnostic error code
        """
        self.diagnostics.append(
            Diagnostic(
                severity=severity,
                location=Location(line, start_char, end_char),
                message=message,
                code=code,
            )
        )

    def _load_pipeline(self, file_path: Path) -> None:
        """Load pipeline using Pipeline class. All validation via exceptions.

        Args:
            file_path: Path to pipeline file
        """
        ## import Pipeline only after setting PYPE_MODULES
        os.environ["PYPE_MODULES"] = str(file_path.parents[1])
        pype_snippets = reload_pype_snippets()
        self.pype_snippets_modules = snippets_modules_list({}, pype_snippets)
        try:
            self.pipeline = Pipeline(
                str(file_path), file_path.stem, self.pype_snippets_modules
            )
            # self.pipeline = Pipeline(str(file_path), file_path.stem)

            # Validate each pipeline item's arguments
            self._validate_pipeline_items()

        except PipelineVersionError as e:
            # API version error (catches 2.0.0, invalid versions, etc.)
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
            # Missing snippet reference
            snippet_name = e.context.get("snippet_name", "")
            line = self._get_line_nr(snippet_name)
            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                line,
                0,
                10,
                f"Snippet '{snippet_name}' not found: {e}",
                "missing-snippet",
            )

        except PipelineItemError as e:
            # Step/item configuration error
            item_name = e.context.get("item_name", "")
            line = self._get_line_nr(item_name)
            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                line,
                0,
                10,
                f"Pipeline item error: {e}",
                "pipeline-item-error",
            )

        except PipelineError as e:
            # General pipeline structure error
            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                0,
                0,
                10,
                f"Pipeline structure error: {e}",
                "pipeline-structure-error",
            )

        except Exception as e:
            # Catch-all for unexpected errors
            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                0,
                0,
                10,
                f"Failed to load pipeline: {e}",
                "pipeline-load-error",
            )

    def _validate_pipeline_items(self) -> None:
        """Validate each pipeline item's arguments and composite_args.

        Iterates through all pipeline items and validates their arguments
        by attempting to convert them to argv format. Catches specific
        exceptions to provide meaningful diagnostics.
        """
        if not self.pipeline:
            return

        for item in self.pipeline.pipelineitems:
            # Validate the item's main arguments
            self._validate_item_arguments(item)

    def _validate_item_arguments(self, item: Any) -> None:
        """Validate a single pipeline item's arguments.

        Args:
            item: PipelineItem instance to validate

        Validates:
        - Arguments defined in pipeline match snippet's argparse interface
        - Composite arguments reference valid snippets
        - Composite arguments have valid result keys

        Note: Most validation (snippet existence, basic structure) already
        happens in Pipeline/PipelineItem constructors. This method focuses
        on validating arguments against snippet interfaces and composite args.
        """
        item_type = getattr(item, "type", "unknown")

        # Only validate snippet and batch_snippet types (not pipeline types)
        if item_type in ("snippet", "batch_snippet"):
            self._validate_snippet_arguments(item)

        # Validate each argument
        for argument in item.arguments.arguments:
            # Recursively validate composite arguments
            if hasattr(argument, "type") and argument.type == "composite_arg":
                self._validate_composite_argument(argument, item)

    def _extract_snippet_arguments(
        self, snippet_module: Any, item_name: str
    ) -> Dict[str, Any]:
        """Extract expected arguments from a snippet by inspecting its parser.

        Args:
            snippet_module: The snippet module (Snippet or SnippetMd instance)
            item_name: Name of the snippet

        Returns:
            Dictionary mapping argument strings (e.g., '-i', '--input') to their actions,
            or empty dict if extraction fails
        """
        import re
        import sys
        from io import StringIO

        from pype.argparse import ArgumentParser

        # Create a temporary parser
        temp_parser = ArgumentParser(add_help=False)
        temp_subparsers = temp_parser.add_subparsers()

        snippet_parser = None

        try:
            if hasattr(snippet_module, "argparse"):
                # SnippetMd: argparse() adds arguments to the parser
                snippet_parser = snippet_module.argparse(temp_subparsers)
            else:
                # Python Snippet: Try calling with --help and capture output
                old_stdout = sys.stdout
                old_stderr = sys.stderr
                sys.stdout = StringIO()
                sys.stderr = StringIO()

                try:
                    # Create minimal dummy objects
                    class DummyLog:
                        class DummyLogger:
                            def info(self, msg):
                                pass

                            def error(self, msg):
                                pass

                            def warning(self, msg):
                                pass

                            def debug(self, msg):
                                pass

                        def __init__(self):
                            self.log = self.DummyLogger()
                            self.__path__ = "/tmp"

                    class DummyProfile:
                        def __init__(self):
                            self.files = {}
                            self.genome_build = "unknown"
                            self.programs = {}

                    dummy_log = DummyLog()
                    dummy_profile = DummyProfile()

                    # Call snippet with --help to get argument info
                    snippet_module.snippet(
                        temp_subparsers, ["--help"], dummy_profile, dummy_log
                    )
                except SystemExit:
                    # Expected when --help is used
                    pass
                finally:
                    sys.stdout = old_stdout
                    sys.stderr = old_stderr

                # Try the direct parser approach as well
                snippet_parser = snippet_module.add_parser(temp_subparsers)

        except Exception:
            # If anything fails, return empty dict
            return {}

        # Extract arguments from parser's _actions
        snippet_expected_args = {}
        if snippet_parser and hasattr(snippet_parser, "_actions"):
            for action in snippet_parser._actions:
                if hasattr(action, "option_strings") and action.option_strings:
                    for opt_string in action.option_strings:
                        snippet_expected_args[opt_string] = action

        return snippet_expected_args

    def _validate_snippet_arguments(self, item: Any) -> None:
        """Validate pipeline item arguments against snippet's argparse interface.

        Args:
            item: PipelineItem instance (must be snippet or batch_snippet type)

        Checks if the arguments defined in the pipeline item match what the
        snippet expects by inspecting the snippet's add_parser() method.
        """

        if not self.pype_snippets_modules:
            return

        item_name = getattr(item, "name", "unknown")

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

            # Get the argument keys defined in pipeline item
            pipeline_arg_keys = set()
            for argument in item.arguments.arguments:
                if hasattr(argument, "key"):
                    pipeline_arg_keys.add(argument.key)

            # Build set of required arguments
            required_args = set()
            for opt_string, action in snippet_expected_args.items():
                if getattr(action, "required", False):
                    required_args.add(opt_string)

            # Check if pipeline arguments are recognized by snippet
            for pipeline_key in pipeline_arg_keys:
                if pipeline_key not in snippet_expected_args:
                    # Try to find the specific argument line within the step
                    line = self._get_line_nr(
                        pipeline_key, in_section=f"name: {item_name}"
                    )
                    if line == 0:
                        # Fallback to finding the step itself
                        line = self._get_line_nr(item_name, context="name:")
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
            # Note: Pipeline arguments might use template variables like %(var)s
            # We check if at least one variant of each required arg is present
            for req_arg in required_args:
                # Get all option strings for this required argument
                action = snippet_expected_args[req_arg]
                option_strings = set(action.option_strings)

                # Check if any variant is provided in pipeline
                if not pipeline_arg_keys.intersection(option_strings):
                    # Find the step's arguments section for more accurate reporting
                    line = self._get_line_nr(
                        "arguments:", in_section=f"name: {item_name}"
                    )
                    if line == 0:
                        # Fallback to finding the step itself
                        line = self._get_line_nr(item_name, context="name:")
                    self._add_diagnostic(
                        DiagnosticSeverity.ERROR,
                        line,
                        0,
                        10,
                        f"Required argument missing in item '{item_name}': {option_strings}",
                        "missing-required-argument",
                    )

        except Exception as e:
            # Report validation errors - if we can't inspect the snippet's arguments,
            # there's likely a real problem that will cause runtime failures
            line = self._get_line_nr(item_name)
            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                line,
                0,
                10,
                f"Failed to validate arguments for snippet '{item_name}': {e}",
                "snippet-argument-validation-error",
            )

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
        from copy import copy

        item_name = getattr(item, "name", "unknown")
        arg_key = getattr(argument, "key", "unknown")

        # Get step_id for more accurate line number lookup
        step_id = getattr(item, "step_id", None)

        # Use the properly loaded snippets modules from pipeline context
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
                ## should return an erro that the composite arg
                # is not formatted correctly
                return

            # Check if snippet exists in the properly loaded modules
            if snippet_name not in self.pype_snippets_modules:
                # Report error at the step level
                line = self._get_line_nr(step_id) if step_id else 0
                if line == 0:
                    line = self._get_line_nr(item_name, context="name:")
                self._add_diagnostic(
                    DiagnosticSeverity.ERROR,
                    line,
                    0,
                    10,
                    f"Snippet '{snippet_name}' not found (referenced in composite argument '{arg_key}')",
                    "missing-snippet-composite",
                )
                return

            # Validate that result_key exists by calling results() with mock data
            # Use copy() like pipeline.py does
            try:
                snippet_module = copy(self.pype_snippets_modules[snippet_name])

                # Build minimal mock arguments from result_arguments
                mock_args = {}
                if hasattr(argument, "arguments"):
                    for arg_i in argument.arguments.arguments:
                        arg_info = get_arg_from_string(arg_i.value)
                        if arg_info["arg"]:
                            # Use a dummy value for validation
                            mock_args[arg_i.key] = arg_info["arg"].upper()

                # Try to get results - this will fail if result_key doesn't exist
                if mock_args:
                    results_dict = snippet_module.results(mock_args)
                    if result_key not in results_dict:
                        # Report error at the step level
                        line = self._get_line_nr(step_id) if step_id else 0
                        if line == 0:
                            line = self._get_line_nr(item_name, context="name:")
                        self._add_diagnostic(
                            DiagnosticSeverity.ERROR,
                            line,
                            0,
                            10,
                            f"Result key '{result_key}' not found in snippet '{snippet_name}'. "
                            f"Available keys: {list(results_dict.keys())} (in composite argument '{arg_key}')",
                            "invalid-result-key",
                        )

            except SnippetResultsTemplateSobstitutionError as e:
                # Template substitution error in snippet results
                line = self._get_line_nr(snippet_name)
                self._add_diagnostic(
                    DiagnosticSeverity.ERROR,
                    line,
                    0,
                    10,
                    f"Template substitution error in composite argument '{arg_key}': {e}",
                    "snippet-template-error",
                )
            except SnippetResultsArgumentError as e:
                line = self._get_line_nr(snippet_name)
                self._add_diagnostic(
                    DiagnosticSeverity.ERROR,
                    line,
                    0,
                    10,
                    f"Argument error in composite argument '{arg_key}': {e}",
                    "snippet-results-error",
                )

            except Exception as e:
                # Other errors during results() call - might be OK if snippet needs specific args
                # Don't report these as errors since we're using mock data
                line = self._get_line_nr(snippet_name)
                self._add_diagnostic(
                    DiagnosticSeverity.ERROR,
                    line,
                    0,
                    10,
                    f"Failed to parse the composite arguements: {e}",
                    "composite-argument-error",
                )

        except Exception as e:
            # Unexpected error in validation logic itself
            line = self._get_line_nr(item_name)
            self._add_diagnostic(
                DiagnosticSeverity.ERROR,
                line,
                0,
                10,
                f"Error validating composite argument '{arg_key}' in item '{item_name}': {e}",
                "composite-arg-validation-error",
            )

    def _get_line_nr(
        self,
        search_str: str,
        context: Optional[str] = None,
        after_line: int = 0,
        in_section: Optional[str] = None,
    ) -> int:
        """Find line number containing search string with context awareness.

        Args:
            search_str: String to search for in file
            context: Optional YAML key that should precede search_str on the same line
                    (e.g., "name:" to find "name: my_snippet")
            after_line: Only search after this line number (0-based)
            in_section: Optional section identifier to search within (e.g., "step_id:")

        Returns:
            Line number (0-based) or 0 if not found

        Examples:
            # Find first occurrence of "my_snippet"
            _get_line_nr("my_snippet")

            # Find "my_snippet" where line contains "name: my_snippet"
            _get_line_nr("my_snippet", context="name:")

            # Find within a specific step
            _get_line_nr("my_snippet", in_section="step_reverse:")
        """
        if not search_str:
            return 0

        # If we have a section to search within, find it first
        section_start = after_line
        section_end = len(self.file_lines)

        if in_section:
            # Find the section start
            for i, line in enumerate(self.file_lines[after_line:], start=after_line):
                if in_section in line:
                    section_start = i
                    # Find section end (next section at same or lower indent level)
                    base_indent = len(line) - len(line.lstrip())
                    for j, next_line in enumerate(
                        self.file_lines[i + 1 :], start=i + 1
                    ):
                        if next_line.strip() and not next_line.strip().startswith("#"):
                            next_indent = len(next_line) - len(next_line.lstrip())
                            if next_indent <= base_indent:
                                section_end = j
                                break
                    break

        # Search within the range
        for i, line in enumerate(
            self.file_lines[section_start:section_end], start=section_start
        ):
            if context:
                # Look for pattern like "context search_str" (e.g., "name: snippet_name")
                if context in line and search_str in line:
                    return i
            else:
                # Simple search
                if search_str in line:
                    return i

        return 0
