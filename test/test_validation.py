"""Tests for the validation module.

Tests cover:
- Core data structures (Diagnostic, Location, ValidationResult, etc.)
- Parsers (MarkdownSectionParser, VariableTracker, CodeChunkHeaderParser, IODeclarationParser)
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pype.lsp.handlers.diagnostics import DiagnosticsHandler
from pype.utils.snippets import find_unescaped_percent
from pype.validation.core import (
    Diagnostic,
    DiagnosticSeverity,
    Location,
    ParsedSection,
    ValidationContext,
    ValidationResult,
    VariableInfo,
)
from pype.validation.parsers import (
    CodeChunkHeaderParser,
    IODeclarationParser,
    MarkdownSectionParser,
    VariableTracker,
)
from pype.validation.snippet_validator import SnippetValidator


class TestLocation(unittest.TestCase):
    """Tests for Location dataclass."""

    def test_basic_location(self):
        loc = Location(line=5, start_char=10, end_char=20)
        self.assertEqual(loc.line, 5)
        self.assertEqual(loc.start_char, 10)
        self.assertEqual(loc.end_char, 20)


class TestDiagnostic(unittest.TestCase):
    """Tests for Diagnostic dataclass."""

    def test_basic_diagnostic(self):
        loc = Location(0, 0, 10)
        diag = Diagnostic(
            severity=DiagnosticSeverity.ERROR,
            location=loc,
            message="Test error message",
            code="test-error",
        )
        self.assertEqual(diag.severity, DiagnosticSeverity.ERROR)
        self.assertEqual(diag.message, "Test error message")
        self.assertEqual(diag.code, "test-error")

    def test_to_dict(self):
        loc = Location(5, 10, 20)
        diag = Diagnostic(
            severity=DiagnosticSeverity.WARNING,
            location=loc,
            message="Warning message",
            code="test-warning",
            suggestion="Fix this",
        )
        d = diag.to_dict()
        self.assertEqual(d["severity"], "warning")
        self.assertEqual(d["line"], 5)
        self.assertEqual(d["start_char"], 10)
        self.assertEqual(d["end_char"], 20)
        self.assertEqual(d["message"], "Warning message")
        self.assertEqual(d["code"], "test-warning")
        self.assertEqual(d["suggestion"], "Fix this")

    def test_optional_fields(self):
        loc = Location(0, 0, 10)
        diag = Diagnostic(
            severity=DiagnosticSeverity.INFO,
            location=loc,
            message="Info message",
        )
        self.assertIsNone(diag.code)
        self.assertIsNone(diag.suggestion)


class TestDiagnosticSeverity(unittest.TestCase):
    """Tests for DiagnosticSeverity enum."""

    def test_severity_values(self):
        self.assertEqual(DiagnosticSeverity.ERROR.value, "error")
        self.assertEqual(DiagnosticSeverity.WARNING.value, "warning")
        self.assertEqual(DiagnosticSeverity.INFO.value, "info")


class TestValidationResult(unittest.TestCase):
    """Tests for ValidationResult dataclass."""

    def test_basic_result(self):
        result = ValidationResult(
            file_path=Path("/test/file.md"), file_type="snippet"
        )
        self.assertEqual(result.file_path, Path("/test/file.md"))
        self.assertEqual(result.file_type, "snippet")
        self.assertTrue(result.is_valid)
        self.assertEqual(result.diagnostics, [])

    def test_is_valid_with_error(self):
        loc = Location(0, 0, 10)
        diag = Diagnostic(
            severity=DiagnosticSeverity.ERROR, location=loc, message="Error"
        )
        result = ValidationResult(
            file_path=Path("/test/file.md"),
            file_type="snippet",
            diagnostics=[diag],
        )
        self.assertFalse(result.is_valid)

    def test_is_valid_with_warning_only(self):
        loc = Location(0, 0, 10)
        diag = Diagnostic(
            severity=DiagnosticSeverity.WARNING, location=loc, message="Warning"
        )
        result = ValidationResult(
            file_path=Path("/test/file.md"),
            file_type="snippet",
            diagnostics=[diag],
        )
        self.assertTrue(result.is_valid)

    def test_to_dict(self):
        result = ValidationResult(
            file_path=Path("/test/file.md"),
            file_type="pipeline",
            parsed_arguments={"input": "Input file"},
        )
        d = result.to_dict()
        self.assertEqual(d["file_path"], "/test/file.md")
        self.assertEqual(d["file_type"], "pipeline")
        self.assertTrue(d["is_valid"])
        self.assertEqual(d["parsed_arguments"], {"input": "Input file"})


class TestParsedSection(unittest.TestCase):
    """Tests for ParsedSection dataclass."""

    def test_basic_section(self):
        section = ParsedSection(
            name="description",
            content="This is a description",
            start_line=0,
            end_line=2,
        )
        self.assertEqual(section.name, "description")
        self.assertEqual(section.content, "This is a description")
        self.assertEqual(section.start_line, 0)
        self.assertEqual(section.end_line, 2)


class TestVariableInfo(unittest.TestCase):
    """Tests for VariableInfo dataclass."""

    def test_basic_variable_info(self):
        var = VariableInfo(name="input_file")
        self.assertEqual(var.name, "input_file")
        self.assertEqual(var.locations, [])

    def test_with_locations(self):
        loc1 = Location(1, 5, 10)
        loc2 = Location(3, 20, 25)
        var = VariableInfo(name="output", locations=[loc1, loc2])
        self.assertEqual(len(var.locations), 2)
        self.assertEqual(var.locations[0].line, 1)
        self.assertEqual(var.locations[1].line, 3)


class TestMarkdownSectionParser(unittest.TestCase):
    """Tests for MarkdownSectionParser."""

    def test_parse_simple_sections(self):
        content = """# Title

## description
This is a description

## arguments
1. input
"""
        sections = MarkdownSectionParser.parse_sections(content)
        self.assertIn("description", sections)
        self.assertIn("arguments", sections)
        self.assertIn("description", sections["description"].content)
        self.assertIn("1. input", sections["arguments"].content)

    def test_ignores_headers_in_code_blocks(self):
        content = """## description
Some text

## snippet
```
## this is not a section
print("hello")
```
"""
        sections = MarkdownSectionParser.parse_sections(content)
        self.assertEqual(len(sections), 2)
        self.assertIn("description", sections)
        self.assertIn("snippet", sections)
        # The ## inside code block should not create a new section
        self.assertNotIn("this is not a section", sections)

    def test_empty_content(self):
        sections = MarkdownSectionParser.parse_sections("")
        self.assertEqual(sections, {})

    def test_section_line_numbers(self):
        content = """## first
Line 1

## second
Line 2
"""
        sections = MarkdownSectionParser.parse_sections(content)
        self.assertEqual(sections["first"].start_line, 0)
        self.assertEqual(sections["second"].start_line, 3)

    def test_parse_code_chunks(self):
        content = """Some text

```
@python, main
print("hello")
```

```
@bash, setup
echo "setup"
```
"""
        chunks = MarkdownSectionParser.parse_code_chunks(content)
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0]["header"], "@python, main")
        self.assertIn("print", chunks[0]["code"])
        self.assertEqual(chunks[1]["header"], "@bash, setup")

    def test_parse_code_chunks_with_empty_code(self):
        content = """```
@python, empty
```
"""
        chunks = MarkdownSectionParser.parse_code_chunks(content)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0]["code"], "")


class TestVariableTracker(unittest.TestCase):
    """Tests for VariableTracker."""

    def test_find_string_variable(self):
        content = 'output = "%(output_file)s"'
        variables = VariableTracker.find_variables(content)
        self.assertIn("output_file", variables)
        self.assertEqual(len(variables["output_file"].locations), 1)

    def test_find_int_variable(self):
        content = "count = %(num_threads)i"
        variables = VariableTracker.find_variables(content)
        self.assertIn("num_threads", variables)

    def test_find_float_variable(self):
        content = "threshold = %(min_score)f"
        variables = VariableTracker.find_variables(content)
        self.assertIn("min_score", variables)

    def test_multiple_occurrences(self):
        content = """line1: %(var)s
line2: %(var)s
line3: %(var)s"""
        variables = VariableTracker.find_variables(content)
        self.assertEqual(len(variables["var"].locations), 3)
        self.assertEqual(variables["var"].locations[0].line, 0)
        self.assertEqual(variables["var"].locations[1].line, 1)
        self.assertEqual(variables["var"].locations[2].line, 2)

    def test_multiple_variables(self):
        content = "%(input)s -> %(output)s"
        variables = VariableTracker.find_variables(content)
        self.assertIn("input", variables)
        self.assertIn("output", variables)

    def test_no_variables(self):
        content = "no variables here"
        variables = VariableTracker.find_variables(content)
        self.assertEqual(variables, {})

    def test_get_defined_variables(self):
        arguments_section = """1. input_file
   help: Input file path
   type: str

2. output_dir
   help: Output directory
   type: str
"""
        defined = VariableTracker.get_defined_variables(arguments_section)
        self.assertIn("input_file", defined)
        self.assertIn("output_dir", defined)
        self.assertEqual(len(defined), 2)

    def test_get_defined_variables_empty(self):
        defined = VariableTracker.get_defined_variables("")
        self.assertEqual(defined, set())


class TestCodeChunkHeaderParserSnippet(unittest.TestCase):
    """Tests for CodeChunkHeaderParser.parse_snippet_chunk_header."""

    def test_basic_header(self):
        result = CodeChunkHeaderParser.parse_snippet_chunk_header(
            "@python, main"
        )
        self.assertTrue(result["is_valid"])
        self.assertEqual(result["interpreter"], "python")
        self.assertEqual(result["chunk_name"], "main")
        self.assertEqual(result["errors"], [])

    def test_header_with_options(self):
        result = CodeChunkHeaderParser.parse_snippet_chunk_header(
            "@bash, setup, namespace=samtools"
        )
        self.assertTrue(result["is_valid"])
        self.assertEqual(result["interpreter"], "bash")
        self.assertEqual(result["chunk_name"], "setup")
        self.assertEqual(result["options"]["namespace"], "samtools")

    def test_missing_at_symbol(self):
        result = CodeChunkHeaderParser.parse_snippet_chunk_header(
            "python, main"
        )
        self.assertFalse(result["is_valid"])
        self.assertIn("start with @", result["errors"][0])

    def test_missing_chunk_name(self):
        result = CodeChunkHeaderParser.parse_snippet_chunk_header("@python")
        self.assertFalse(result["is_valid"])
        self.assertIn("chunk_name", result["errors"][0])

    def test_invalid_chunk_name(self):
        result = CodeChunkHeaderParser.parse_snippet_chunk_header(
            "@python, 123invalid"
        )
        self.assertFalse(result["is_valid"])
        self.assertIn("Invalid chunk name", result["errors"][0])

    def test_invalid_option_format(self):
        result = CodeChunkHeaderParser.parse_snippet_chunk_header(
            "@python, main, invalid_option"
        )
        self.assertFalse(result["is_valid"])
        self.assertIn("Invalid option format", result["errors"][0])


class TestCodeChunkHeaderParserResults(unittest.TestCase):
    """Tests for CodeChunkHeaderParser.parse_results_chunk_header."""

    def test_json_parser(self):
        result = CodeChunkHeaderParser.parse_results_chunk_header(
            "@python, json"
        )
        self.assertTrue(result["is_valid"])
        self.assertEqual(result["interpreter"], "python")
        self.assertEqual(result["parser_format"], "json")
        self.assertTrue(result["check_results"])

    def test_yaml_parser(self):
        result = CodeChunkHeaderParser.parse_results_chunk_header(
            "@python, yaml"
        )
        self.assertTrue(result["is_valid"])
        self.assertEqual(result["parser_format"], "yaml")

    def test_invalid_parser_format(self):
        result = CodeChunkHeaderParser.parse_results_chunk_header(
            "@python, xml"
        )
        self.assertFalse(result["is_valid"])
        self.assertIn("Invalid parser format", result["errors"][0])

    def test_check_results_false(self):
        result = CodeChunkHeaderParser.parse_results_chunk_header(
            "@python, json, false"
        )
        self.assertTrue(result["is_valid"])
        self.assertFalse(result["check_results"])

    def test_check_results_explicit(self):
        result = CodeChunkHeaderParser.parse_results_chunk_header(
            "@python, json, check_results=false"
        )
        self.assertTrue(result["is_valid"])
        self.assertFalse(result["check_results"])

    def test_missing_format(self):
        result = CodeChunkHeaderParser.parse_results_chunk_header("@python")
        self.assertFalse(result["is_valid"])
        self.assertIn("parser_format", result["errors"][0])


class TestCodeChunkHeaderParserName(unittest.TestCase):
    """Tests for CodeChunkHeaderParser.parse_name_chunk_header."""

    def test_with_interpreter(self):
        result = CodeChunkHeaderParser.parse_name_chunk_header("@python")
        self.assertTrue(result["is_valid"])
        self.assertEqual(result["interpreter"], "python")

    def test_default_interpreter(self):
        result = CodeChunkHeaderParser.parse_name_chunk_header("")
        self.assertTrue(result["is_valid"])
        self.assertEqual(result["interpreter"], "/bin/sh")

    def test_without_at_symbol(self):
        result = CodeChunkHeaderParser.parse_name_chunk_header("bash")
        self.assertTrue(result["is_valid"])
        self.assertEqual(result["interpreter"], "bash")


class TestIODeclarationParser(unittest.TestCase):
    """Tests for IODeclarationParser."""

    def test_parse_input(self):
        content = "> _input_: input_file"
        inputs, outputs = IODeclarationParser.parse_io_declarations(content)
        self.assertEqual(inputs, ["input_file"])
        self.assertEqual(outputs, [])

    def test_parse_output(self):
        content = "> _output_: output_file"
        inputs, outputs = IODeclarationParser.parse_io_declarations(content)
        self.assertEqual(inputs, [])
        self.assertEqual(outputs, ["output_file"])

    def test_parse_multiple_variables(self):
        content = "> _input_: file1 file2 file3"
        inputs, outputs = IODeclarationParser.parse_io_declarations(content)
        self.assertEqual(inputs, ["file1", "file2", "file3"])

    def test_parse_with_wildcards(self):
        content = "> _input_: input_file*"
        inputs, outputs = IODeclarationParser.parse_io_declarations(content)
        self.assertEqual(inputs, ["input_file"])

    def test_parse_with_tilde_wildcard(self):
        content = "> _output_: output_dir~"
        inputs, outputs = IODeclarationParser.parse_io_declarations(content)
        self.assertEqual(outputs, ["output_dir"])

    def test_parse_both(self):
        content = """> _input_: input1 input2
> _output_: output1"""
        inputs, outputs = IODeclarationParser.parse_io_declarations(content)
        self.assertEqual(inputs, ["input1", "input2"])
        self.assertEqual(outputs, ["output1"])

    def test_parse_without_blockquote(self):
        content = "_input_: input_file"
        inputs, outputs = IODeclarationParser.parse_io_declarations(content)
        self.assertEqual(inputs, ["input_file"])

    def test_empty_content(self):
        inputs, outputs = IODeclarationParser.parse_io_declarations("")
        self.assertEqual(inputs, [])
        self.assertEqual(outputs, [])


class TestValidationContext(unittest.TestCase):
    """Tests for ValidationContext dataclass."""

    def test_default_workspace_root(self):
        # ValidationContext defaults to cwd, but we can test the structure
        context = ValidationContext(
            workspace_root=Path("/test"),
            snippet_paths=[Path("/test/snippet.md")],
            profile_paths=[],
            pipeline_paths=[],
        )
        self.assertEqual(context.workspace_root, Path("/test"))
        self.assertEqual(len(context.snippet_paths), 1)

    def test_get_available_profile_names(self):
        context = ValidationContext(
            workspace_root=Path("/test"),
            snippet_paths=[],
            profile_paths=[],
            pipeline_paths=[],
            loaded_profiles={"profile1": {}, "profile2": {}},
        )
        names = context.get_available_profile_names()
        self.assertEqual(names, {"profile1", "profile2"})

    def test_get_available_snippet_names(self):
        context = ValidationContext(
            workspace_root=Path("/test"),
            snippet_paths=[],
            profile_paths=[],
            pipeline_paths=[],
            loaded_snippets={"snippet1": {}, "snippet2": {}},
        )
        names = context.get_available_snippet_names()
        self.assertEqual(names, {"snippet1", "snippet2"})

    def test_clear_cache(self):
        context = ValidationContext(
            workspace_root=Path("/test"),
            snippet_paths=[],
            profile_paths=[],
            pipeline_paths=[],
            loaded_profiles={"p": {}},
            loaded_snippets={"s": {}},
        )
        context.clear_cache()
        self.assertEqual(context.loaded_profiles, {})
        self.assertEqual(context.loaded_snippets, {})


if __name__ == "__main__":
    unittest.main()


class TestUnescapedPercentDetection(unittest.TestCase):
    """A literal '%' in a code chunk must be escaped as '%%'.

    Chunks are rendered with Python %-formatting, so an unescaped percent
    fails at run time with an opaque "unsupported format character" message.
    The same locator backs the runtime error and the validator diagnostic.
    """

    def test_valid_template_variable_is_not_flagged(self):
        self.assertIsNone(find_unescaped_percent("echo '%(output)s'"))

    def test_escaped_percent_is_not_flagged(self):
        self.assertIsNone(find_unescaped_percent("date +%%Y%%m%%d"))

    def test_mixed_valid_usage_is_not_flagged(self):
        code = "printf '%%.2f\\n' 1.5 > '%(output)s'"
        self.assertIsNone(find_unescaped_percent(code))

    def test_bare_percent_is_flagged_with_position(self):
        code = "echo hi\nstamp=$(date +%Y%m%d)\necho done"
        located = find_unescaped_percent(code)
        self.assertIsNotNone(located)
        line_nr, line, column = located
        self.assertEqual(2, line_nr)
        self.assertEqual("stamp=$(date +%Y%m%d)", line)
        self.assertEqual("%", line[column], "column must point at the '%'")

    def test_all_conversion_types_accepted(self):
        for conv in "diouxXeEfFgGcrsa":
            code = "echo '%%(v)%s'" % conv
            self.assertIsNone(
                find_unescaped_percent(code),
                "conversion %%(v)%s should be recognised" % conv,
            )

    def test_percent_not_forming_a_variable_is_flagged(self):
        # '%(name)' without a conversion character is not valid formatting
        self.assertIsNotNone(find_unescaped_percent("echo '%(output)'"))

    def test_shell_parameter_expansion_is_flagged(self):
        # ${var%suffix} is a very common source of this mistake
        located = find_unescaped_percent("name=${file%.txt}")
        self.assertIsNotNone(located)
        self.assertEqual(1, located[0])


class TestDottedDependencyResolvesWithoutEnv(unittest.TestCase):
    """A dotted dep must resolve from the file's own module root.

    `pype validate` and the LSP infer PYPE_MODULES from the file being
    validated, but __config__ binds PYPE_PIPELINES at import, before that
    inference happens, so the sub-pipeline of a dotted dependency was reported
    unresolvable whenever no PYPE_* variable was set.

    This runs in a subprocess because test/__init__.py exports PYPE_PIPELINES
    for the whole suite, which is exactly the condition that hides the bug.
    """

    repo_root = Path(__file__).parents[1]
    fixture = "test/data/pipelines/batch_align_dotted_test.yaml"

    def _validate(self, **env):
        clean = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("PYPE_")
        }
        clean.update(env)
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pype.commands",
                "validate",
                "pipeline",
                self.fixture,
            ],
            cwd=self.repo_root,
            env=clean,
            capture_output=True,
            text=True,
        ).stdout

    def test_sub_pipeline_is_resolved(self):
        self.assertNotIn("Invalid dependency", self._validate())

    def test_a_configured_root_still_wins(self):
        # An explicit root that holds neither the snippets nor the
        # sub-pipeline must be used as given, not replaced by the file's
        # location.
        output = self._validate(PYPE_MODULES=str(self.repo_root / "test"))
        self.assertIn("ERROR", output)


class TestQuotedEmptyDefault(unittest.TestCase):
    """default: '' is not empty: argument defaults are taken as written, so
    the value is the two characters ''. Bound as an input it broke the
    container run; the warning says what to write instead."""

    SNIPPET = """# t

## description

t

## requirements

```yaml
ncpu: 1
time: '00:01:00'
mem: 1gb
```

## results

```bash
@/bin/sh, yaml

echo 'out: %(output)s'
```

## arguments

1. output/o
    - help: output
    - type: str
    - required: true
2. single/s
    - help: quoted single
    - type: str
    - default: ''
3. double/d
    - help: quoted double
    - type: str
    - default: ""
4. bare/b
    - help: real empty string
    - type: str
    - default:
5. unset/u
    - help: reads None
    - type: str

## snippet

> _output_: output

```bash
@/bin/sh, run

echo %(single)s %(double)s %(bare)s %(unset)s > %(output)s
```
"""

    def test_quoted_defaults_warn_with_a_suggestion(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "t.md"
            path.write_text(self.SNIPPET)
            context = ValidationContext(workspace_root=Path(d), snippet_paths=[path])
            result = SnippetValidator(context).validate(path)
        found = [x for x in result.diagnostics if x.code == "quoted-empty-default"]
        lines = self.SNIPPET.split("\n")
        self.assertEqual(
            [lines[x.location.line].strip() for x in found],
            ["- default: ''", '- default: ""'],
        )
        self.assertTrue(all(x.severity == DiagnosticSeverity.WARNING for x in found))
        self.assertIn("Leave the default out", found[0].suggestion)

    def test_the_editor_shows_the_suggestion(self):
        diag = Diagnostic(
            DiagnosticSeverity.WARNING, Location(3, 0, 50), "msg", "c", "fix"
        )
        lsp = DiagnosticsHandler._convert_diagnostic(None, diag)
        self.assertEqual(lsp.message, "msg\n→ fix")
