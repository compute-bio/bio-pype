import os
import tempfile
import unittest
from unittest.mock import MagicMock, mock_open, patch

from pype.exceptions import ArgumentError, InvalidTemplateVariableMixError
from pype.utils.arguments import (
    Argument,
    BatchFileArgument,
    BatchListArgument,
    CompositeArgument,
    ConstantArgument,
    PipelineItemArguments,
    __add_argument_by_type__,
    compose_batch_description,
    get_arg_from_string,
)


class TestComposeBatchDescription(unittest.TestCase):
    """Tests for compose_batch_description utility function."""

    def test_required_columns_only(self):
        batch_desc = {
            "required": ["sample_id", "input_file"],
            "snippet": "process_sample",
        }
        result = compose_batch_description(batch_desc, "Process samples")
        self.assertIn("Process samples", result)
        self.assertIn("sample_id", result)
        self.assertIn("input_file", result)
        self.assertIn("process_sample", result)
        self.assertIn("2 column", result)

    def test_with_optional_columns(self):
        batch_desc = {
            "required": ["sample_id"],
            "optional": ["output_dir", "threads"],
            "snippet": "run_analysis",
        }
        result = compose_batch_description(batch_desc, "Run analysis")
        self.assertIn("Run analysis", result)
        self.assertIn("sample_id", result)
        self.assertIn("output_dir", result)
        self.assertIn("threads", result)
        self.assertIn("optionally", result.lower())


class TestGetArgFromString(unittest.TestCase):
    """Tests for get_arg_from_string utility function."""

    def test_string_type(self):
        result = get_arg_from_string("%(my_var)s")
        self.assertEqual(result["arg"], "my_var")
        self.assertEqual(result["arg_type"], "str")

    def test_int_type(self):
        result = get_arg_from_string("%(count)i")
        self.assertEqual(result["arg"], "count")
        self.assertEqual(result["arg_type"], "int")

    def test_float_type(self):
        result = get_arg_from_string("%(threshold)f")
        self.assertEqual(result["arg"], "threshold")
        self.assertEqual(result["arg_type"], "float")

    def test_non_template_string(self):
        result = get_arg_from_string("static_value")
        self.assertIsNone(result["arg"])
        self.assertIsNone(result["arg_type"])

    def test_underscore_in_name(self):
        result = get_arg_from_string("%(my_long_var_name)s")
        self.assertEqual(result["arg"], "my_long_var_name")


class TestAddArgumentByType(unittest.TestCase):
    """Tests for __add_argument_by_type__ factory function."""

    def test_composite_arg(self):
        self.assertEqual(
            __add_argument_by_type__("composite_arg"), CompositeArgument
        )

    def test_batch_list_arg(self):
        self.assertEqual(
            __add_argument_by_type__("batch_list_arg"), BatchListArgument
        )

    def test_batch_file_arg(self):
        self.assertEqual(
            __add_argument_by_type__("batch_file_arg"), BatchFileArgument
        )

    def test_constant_arg(self):
        self.assertEqual(
            __add_argument_by_type__("constant_arg"), ConstantArgument
        )

    def test_argv_arg(self):
        self.assertEqual(__add_argument_by_type__("argv_arg"), Argument)

    def test_invalid_type(self):
        with self.assertRaises(ArgumentError):
            __add_argument_by_type__("invalid_type")


class TestPipelineItemArguments(unittest.TestCase):
    """Tests for PipelineItemArguments container class."""

    def test_simple_arguments(self):
        args = PipelineItemArguments()
        arguments = [
            {"prefix": "-i", "pipeline_arg": "%(input)s"},
            {"prefix": "-o", "pipeline_arg": "%(output)s"},
        ]
        for argument in arguments:
            args.add_argument(argument)
        dict_args = args.to_dict()
        dict_values = args.to_dict(
            {"input": "my_input.txt", "output": "my_output.txt"}
        )
        self.assertDictEqual(dict_args, {"-i": "%(input)s", "-o": "%(output)s"})
        self.assertDictEqual(
            dict_values, {"-i": "my_input.txt", "-o": "my_output.txt"}
        )

    def test_duplicate_prefix_single_items(self):
        """Duplicate prefixes should combine values into a list."""
        args = PipelineItemArguments()
        args.add_argument({"prefix": "-i", "pipeline_arg": "file1.txt"})
        args.add_argument({"prefix": "-i", "pipeline_arg": "file2.txt"})
        result = args.to_dict()
        self.assertEqual(result["-i"], ["file1.txt", "file2.txt"])

    def test_duplicate_prefix_list_values(self):
        """Duplicate prefixes with lists should flatten."""
        args = PipelineItemArguments()
        args.add_argument({"prefix": "-i", "pipeline_arg": ["a", "b"]})
        args.add_argument({"prefix": "-i", "pipeline_arg": ["c", "d"]})
        result = args.to_dict()
        self.assertEqual(result["-i"], ["a", "b", "c", "d"])

    def test_static_value(self):
        """Static (non-template) values should pass through unchanged."""
        args = PipelineItemArguments()
        args.add_argument({"prefix": "--threads", "pipeline_arg": 8})
        result = args.to_dict({"unused": "var"})
        self.assertEqual(result["--threads"], 8)

    def test_unset_values_left_out(self):
        """None, "None" and all-None lists are not passed (like a False
        store_true flag); False, 0 and empty lists are real values."""
        args = PipelineItemArguments()
        for prefix in ("--a", "--b", "--c", "--d", "--e", "--f", "--g"):
            args.add_argument({"prefix": prefix, "pipeline_arg": "%(" + prefix[2:] + ")s"})
        result = args.to_dict(
            {
                "a": None,
                "b": "None",
                "c": ["None"],
                "d": ["None", "x.txt"],
                "e": False,
                "f": 0,
                "g": [],
            }
        )
        self.assertEqual(
            result, {"--d": ["None", "x.txt"], "--e": False, "--f": 0, "--g": []}
        )

    def test_invalid_argument_type(self):
        args = PipelineItemArguments()
        with self.assertRaises(ArgumentError):
            args.add_argument(
                {"prefix": "-x", "pipeline_arg": "test"}, "nonexistent_type"
            )


class TestArgument(unittest.TestCase):
    """Tests for basic Argument class."""

    def test_basic_argument(self):
        arg = Argument({"prefix": "-i", "pipeline_arg": "%(input)s"})
        self.assertEqual(arg.key, "-i")
        self.assertEqual(arg.value, "%(input)s")
        self.assertEqual(arg.type, "argv_arg")
        self.assertEqual(arg.action, "store")

    def test_to_argv_no_dict(self):
        arg = Argument({"prefix": "-o", "pipeline_arg": "%(output)s"})
        result = arg.to_argv()
        self.assertEqual(result, ["-o", "%(output)s"])

    def test_to_argv_with_dict(self):
        arg = Argument({"prefix": "-i", "pipeline_arg": "%(input)s"})
        result = arg.to_argv({"input": "/path/to/file.txt"})
        self.assertEqual(result, ["-i", "/path/to/file.txt"])

    def test_to_argv_static_value(self):
        arg = Argument({"prefix": "--threads", "pipeline_arg": "8"})
        result = arg.to_argv({"other": "var"})
        self.assertEqual(result, ["--threads", "8"])

    def test_to_argv_numeric_value(self):
        arg = Argument({"prefix": "-n", "pipeline_arg": 42})
        result = arg.to_argv({})
        self.assertEqual(result, ["-n", 42])

    def test_to_argv_list_value(self):
        """Lists should pass through directly (for batch zipping)."""
        arg = Argument(
            {"prefix": "-i", "pipeline_arg": ["file1.txt", "file2.txt"]}
        )
        result = arg.to_argv({"unused": "var"})
        self.assertEqual(result, ["-i", ["file1.txt", "file2.txt"]])

    def test_store_false_action(self):
        arg = Argument(
            {
                "prefix": "--no-cache",
                "pipeline_arg": "%(use_cache)s",
                "action": "store_false",
            }
        )
        result = arg.to_argv({"use_cache": True})
        self.assertEqual(result, ["--no-cache", False])

    def test_custom_nargs(self):
        arg = Argument(
            {"prefix": "-i", "pipeline_arg": "%(input)s", "nargs": "+"}
        )
        self.assertEqual(arg.nargs, "+")


class TestArgumentTemplateValidation(unittest.TestCase):
    """Tests for Argument template validation logic."""

    def test_pure_template_valid(self):
        """Pure template variable should be valid."""
        arg = Argument({"prefix": "-i", "pipeline_arg": "%(input)s"})
        self.assertEqual(arg.value, "%(input)s")

    def test_static_string_valid(self):
        """Static string without templates should be valid."""
        arg = Argument({"prefix": "-x", "pipeline_arg": "static_value"})
        self.assertEqual(arg.value, "static_value")

    def test_numeric_value_valid(self):
        """Numeric values should be valid."""
        arg = Argument({"prefix": "-n", "pipeline_arg": 123})
        self.assertEqual(arg.value, 123)

    def test_template_with_prefix_invalid(self):
        """Template with prefix should raise error."""
        with self.assertRaises(InvalidTemplateVariableMixError):
            Argument({"prefix": "-i", "pipeline_arg": "prefix_%(var)s"})

    def test_template_with_suffix_invalid(self):
        """Template with suffix should raise error."""
        with self.assertRaises(InvalidTemplateVariableMixError):
            Argument({"prefix": "-o", "pipeline_arg": "%(var)s_suffix"})

    def test_multiple_templates_joined_invalid(self):
        """Multiple templates joined with non-space should raise error."""
        with self.assertRaises(InvalidTemplateVariableMixError):
            Argument({"prefix": "-x", "pipeline_arg": "%(var1)s_%(var2)s"})

    def test_multiple_templates_space_separated_valid(self):
        """Multiple templates separated by space should be valid."""
        arg = Argument({"prefix": "-i", "pipeline_arg": "%(var1)s %(var2)s"})
        self.assertEqual(arg.value, "%(var1)s %(var2)s")


class TestBatchFileArgument(unittest.TestCase):
    """Tests for BatchFileArgument class."""

    def test_to_argv_no_dict(self):
        arg = BatchFileArgument(
            {"prefix": "batch", "pipeline_arg": "%(batch_file)s"}
        )
        result = arg.to_argv()
        self.assertIsNone(result)

    def test_to_argv_parses_file(self):
        """BatchFileArgument should parse TSV file into list of dicts."""
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".tsv", delete=False
        ) as f:
            f.write("sample_id\tinput_file\n")
            f.write("sample1\tfile1.txt\n")
            f.write("sample2\tfile2.txt\n")
            temp_path = f.name

        try:
            arg = BatchFileArgument(
                {"prefix": "batch", "pipeline_arg": temp_path}
            )
            result = arg.to_argv({"unused": "var"})
            expected = [
                {"sample_id": "sample1", "input_file": "file1.txt"},
                {"sample_id": "sample2", "input_file": "file2.txt"},
            ]
            self.assertEqual(result, expected)
        finally:
            os.unlink(temp_path)

    def test_to_argv_with_template_path(self):
        """BatchFileArgument should substitute pure template path."""
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".tsv", delete=False
        ) as f:
            f.write("id\n")
            f.write("1\n")
            temp_path = f.name

        try:
            # Use pure template variable (realistic usage)
            arg = BatchFileArgument(
                {"prefix": "batch", "pipeline_arg": "%(batch_file)s"}
            )
            result = arg.to_argv({"batch_file": temp_path})
            self.assertEqual(result, [{"id": "1"}])
        finally:
            os.unlink(temp_path)

    def test_columns_list_filters(self):
        """List form of 'columns' keeps only listed columns, unchanged."""
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".tsv", delete=False
        ) as f:
            f.write("--sample-name\t--f1\t--f2\t--out\n")
            f.write("s1\tr1.fq\tr2.fq\tout.bam\n")
            temp_path = f.name

        try:
            arg = BatchFileArgument(
                {
                    "prefix": "batch",
                    "pipeline_arg": temp_path,
                    "columns": ["--f1", "--f2"],
                }
            )
            result = arg.to_argv({"unused": "var"})
            self.assertEqual(result, [{"--f1": "r1.fq", "--f2": "r2.fq"}])
        finally:
            os.unlink(temp_path)

    def test_columns_dict_renames_and_filters(self):
        """Dict form of 'columns' keeps only listed source columns and renames them."""
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".tsv", delete=False
        ) as f:
            f.write("--fastq1\t--fastq2\t--out\n")
            f.write("r1.fq\tr2.fq\tout.bam\n")
            temp_path = f.name

        try:
            arg = BatchFileArgument(
                {
                    "prefix": "batch",
                    "pipeline_arg": temp_path,
                    "columns": {"--fastq1": "--f1", "--fastq2": "--f2"},
                }
            )
            result = arg.to_argv({"unused": "var"})
            self.assertEqual(result, [{"--f1": "r1.fq", "--f2": "r2.fq"}])
        finally:
            os.unlink(temp_path)

    def test_columns_dict_redundant_source_aliases(self):
        """Multiple source keys may map to the same target; whichever is present is used."""
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".tsv", delete=False
        ) as f:
            f.write("-1\t-2\n")
            f.write("r1.fq\tr2.fq\n")
            temp_path = f.name

        try:
            arg = BatchFileArgument(
                {
                    "prefix": "batch",
                    "pipeline_arg": temp_path,
                    "columns": {
                        "--fastq1": "--f1",
                        "-1": "--f1",
                        "--fastq2": "--f2",
                        "-2": "--f2",
                    },
                }
            )
            result = arg.to_argv({"unused": "var"})
            self.assertEqual(result, [{"--f1": "r1.fq", "--f2": "r2.fq"}])
        finally:
            os.unlink(temp_path)

    def test_columns_no_match_raises(self):
        """If none of the batch file's columns match 'columns', raise a clear error."""
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".tsv", delete=False
        ) as f:
            f.write("--sample-name\t--out\n")
            f.write("s1\tout.bam\n")
            temp_path = f.name

        try:
            arg = BatchFileArgument(
                {
                    "prefix": "batch",
                    "pipeline_arg": temp_path,
                    "columns": ["--f1", "--f2"],
                }
            )
            with self.assertRaises(ArgumentError) as ctx:
                arg.to_argv({"unused": "var"})
            self.assertIn("--f1", str(ctx.exception))
            self.assertIn(temp_path, str(ctx.exception))
        finally:
            os.unlink(temp_path)

    def test_no_columns_unfiltered(self):
        """Without 'columns', all columns pass through unchanged (default behavior)."""
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".tsv", delete=False
        ) as f:
            f.write("--sample-name\t--f1\t--f2\t--out\n")
            f.write("s1\tr1.fq\tr2.fq\tout.bam\n")
            temp_path = f.name

        try:
            arg = BatchFileArgument(
                {"prefix": "batch", "pipeline_arg": temp_path}
            )
            result = arg.to_argv({"unused": "var"})
            self.assertEqual(
                result,
                [
                    {
                        "--sample-name": "s1",
                        "--f1": "r1.fq",
                        "--f2": "r2.fq",
                        "--out": "out.bam",
                    }
                ],
            )
        finally:
            os.unlink(temp_path)


class TestBatchListArgument(unittest.TestCase):
    """Tests for BatchListArgument class."""

    def test_inline_list_mode(self):
        """Legacy inline list format: list of dicts."""
        arg = BatchListArgument(
            {
                "prefix": "batch",
                "pipeline_arg": [
                    {"--input": "file1.txt", "--output": "out1.txt"},
                    {"--input": "file2.txt", "--output": "out2.txt"},
                ],
            }
        )
        self.assertEqual(arg.mode, "inline_list")
        result = arg.to_argv({"unused": "var"})
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["--input"], "file1.txt")
        self.assertEqual(result[1]["--output"], "out2.txt")

    def test_dict_args_mode_scalars(self):
        """Dict format with all scalar values."""
        arg = BatchListArgument(
            {
                "prefix": "batch",
                "pipeline_arg": {"--input": "file.txt", "--output": "out.txt"},
            }
        )
        self.assertEqual(arg.mode, "dict_args")
        result = arg.to_argv({"unused": "var"})
        self.assertEqual(
            result, [{"--input": "file.txt", "--output": "out.txt"}]
        )

    def test_dict_args_mode_list_zipping(self):
        """Dict format with lists should be zipped together."""
        arg = BatchListArgument(
            {
                "prefix": "batch",
                "pipeline_arg": {
                    "--input": ["file1.txt", "file2.txt", "file3.txt"],
                    "--output": ["out1.txt", "out2.txt", "out3.txt"],
                },
            }
        )
        result = arg.to_argv({"unused": "var"})
        expected = [
            {"--input": "file1.txt", "--output": "out1.txt"},
            {"--input": "file2.txt", "--output": "out2.txt"},
            {"--input": "file3.txt", "--output": "out3.txt"},
        ]
        self.assertEqual(result, expected)

    def test_dict_args_mode_mixed_scalar_list(self):
        """Dict format with mixed scalars and lists."""
        arg = BatchListArgument(
            {
                "prefix": "batch",
                "pipeline_arg": {
                    "--input": ["file1.txt", "file2.txt"],
                    "--output_dir": "/results",
                },
            }
        )
        result = arg.to_argv({"unused": "var"})
        expected = [
            {"--input": "file1.txt", "--output_dir": "/results"},
            {"--input": "file2.txt", "--output_dir": "/results"},
        ]
        self.assertEqual(result, expected)

    def test_dict_args_mismatched_lengths_error(self):
        """Mismatched list lengths should raise error."""
        arg = BatchListArgument(
            {
                "prefix": "batch",
                "pipeline_arg": {
                    "--input": ["file1.txt", "file2.txt", "file3.txt"],
                    "--output": ["out1.txt", "out2.txt"],
                },
            }
        )
        with self.assertRaises(ArgumentError) as ctx:
            arg.to_argv({"unused": "var"})
        self.assertIn("mismatched lengths", str(ctx.exception))

    def test_dict_args_single_value_list_broadcast(self):
        """A one-value list applies to every item."""
        arg = BatchListArgument(
            {
                "prefix": "batch",
                "pipeline_arg": {
                    "--input": ["file1.txt", "file2.txt"],
                    "--cellularity": ["0.8"],
                },
            }
        )
        result = arg.to_argv({"unused": "var"})
        expected = [
            {"--input": "file1.txt", "--cellularity": "0.8"},
            {"--input": "file2.txt", "--cellularity": "0.8"},
        ]
        self.assertEqual(result, expected)

    def test_dict_args_unset_values_left_out(self):
        """Unset values are not passed, per batch item: an all-None list
        (nargs default) is dropped from every item, a None item only from
        its own item."""
        arg = BatchListArgument(
            {
                "prefix": "batch",
                "pipeline_arg": {
                    "--input": ["file1.txt", "file2.txt"],
                    "--ploidy": ["None"],
                    "--cellularity": ["None", "0.8"],
                },
            }
        )
        items = PipelineItemArguments()
        items.arguments.append(arg)
        result = items.to_dict({"unused": "var"})
        expected = [
            {"--input": "file1.txt"},
            {"--input": "file2.txt", "--cellularity": "0.8"},
        ]
        self.assertEqual(result, expected)

    def test_dict_args_with_typed_value(self):
        """Dict format with type specified."""
        arg = BatchListArgument(
            {
                "prefix": "batch",
                "pipeline_arg": {
                    "--input": {"type": "argv_arg", "value": "%(input)s"},
                    "--output": "/results",
                },
            }
        )
        result = arg.to_argv({"input": "myfile.txt"})
        self.assertEqual(
            result, [{"--input": "myfile.txt", "--output": "/results"}]
        )

    def test_to_argv_no_dict_returns_none(self):
        arg = BatchListArgument(
            {"prefix": "batch", "pipeline_arg": [{"--input": "f.txt"}]}
        )
        result = arg.to_argv(None)
        self.assertIsNone(result)

    def test_invalid_pipeline_arg_type(self):
        """Non-list, non-dict pipeline_arg should raise error."""
        with self.assertRaises(ArgumentError):
            BatchListArgument(
                {"prefix": "batch", "pipeline_arg": "invalid_string"}
            )


class TestConstantArgument(unittest.TestCase):
    """Tests for ConstantArgument class."""

    def test_basic_constant(self):
        arg = ConstantArgument({"prefix": "--version", "pipeline_arg": "1.0"})
        self.assertEqual(arg.key, "--version")
        self.assertEqual(arg.value, "1.0")
        self.assertEqual(arg.type, "str_arg")

    def test_to_argv_ignores_dict(self):
        """ConstantArgument should always return the same value."""
        arg = ConstantArgument({"prefix": "--mode", "pipeline_arg": "fast"})
        result1 = arg.to_argv()
        result2 = arg.to_argv({"mode": "slow", "other": "value"})
        self.assertEqual(result1, ["--mode", "fast"])
        self.assertEqual(result2, ["--mode", "fast"])


class TestCompositeArgumentExpandListValues(unittest.TestCase):
    """Tests for CompositeArgument._expand_list_values helper."""

    def setUp(self):
        """Create a minimal CompositeArgument for testing _expand_list_values."""
        # We need to mock the snippet module lookup
        self.patcher = patch("pype.utils.arguments.PYPE_SNIPPETS_MODULES", {})
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()

    def test_expand_no_lists(self):
        """Dict with no lists returns single-item list."""
        # Create minimal instance without calling parent __init__
        arg = object.__new__(CompositeArgument)
        arg._expand_list_values = CompositeArgument._expand_list_values.__get__(
            arg
        )

        result = arg._expand_list_values({"a": 1, "b": "x"})
        self.assertEqual(result, [{"a": 1, "b": "x"}])

    def test_plain_list_not_expanded(self):
        """Plain list (explicit YAML multi-value arg) is passed as-is — no expansion."""
        from pype.utils.arguments import ExpandableList

        arg = object.__new__(CompositeArgument)
        arg._expand_list_values = CompositeArgument._expand_list_values.__get__(
            arg
        )

        result = arg._expand_list_values(
            {"--input": ["f1.txt", "f2.txt"], "--out": "/dir"}
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["--input"], ["f1.txt", "f2.txt"])

    def test_expand_single_expandable_list(self):
        """ExpandableList expands into multiple dicts."""
        from pype.utils.arguments import ExpandableList

        arg = object.__new__(CompositeArgument)
        arg._expand_list_values = CompositeArgument._expand_list_values.__get__(
            arg
        )

        result = arg._expand_list_values(
            {"--input": ExpandableList(["f1.txt", "f2.txt"]), "--out": "/dir"}
        )
        expected = [
            {"--input": "f1.txt", "--out": "/dir"},
            {"--input": "f2.txt", "--out": "/dir"},
        ]
        self.assertEqual(result, expected)

    def test_expand_multiple_lists_zipped(self):
        """Multiple ExpandableLists are zipped together."""
        from pype.utils.arguments import ExpandableList

        arg = object.__new__(CompositeArgument)
        arg._expand_list_values = CompositeArgument._expand_list_values.__get__(
            arg
        )

        result = arg._expand_list_values(
            {
                "--input": ExpandableList(["f1", "f2", "f3"]),
                "--output": ExpandableList(["o1", "o2", "o3"]),
            }
        )
        expected = [
            {"--input": "f1", "--output": "o1"},
            {"--input": "f2", "--output": "o2"},
            {"--input": "f3", "--output": "o3"},
        ]
        self.assertEqual(result, expected)

    def test_expand_nested_list_flattened(self):
        """ExpandableList([[a, b]]) is flattened to [a, b] then expanded."""
        from pype.utils.arguments import ExpandableList

        arg = object.__new__(CompositeArgument)
        arg._expand_list_values = CompositeArgument._expand_list_values.__get__(
            arg
        )

        result = arg._expand_list_values(
            {"--input": ExpandableList([["f1", "f2"]])}
        )
        expected = [{"--input": "f1"}, {"--input": "f2"}]
        self.assertEqual(result, expected)

    def test_expand_mismatched_lengths_error(self):
        """Mismatched ExpandableList lengths raise ArgumentError."""
        from pype.utils.arguments import ExpandableList

        arg = object.__new__(CompositeArgument)
        arg._expand_list_values = CompositeArgument._expand_list_values.__get__(
            arg
        )

        with self.assertRaises(ArgumentError) as ctx:
            arg._expand_list_values(
                {
                    "--input": ExpandableList(["f1", "f2", "f3"]),
                    "--output": ExpandableList(["o1", "o2"]),
                }
            )
        self.assertIn("mismatched lengths", str(ctx.exception))

    def test_expand_single_value_broadcast(self):
        """A one-value ExpandableList applies to every item."""
        from pype.utils.arguments import ExpandableList

        arg = object.__new__(CompositeArgument)
        arg._expand_list_values = CompositeArgument._expand_list_values.__get__(
            arg
        )

        result = arg._expand_list_values(
            {
                "--input": ExpandableList(["f1", "f2"]),
                "--output": ExpandableList(["o1"]),
            }
        )
        expected = [
            {"--input": "f1", "--output": "o1"},
            {"--input": "f2", "--output": "o1"},
        ]
        self.assertEqual(result, expected)


class TestCompositeArgumentToArgv(unittest.TestCase):
    """Tests for CompositeArgument.to_argv with snippet integration."""

    def test_to_argv_no_dict_returns_none(self):
        """to_argv without args_dict should return [key, None]."""
        mock_snippet = MagicMock()
        mock_snippet.results.return_value = {"output": "/path/result.txt"}

        with patch(
            "pype.utils.arguments.PYPE_SNIPPETS_MODULES",
            {"test_snippet": mock_snippet},
        ):
            arg = CompositeArgument(
                {
                    "prefix": "-i",
                    "pipeline_arg": {
                        "snippet_name": "test_snippet",
                        "result_key": "output",
                        "result_arguments": [
                            {"prefix": "--input", "pipeline_arg": "%(input)s"}
                        ],
                    },
                }
            )
            result = arg.to_argv(None)
            self.assertEqual(result, ["-i", None])

    def test_to_argv_calls_snippet_results(self):
        """to_argv should call snippet.results() with resolved arguments."""
        mock_snippet = MagicMock()
        mock_snippet.results.return_value = {"output": "/path/result.txt"}

        with patch(
            "pype.utils.arguments.PYPE_SNIPPETS_MODULES",
            {"test_snippet": mock_snippet},
        ):
            arg = CompositeArgument(
                {
                    "prefix": "-i",
                    "pipeline_arg": {
                        "snippet_name": "test_snippet",
                        "result_key": "output",
                        "result_arguments": [
                            {"prefix": "--input", "pipeline_arg": "%(input)s"}
                        ],
                    },
                }
            )
            result = arg.to_argv({"input": "/data/file.txt"})

            self.assertEqual(result[0], "-i")
            self.assertEqual(result[1], ["/path/result.txt"])
            mock_snippet.results.assert_called_once()


class TestPipelineItemArgumentsWithBatch(unittest.TestCase):
    """Tests for PipelineItemArguments with batch arguments."""

    def test_to_dict_with_batch_arg(self):
        """Batch args should expand regular args across batch items."""
        args = PipelineItemArguments()
        args.add_argument(
            {"prefix": "--output_dir", "pipeline_arg": "/results"}
        )
        args.add_argument(
            {
                "prefix": "batch",
                "pipeline_arg": [
                    {"--input": "file1.txt"},
                    {"--input": "file2.txt"},
                ],
            },
            "batch_list_arg",
        )

        result = args.to_dict({"unused": "var"})
        expected = [
            {"--input": "file1.txt", "--output_dir": "/results"},
            {"--input": "file2.txt", "--output_dir": "/results"},
        ]
        self.assertEqual(result, expected)


if __name__ == "__main__":
    unittest.main()
