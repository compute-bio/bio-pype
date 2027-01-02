"""Argument handling system for bio_pype.

This module provides functionality for:
- Processing command line arguments
- Handling pipeline configuration arguments
- Managing batch processing arguments
- Converting between argument formats

Key components:
- PipelineItemArguments: Container for pipeline arguments
- Argument: Base class for single arguments
- CompositeArgument: Combined arguments from multiple sources
- BatchFileArgument: Arguments from batch files
- BatchListArgument: Arguments from list batches
- ConstantArgument: Static argument values
"""

import re
from copy import copy
from typing import Any, Callable, Optional, Union


class ExpandableList(list):
    """A list produced by composite_arg resolution.

    Each item represents a separate batch context and should be expanded
    into individual results() calls.  Plain lists (explicit YAML multi-value
    args) are left intact so the whole list is passed as a single argument.
    """

    pass


from pype.exceptions import ArgumentError, InvalidTemplateVariableMixError
from pype.misc import xopen
from pype.modules.snippets import PYPE_SNIPPETS_MODULES


def compose_batch_description(
    batch_description: dict[str, Any], str_description: str
) -> str:
    """Create help text for batch arguments describing file format and columns.

    Generates user-friendly help text that explains the structure of batch
    input files, including required and optional column headers, and how
    they map to snippet arguments.

    Args:
        batch_description: Dictionary with keys:
            - 'required': List of required column names
            - 'optional': (Optional) List of optional column names
            - 'snippet': Name of the snippet being executed
        str_description: Base description string to prepend to the output

    Returns:
        Formatted help text combining batch configuration details and
        instructions for using the batch file.

    Example:
        batch_desc = {
            'required': ['sample_id', 'input_file'],
            'optional': ['output_dir'],
            'snippet': 'process_sample'
        }
        help_text = compose_batch_description(
            batch_desc,
            'Process multiple samples from a batch file'
        )
        # Returns text explaining the tab-separated format with 2 required
        # columns, 1 optional column, and instructions to check the snippet
        # help for full argument details.
    """
    columns_names = batch_description["required"]
    try:
        optional_columns_names = batch_description["optional"]
    except KeyError:
        optional_columns_names = None
    snippet = batch_description["snippet"]
    if optional_columns_names:
        description = (
            "A tab separated text file that needs to have %i column "
            "headers:\n  %s\nAnd optionally the column headers:\n  %s\n"
            "Each row in the batch file will be independently \nrun "
            "by the "
            "snippet %s"
        ) % (
            len(columns_names),
            "\n  ".join(columns_names),
            "\n ".join(optional_columns_names),
            snippet,
        )
    else:
        description = (
            "A tab separated text file that needs to have %i column "
            "headers:\n  %s\nEach row in the batch file will be "
            "independently \nrun by the "
            "snippet %s"
        ) % (len(columns_names), "\n  ".join(columns_names), snippet)
    description = (
        "%s\nFor more details on the batch file column names "
        "see the help message at:\n    pype snippets %s\n"
        "Where each argument corresponds to a column in the "
        "batch file" % (description, snippet)
    )
    return "%s\n%s" % (str_description, description)


def get_arg_from_string(arg_string: str) -> dict[str, Optional[str]]:
    """Extract argument name and type from format string.

    Args:
        arg_string: Argument string in format '%(name)s' or similar

    Returns:
        Dict with 'arg' and 'arg_type' keys
    """
    types_dict = {"s": "str", "i": "int", "f": "float"}
    arg_tag_str = r"\%\(.+\)[s,i,f]"
    if re.match(arg_tag_str, arg_string):
        arg_type = types_dict[arg_string[arg_string.find(")") + 1]]
        arg = arg_string[arg_string.find("%(") + 2 : arg_string.find(")")]
    else:
        arg_type = None
        arg = None
    return {"arg": arg, "arg_type": arg_type}


def __add_argument_by_type__(argument_type: str) -> Any:
    arg_type_fn_dict = {
        "composite_arg": CompositeArgument,
        "batch_list_arg": BatchListArgument,
        "batch_file_arg": BatchFileArgument,
        "constant_arg": ConstantArgument,
        "argv_arg": Argument,
    }
    try:
        return arg_type_fn_dict[argument_type]
    except KeyError:
        raise ArgumentError(f"Invalid argument type: {argument_type}")


def is_unset(value: Any) -> bool:
    """True for a value that was not given: None, the text "None" (a
    template variable without a value) or a list of only those (the
    default of an nargs argument).
    """
    if isinstance(value, list):
        return bool(value) and all(is_unset(v) for v in value)
    return value is None or value == "None"


def when_matches(when: Optional[dict[str, Any]], values: dict[str, Any]) -> bool:
    """True if every switch named in ``when`` has one of the wanted values.

    Compared as text: a choice comes from the command line as a string.
    """
    return all(
        str(values.get(name))
        in [str(v) for v in (wanted if isinstance(wanted, list) else [wanted])]
        for name, wanted in (when or {}).items()
    )


class PipelineItemArguments:
    """Container for pipeline item arguments.

    Collects and manages arguments defined in pipeline YAML files.
    Handles different argument types and their conversion to command line format.
    """

    def __init__(self):
        self.arguments: list[Any] = []

    def add_argument(
        self, argument: dict[str, Any], argument_type: str = "argv_arg"
    ) -> None:
        """Add argument of specified type.

        Args:
            argument: Argument definition dictionary
            argument_type: Type of argument to create

        Raises:
            ArgumentError: If argument type is invalid
        """
        try:
            self.arguments.append(
                __add_argument_by_type__(argument_type)(argument)
            )
        except KeyError as e:
            raise ArgumentError(f"Invalid argument type: {argument_type}")

    def switch_off(self, values: dict[str, Any]) -> None:
        """Remove the arguments, nested ones too, whose ``when`` is not met."""
        self.arguments = [
            arg for arg in self.arguments if when_matches(arg.when, values)
        ]
        for arg in self.arguments:
            nested = getattr(arg, "arguments", None)
            if nested is not None:
                nested.switch_off(values)

    def to_dict(
        self, args_dict: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        """Convert arguments to dictionary format.

        Args:
            args_dict: Optional existing arguments dictionary

        Returns:
            Dictionary of processed arguments. Unset values (see is_unset)
            are left out, like a False store_true flag: the snippet or
            pipeline then uses its own default, or fails if the argument is
            required.
        """
        res_args = {}
        batch_argv = []
        for argument in self.arguments:
            arg_argv = argument.to_argv(args_dict)
            if argument.type.startswith("batch_"):
                batch_argv = arg_argv
            else:
                if arg_argv[0] in res_args:
                    arg_val = res_args[arg_argv[0]]
                    arg_new = arg_argv[1]

                    # Handle combination of existing and new values
                    if isinstance(arg_val, list) and isinstance(arg_new, list):
                        # Both are lists: extend to flatten
                        res_args[arg_argv[0]] = arg_val + arg_new
                    elif isinstance(arg_val, list):
                        # arg_val is list, arg_new is single item
                        res_args[arg_argv[0]] = arg_val + [arg_new]
                    elif isinstance(arg_new, list):
                        # arg_val is single item, arg_new is list
                        res_args[arg_argv[0]] = [arg_val] + arg_new
                    else:
                        # Both are single items
                        res_args[arg_argv[0]] = [arg_val, arg_new]
                else:
                    res_args[arg_argv[0]] = arg_argv[1]

        res_args = {k: v for k, v in res_args.items() if not is_unset(v)}
        if batch_argv:
            res_args_batch = []
            for item in batch_argv:
                temp_item = {k: v for k, v in item.items() if not is_unset(v)}
                temp_item.update(res_args)
                res_args_batch.append(temp_item)
            res_args = res_args_batch

        return res_args


class Argument:
    def __init__(self, argument: dict[str, Any]):
        self.argument = argument
        self.type = "argv_arg"
        self.value = argument["pipeline_arg"]
        self.key = argument["prefix"]
        # Switch values this argument needs, see Pipeline.switch_off
        self.when = argument.get("when")

        # Validate template variable format before continuing
        self._validate_template_format()

        try:
            self.action = argument["action"]
        except KeyError:
            self.action = "store"
        try:
            self.nargs = argument["nargs"]
        except KeyError:
            self.nargs = None

    def _zip_list_values(
        self, arg_dict: dict[str, Any], is_list: Callable[[Any], bool]
    ) -> list[dict[str, Any]]:
        """Zip the list values of arg_dict into one dict per item.

        Values that are not lists (according to is_list) are copied into every
        item. So is a list holding a single value, when other lists have more
        items: e.g. the default of an nargs argument (['None']) applies to
        every item of a batch. Lists of any other length must all match.
        Shared by BatchListArgument and CompositeArgument.
        """
        list_args = {}
        scalar_args = {}
        for k, v in arg_dict.items():
            if is_list(v):
                # Flatten [[item1, item2]] to [item1, item2]
                list_args[k] = (
                    v[0] if len(v) == 1 and isinstance(v[0], list) else v
                )
            else:
                scalar_args[k] = v

        if not list_args:
            return [scalar_args]

        num_items = max(len(v) for v in list_args.values())
        for k in [k for k, v in list_args.items() if len(v) == 1 and num_items > 1]:
            scalar_args[k] = list_args.pop(k)[0]

        lengths = {k: len(v) for k, v in list_args.items()}
        if len(set(lengths.values())) > 1:
            raise ArgumentError(
                f"{type(self).__name__}: list arguments have mismatched lengths: {lengths}"
            )

        return [
            {**{k: v[i] for k, v in list_args.items()}, **scalar_args}
            for i in range(num_items)
        ]

    def _validate_template_format(self) -> None:
        """Validate that template variables are not mixed with static text.

        Raises InvalidTemplateVariableMixError if value contains:
        - Template variables %(...)s/i/f AND static text/prefixes/suffixes
        - Multiple template variables with non-space separators

        Valid:
        - "%(var)s" - pure template
        - "static_text" - no templates
        - 123 - numeric value

        Invalid:
        - "%(var)s_suffix" - template with suffix
        - "prefix_%(var)s" - template with prefix
        - "%(var1)s_%(var2)s" - multiple templates joined with non-space
        """
        # Skip non-string values (numbers, booleans, etc)
        if not isinstance(self.value, str):
            return

        # Find all template variable patterns %(...)s/i/f
        template_pattern = r"%\([^)]+\)[sif]"
        matches = list(re.finditer(template_pattern, self.value))

        if not matches:
            # No templates found - pure static string (valid)
            return

        if len(matches) == 1:
            # Single template - check if it's the ONLY content
            match = matches[0]
            if match.start() == 0 and match.end() == len(self.value):
                # Pure template variable (valid)
                return
            else:
                # Template mixed with other text (invalid)
                raise InvalidTemplateVariableMixError(
                    f"Template variable cannot be mixed with static text in argument '{self.key}': '{self.value}'. "
                    f"Use either a pure variable or a static string. "
                    f"Implement prefix/suffix logic in your launching script or snippet code.",
                    argument_key=self.key,
                )

        # Multiple templates - check separators
        # Note: Space-only separators may be allowed in API 2.1.0
        for i in range(len(matches) - 1):
            between = self.value[matches[i].end() : matches[i + 1].start()]
            if between and not between.isspace():
                # Non-space separator between templates (invalid)
                raise InvalidTemplateVariableMixError(
                    f"Multiple template variables cannot be joined with non-space characters in argument '{self.key}': '{self.value}'. "
                    f"Implement concatenation logic in your launching script or snippet code.",
                    argument_key=self.key,
                )

    def to_argv(
        self, args_dict: Optional[dict[str, Any]] = None
    ) -> list[Union[str, Any]]:
        if args_dict is None:
            return [self.key, self.value]

        # If value is not a string (e.g., list for batch zipping), return directly
        if not isinstance(self.value, str):
            return [self.key, self.value]

        # Check if value is a variable reference like %(variable)s
        arg_key = get_arg_from_string(self.value)

        # If arg_key["arg"] is None, it's a literal value, not a variable
        if arg_key["arg"] is None:
            value = self.value
        else:
            # It's a variable reference, look it up in args_dict
            value = args_dict[arg_key["arg"]]

        if self.action == "store_false":
            value = not value
        return [self.key, value]


class CompositeArgument(Argument):
    """Handle composite arguments built from multiple sources.

    Retrieves results from a snippet's results method and processes them into
    arguments. Does not appear in argument help messages.

    Attributes:
        arguments: PipelineItemArguments instance containing child arguments
        type: Always 'composite_arg'
        value: None (not displayed in help)
    """

    def __init__(self, argument: dict[str, Any]):
        super().__init__(argument)
        self.arguments = PipelineItemArguments()
        for argument_i in self.argument["pipeline_arg"]["result_arguments"]:
            try:
                arg_type = argument_i["type"]
            except KeyError:
                arg_type = "argv_arg"
            arg_main = {
                key: argument_i[key]
                for key in ["prefix", "pipeline_arg", "when"]
                if key in argument_i
            }
            self.arguments.add_argument(arg_main, arg_type)
        self.type = "composite_arg"
        self.value = None

    def to_argv(
        self, args_dict: Optional[dict[str, Any]] = None
    ) -> list[Union[str, Any]]:
        snippet = self.argument["pipeline_arg"]["snippet_name"]
        res_key = self.argument["pipeline_arg"]["result_key"]
        if args_dict is None:
            value = self.value
        else:
            res_args = self.arguments.to_dict(args_dict)
            if isinstance(res_args, dict):
                res_args = [res_args]
            # Expand any list values within each res_arg (zip them together)
            expanded_args = []
            for res_arg in res_args:
                expanded_args.extend(self._expand_list_values(res_arg))
            value = ExpandableList()
            for res_arg in expanded_args:
                snippet_module = copy(PYPE_SNIPPETS_MODULES[snippet])
                value.append(snippet_module.results(res_arg)[res_key])
        return [self.key, value]

    def _expand_list_values(
        self, arg_dict: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Expand dict with ExpandableList values into multiple dicts (zip lists together).

        Only ExpandableList values (produced by composite_arg resolution) are expanded.
        Plain lists (explicit multi-value YAML args) are treated as scalar and passed
        as-is to a single results() call.
        """
        return self._zip_list_values(
            arg_dict, lambda v: isinstance(v, ExpandableList)
        )


class BatchFileArgument(Argument):
    """Process arguments from a batch input file.

    Reads arguments from a tab-separated file and converts them into
    a list of argument dictionaries for batch processing. Required for
    batch snippet/pipeline execution.

    The input file must have:
    - Tab-separated columns
    - Header row with argument names
    - One set of arguments per line

    Optionally accepts a ``columns`` spec to select and/or rename columns
    from the batch file before they are forwarded to the consuming step:

    - A list (e.g. ``[--f1, --f2]``) keeps only those columns, unchanged.
    - A dict (e.g. ``{--fastq1: --f1}``) keeps only the listed source
      columns and renames each to its target key. Multiple source keys may
      map to the same target (whichever is present in the file is used).

    Columns not present in ``columns`` are dropped. This lets a single
    batch file be reused across steps/snippets that only need a subset of
    its columns (e.g. an alignment step consuming the full row vs. a QC
    step that only needs the fastq paths).
    """

    def __init__(self, argument: dict[str, Any]):
        super().__init__(argument)
        self.type = "batch_arg"
        columns = argument.get("columns")
        if isinstance(columns, list):
            columns = {key: key for key in columns}
        self.columns = columns

    def to_argv(
        self, args_dict: Optional[dict[str, Any]] = None
    ) -> Optional[list[dict[str, str]]]:
        if args_dict is None:
            batch_values = None
        else:
            batch_file = self.value % args_dict
            batch_values = []
            with xopen(batch_file, "rt") as input_list:
                argument_keys = next(input_list).strip().split("\t")
                if self.columns is not None:
                    if set(argument_keys).isdisjoint(self.columns):
                        raise ArgumentError(
                            f"None of the columns configured in 'columns' "
                            f"({sorted(self.columns)}) were found in the batch "
                            f"file header ({argument_keys}) of '{batch_file}'",
                            argument=self.key,
                        )
                for line in input_list:
                    line_args = {}
                    line = line.strip().split("\t")
                    for index in range(len(argument_keys)):
                        key = argument_keys[index]
                        if self.columns is not None:
                            if key not in self.columns:
                                continue
                            key = self.columns[key]
                        line_args[key] = line[index]
                    batch_values.append(line_args)
        return batch_values


class BatchListArgument(Argument):
    """
    BatchListArgument processes batch arguments from inline lists or composite arguments.

    Supports two formats:
    1. Inline list (legacy): pipeline_arg is a list of dicts
    2. Dict of arguments (new): pipeline_arg is dict where values can be composite_arg

    For dict format, if any argument returns a list, all lists are zipped together.
    """

    def __init__(self, argument: dict[str, Any]):
        super().__init__(argument)
        self.type = "batch_arg"
        self.value = "batch_list"

        pipeline_arg = self.argument["pipeline_arg"]

        if isinstance(pipeline_arg, list):
            # Legacy inline list format
            self.mode = "inline_list"
            self.inline_list = pipeline_arg
            self.arguments = None
        elif isinstance(pipeline_arg, dict):
            # Dict-of-arguments format: {prefix: {type: composite_arg, ...}, ...}
            self.mode = "dict_args"
            self.arguments = PipelineItemArguments()
            for prefix, arg_spec in pipeline_arg.items():
                if isinstance(arg_spec, dict) and (
                    "type" in arg_spec or "value" in arg_spec
                ):
                    arg_type = arg_spec.get("type", "argv_arg")
                    arg_value = arg_spec.get(
                        "value", arg_spec.get("pipeline_arg")
                    )
                    self.arguments.add_argument(
                        {
                            "prefix": prefix,
                            "pipeline_arg": arg_value,
                            "when": arg_spec.get("when"),
                        },
                        arg_type,
                    )
                else:
                    self.arguments.add_argument(
                        {"prefix": prefix, "pipeline_arg": arg_spec}, "argv_arg"
                    )
        else:
            raise ArgumentError(
                f"BatchListArgument pipeline_arg must be list or dict, got {type(pipeline_arg).__name__}"
            )

    def to_argv(
        self, args_dict: Optional[dict[str, Any]] = None
    ) -> Optional[list[dict[str, str]]]:
        if args_dict is None:
            return None

        if self.mode == "inline_list":
            return self.inline_list

        # Process dict-of-arguments through PipelineItemArguments
        processed = self.arguments.to_dict(args_dict)
        if not processed:
            return []
        return self._zip_list_values(processed, lambda v: isinstance(v, list))


class ConstantArgument(Argument):
    """
    Represents a constant argument with a fixed key-value pair.

    This argument type holds a constant key and value that will always be
    included in command-line arguments, regardless of runtime inputs.
    """

    def __init__(self, argument: dict[str, Any]):
        super().__init__(argument)
        self.type = "str_arg"
        self.action = "store"
        self.nargs = None

    def to_argv(
        self, args_dict: Optional[dict[str, Any]] = None
    ) -> list[Union[str, Any]]:
        return [self.key, self.value]
