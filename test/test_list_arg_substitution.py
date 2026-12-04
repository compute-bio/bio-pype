"""
Tests for list argument substitution behavior in pype.

This module documents the complete chain from multi-value arguments (nargs or
YAML list syntax) through all paths that eventually do template substitution.

The chain:
    YAML list syntax for result_arguments
        → normalize_arguments creates multiple Argument objects (same prefix)
            → PipelineItemArguments.to_dict accumulates → list
                → CompositeArgument._expand_list_values (guard, pre-expansion)
                    → SnippetMd.results(res_arg)
                        → return_args remaps '--' keys  ← BROKEN for lists
                            → write_code does '%(x)s' % args  ← ok if list survived

Tests marked KNOWN_BUG assert the current *broken* behavior explicitly.
When the fix is applied, those assertions should fail and be updated to
the correct expected values noted in each docstring.
"""

import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from pype.modules.snippets import parse_args_to_dict
from pype.utils.arguments import CompositeArgument, PipelineItemArguments
from pype.utils.snippets import CodeChunk, SnippetMd

# ---------------------------------------------------------------------------
# Minimal SnippetMd fixture
# Mirrors the strelka_germline.md structure: --input (nargs *) + --outdir
# plus --exome (store_true) to cover the action.type=None branch.
# ---------------------------------------------------------------------------
_FIXTURE_MD = """\
## description

Minimal fixture for list argument substitution tests

## requirements

```yaml
ncpu: 1
```

## results

```python
@/usr/bin/env python3, json

import json
res = {'output': '%(outdir)s'}
print(json.dumps(res))
```

## arguments

1. input/i
   - help: Input file(s)
   - type: str
   - nargs: *

2. outdir/o
   - help: Output directory
   - type: str
   - required: true

3. exome
   - help: Exome mode flag
   - action: store_true

## snippet

```bash
@/bin/sh, main

echo %(input)s
```
"""


class TestWriteCodeListNormalization(unittest.TestCase):
    """CodeChunk.write_code converts list values to space-separated strings
    before '%(key)s' % args substitution.

    This is the normalization that works correctly for SnippetMd code/results
    chunks. The same normalization is NOT applied on the Python Snippet path
    (self.mod.results(args)) — that is a separate gap, not tested here.
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _chunk(self, template_line):
        chunk = CodeChunk("test_snippet", "@/bin/sh, test_id", self.tmpdir)
        chunk.add_code(template_line)
        return chunk

    def test_scalar_string_passes_through(self):
        chunk = self._chunk("echo %(input)s")
        chunk.write_code({"input": "val1"})
        with open(chunk.code_file) as f:
            content = f.read()
        self.assertIn("echo val1", content)

    def test_list_joined_with_spaces(self):
        """Core behavior: ['val1', 'val2'] → 'val1 val2' in template."""
        chunk = self._chunk("echo %(input)s")
        chunk.write_code({"input": ["val1", "val2"]})
        with open(chunk.code_file) as f:
            content = f.read()
        self.assertIn("echo val1 val2", content)
        self.assertNotIn("[", content)

    def test_single_item_list_no_brackets(self):
        """['val1'] → 'val1', not "['val1']"."""
        chunk = self._chunk("echo %(input)s")
        chunk.write_code({"input": ["val1"]})
        with open(chunk.code_file) as f:
            content = f.read()
        self.assertIn("echo val1", content)
        self.assertNotIn("[", content)

    def test_list_of_nonstrings_raises(self):
        """KNOWN GAP: join assumes all list elements are str.
        A list of ints (e.g. from nargs with type=int) raises TypeError.
        The fix for return_args should use str(v) per element, not just join.
        """
        chunk = self._chunk("echo %(input)s")
        with self.assertRaises(TypeError):
            chunk.write_code({"input": [1, 2, 3]})


class TestReturnArgs(unittest.TestCase):
    """SnippetMd.return_args remaps '--'-prefixed keys to dest names using
    the snippet's own argparse action metadata.

    Root of the bug: action.type is applied to the raw value without checking
    whether that value is already a list (from to_dict accumulation).
    """

    @classmethod
    def setUpClass(cls):
        cls.tmpfile = tempfile.NamedTemporaryFile(
            mode="w", suffix=".md", delete=False
        )
        cls.tmpfile.write(_FIXTURE_MD)
        cls.tmpfile.close()

    @classmethod
    def tearDownClass(cls):
        os.unlink(cls.tmpfile.name)

    def setUp(self):
        # Fresh instance per test to avoid cached_results contamination
        self.snippet = SnippetMd(None, "test_fixture", self.tmpfile.name)

    def test_dest_style_keys_returned_unchanged(self):
        """If no key starts with '-', return_args is a no-op (returns same object)."""
        args = {"input": "val1", "outdir": "/dir"}
        result = self.snippet.return_args(args)
        self.assertIs(result, args)

    def test_dash_keys_scalar_remapped_correctly(self):
        """Scalar values with '--' keys are remapped to dest names."""
        args = {"--input": "val1", "--outdir": "/dir"}
        result = self.snippet.return_args(args)
        self.assertEqual(result["input"], "val1")
        self.assertEqual(result["outdir"], "/dir")
        self.assertNotIn("--input", result)
        self.assertNotIn("--outdir", result)

    def test_store_true_action_type_none_passthrough(self):
        """action.type is None for store_true → value is not coerced."""
        args = {"--exome": True, "--outdir": "/dir"}
        result = self.snippet.return_args(args)
        self.assertEqual(result["exome"], True)

    def test_KNOWN_BUG_list_value_becomes_str_repr(self):
        """KNOWN BUG: action.type applied to a list produces str(list).

        Source: to_dict accumulates two '--input' entries into ['val1', 'val2'].
        return_args then does: str(['val1', 'val2']) → "['val1', 'val2']"
        This string reaches write_code as a str, bypassing the join guard.

        After fix: result['input'] should be ['val1', 'val2'] (keep list),
        so write_code can join it to 'val1 val2'.
        """
        args = {"--input": ["val1", "val2"], "--outdir": "/dir"}
        result = self.snippet.return_args(args)
        self.assertEqual(result["input"], ["val1", "val2"])

    def test_KNOWN_BUG_single_item_list_also_broken(self):
        """KNOWN BUG: single-element list also produces bracketed str repr.

        nargs='*' with 1 value gives ['val1'] from argparse. Passing this
        through return_args gives "['val1']" not 'val1'.

        After fix: result['input'] should be ['val1'] (or 'val1' after join).
        """
        args = {"--input": ["val1"], "--outdir": "/dir"}
        result = self.snippet.return_args(args)
        self.assertEqual(result["input"], ["val1"])


class TestToDictAccumulationTypeSwitch(unittest.TestCase):
    """Documents the type switch in PipelineItemArguments.to_dict.

    This is the origin of the list value that eventually reaches return_args.
    The type (str vs list) is determined by how many YAML entries map to
    the same argument prefix — NOT by argparse nargs.
    """

    def test_single_entry_yields_string(self):
        """Single '--input' entry (germline: 1 BAM) → string value."""
        args = PipelineItemArguments()
        args.add_argument(
            {"prefix": "--input", "pipeline_arg": "%(bam_normal)s"}
        )
        result = args.to_dict({"bam_normal": "normal.bam"})
        self.assertIsInstance(result["--input"], str)
        self.assertEqual(result["--input"], "normal.bam")

    def test_two_entries_yields_list(self):
        """Two '--input' entries (somatic: normal + tumor BAM) → list value.

        This is the exact pattern that triggers the return_args bug:
          result_arguments:
            --input:
              - '%(bam_normal)s'
              - '%(bam_tumor)s'
        normalize_arguments creates two Argument objects for '--input'.
        The second one triggers the accumulation branch in to_dict.
        """
        args = PipelineItemArguments()
        args.add_argument(
            {"prefix": "--input", "pipeline_arg": "%(bam_normal)s"}
        )
        args.add_argument(
            {"prefix": "--input", "pipeline_arg": "%(bam_tumor)s"}
        )
        result = args.to_dict(
            {"bam_normal": "normal.bam", "bam_tumor": "tumor.bam"}
        )
        self.assertIsInstance(result["--input"], list)
        self.assertEqual(result["--input"], ["normal.bam", "tumor.bam"])

    def test_nargs_list_from_pipeline_stays_list(self):
        """When the pipeline argument itself is a list (nargs='+' at pipeline
        level), the single Argument passes it through unchanged.

        This is distinct from accumulation: here the VALUE is already a list,
        not because of multiple entries but because argparse returned one.
        """
        args = PipelineItemArguments()
        args.add_argument({"prefix": "--input", "pipeline_arg": "%(bam)s"})
        result = args.to_dict({"bam": ["normal.bam"]})
        self.assertIsInstance(result["--input"], list)
        self.assertEqual(result["--input"], ["normal.bam"])


class TestExpandListValuesGuard(unittest.TestCase):
    """CompositeArgument._expand_list_values splits ExpandableList values
    (produced by composite_arg resolution) into scalar dicts before snippet.results()
    is called.  Plain lists (explicit multi-value YAML args) are left intact so the
    whole list is passed as a single argument to one results() call.
    """

    def expand(self, d):
        return CompositeArgument._expand_list_values(
            object.__new__(CompositeArgument), d
        )

    def test_scalars_only_returns_original_as_single_item(self):
        d = {"--input": "val1", "--out": "/dir"}
        result = self.expand(d)
        self.assertEqual(result, [d])

    def test_plain_list_is_not_expanded(self):
        """Plain list (explicit YAML multi-value arg) → passed as-is, one dict."""
        result = self.expand({"--input": ["n.bam", "t.bam"], "--out": "/dir"})
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["--input"], ["n.bam", "t.bam"])

    def test_single_item_expandable_list_expands_to_scalar(self):
        """ExpandableList with 1 item → one dict with scalar value."""
        from pype.utils.arguments import ExpandableList

        result = self.expand(
            {"--input": ExpandableList(["val1"]), "--out": "/dir"}
        )
        self.assertEqual(len(result), 1)
        self.assertNotIsInstance(result[0]["--input"], list)
        self.assertEqual(result[0]["--input"], "val1")

    def test_two_item_expandable_list_expands_to_two_dicts(self):
        """ExpandableList with 2 items (e.g. interval files) → 2 scalar dicts."""
        from pype.utils.arguments import ExpandableList

        result = self.expand(
            {
                "--input": ExpandableList(["a.interval", "b.interval"]),
                "--out": "/dir",
            }
        )
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["--input"], "a.interval")
        self.assertEqual(result[1]["--input"], "b.interval")
        self.assertEqual(result[0]["--out"], "/dir")
        self.assertEqual(result[1]["--out"], "/dir")

    def test_nested_expandable_list_flattened(self):
        """ExpandableList([[a,b]]) is flattened to [a,b] then expanded to 2 dicts."""
        from pype.utils.arguments import ExpandableList

        result = self.expand(
            {"--input": ExpandableList([["val1", "val2"]]), "--out": "/dir"}
        )
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["--input"], "val1")
        self.assertEqual(result[1]["--input"], "val2")

    def test_multiple_expandable_lists_zipped(self):
        """Multiple ExpandableList keys are zipped together."""
        from pype.utils.arguments import ExpandableList

        result = self.expand(
            {
                "--input": ExpandableList(["a.bam", "b.bam"]),
                "--output": ExpandableList(["a.vcf", "b.vcf"]),
            }
        )
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0], {"--input": "a.bam", "--output": "a.vcf"})
        self.assertEqual(result[1], {"--input": "b.bam", "--output": "b.vcf"})

    def test_mismatched_expandable_lengths_raises(self):
        from pype.exceptions import ArgumentError
        from pype.utils.arguments import ExpandableList

        with self.assertRaises(ArgumentError):
            self.expand(
                {
                    "--input": ExpandableList(["a", "b", "c"]),
                    "--output": ExpandableList(["x", "y"]),
                }
            )


class TestCurrentStrelkaWorkaround(unittest.TestCase):
    """Documents the current (wrong) workaround in strelka_germline.md.

    The results chunk uses:
        bams = %(input)s    # no quotes

    When return_args produces "['val1', 'val2']" (str repr of list),
    this becomes valid Python:
        bams = ['val1', 'val2']   # accidentally correct, iterates over items

    But when return_args produces 'val1' (scalar, 1-BAM case):
        bams = val1               # NameError — or if it happened to be quoted:
        bams = 'val1'             # iterates over characters, not files

    The correct pattern for the results chunk would be:
        bams = '%(input)s'.split()
    which handles both 'val1' → ['val1'] and 'val1 val2' → ['val1', 'val2'].
    """

    def test_str_repr_of_list_is_valid_python(self):
        """str(['val1', 'val2']) is valid Python literal syntax — the
        workaround accidentally works for the 2-BAM case because
        write_code inserts the string repr directly into the script."""
        list_repr = str(["val1", "val2"])
        # Can be eval'd back to a list
        self.assertEqual(eval(list_repr), ["val1", "val2"])

    def test_scalar_str_iterates_over_characters(self):
        """When return_args produces a plain string ('val1') and the results
        chunk does 'for bam in bams', it iterates over characters."""
        bams = "val1"
        chars = list(bams)
        # This is the bug: ['v', 'a', 'l', '1'], not ['val1']
        self.assertEqual(chars, ["v", "a", "l", "1"])

    def test_correct_pattern_split_handles_both_cases(self):
        """The fix for the results chunk: '%(input)s'.split() works for both
        space-separated (post-join) and single values."""
        self.assertEqual("val1 val2".split(), ["val1", "val2"])
        self.assertEqual("val1".split(), ["val1"])


class TestParseArgsToDictNargsGap(unittest.TestCase):
    """parse_args_to_dict (pype/modules/snippets.py, CLI path) only captures
    one value per flag. This is a separate gap from the composite_arg bug:
    nargs arguments passed at the CLI level are silently truncated.
    """

    def test_single_value_captured(self):
        result = parse_args_to_dict(["--input", "val1", "--output", "/dir"])
        self.assertEqual(result["--input"], "val1")

    def test_KNOWN_GAP_nargs_second_value_silently_dropped(self):
        """KNOWN GAP: '--input val1 val2' → only val1 captured.
        val2 is not '--'-prefixed so it falls to the 'skip positional' branch.
        """
        result = parse_args_to_dict(
            ["--input", "val1", "val2", "--output", "/dir"]
        )
        self.assertEqual(result["--input"], "val1")
        self.assertNotIn("val2", result)
        # val2 was silently dropped — no error raised

    def test_flag_without_value_is_true(self):
        result = parse_args_to_dict(["--exome", "--output", "/dir"])
        self.assertIs(result["--exome"], True)


if __name__ == "__main__":
    unittest.main()
