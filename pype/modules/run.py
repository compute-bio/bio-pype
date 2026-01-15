"""Simplified pipeline execution with template-based path resolution.

This module provides the 'pype run' command for simplified pipeline execution.
Instead of specifying all arguments manually, users provide high-level inputs
(project_dir, sample_name, etc.) and the system uses templates from the pipeline
YAML to auto-generate paths.

Benefits:
- Simplified interface compared to 'pype pipelines'
- Auto-creates required directories
- Enables future GUI/form-based deployment
- Standardized path structure across pipelines

Template Example (from gatk4_align_gpu.yaml):
    template_paths:
      bam_markdups:
        template: "%(project_dir)s/%(sample_name)s/bam/..."
        type: file
      out_qc:
        template: "%(project_dir)s/%(sample_name)s/qc"
        type: directory

Usage:
    pype --profile hg38_hpc run --queue slurm \
      gatk4_align_gpu \
      --project_dir /scratch/project \
      --sample_name sample_1 \
      --fastq1 /data/sample_1_R1.fastq.gz \
      --fastq2 /data/sample_1_R2.fastq.gz
"""

import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from pype.__config__ import PYPE_LOGDIR, PYPE_QUEUES
from pype.argparse import ArgumentParser, _SubParsersAction
from pype.exceptions import PypeError
from pype.logger import PypeLogger
from pype.misc import generate_uid, get_module_method, get_modules_names
from pype.modules.pipelines import (
    _write_pipeline_environment,
    _write_pipeline_metadata,
)
from pype.modules.profiles import get_profiles
from pype.utils.pipeline import (
    dump_arguments,
    get_pipelines,
)


def get_templated_pipelines(pipelines_dict: Dict[str, Any]) -> Dict[str, Any]:
    """Filter pipelines to only those with template_paths defined.

    Args:
        pipelines_dict: Dictionary of all pipelines from get_pipelines()

    Returns:
        Dict of pipeline_name -> Pipeline object for pipelines with templates
    """
    templated = {}

    for pipe_name, pipeline in pipelines_dict.items():
        try:
            if hasattr(pipeline, "info") and "template_paths" in pipeline.info:
                templated[pipe_name] = pipeline
        except Exception:
            # Skip pipelines without proper info section
            pass

    return templated


def resolve_templates(pipeline: Any, vars_dict: Dict[str, str]) -> Dict[str, str]:
    """Resolve template strings using provided variables.

    Args:
        pipeline: Pipeline object with template_paths in info
        vars_dict: Dictionary of variable_name -> value for template substitution

    Returns:
        Dictionary of arg_name -> resolved_path

    Raises:
        KeyError: If template uses undefined variable
        ValueError: If template substitution fails
    """
    resolved_args = {}

    if not hasattr(pipeline, "info") or "template_paths" not in pipeline.info:
        return resolved_args

    template_paths = pipeline.info["template_paths"]

    for arg_name, template_spec in template_paths.items():
        template_str = template_spec.get("template", "")
        try:
            # Use Python string formatting with the variables dictionary
            resolved_path = template_str % vars_dict
            resolved_args[arg_name] = resolved_path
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
    resolved_args: Dict[str, str], template_paths: Dict[str, Any]
) -> None:
    """Create directories for templated paths.

    For 'directory' type, creates the path directly.
    For 'file' type, creates parent directories.

    Args:
        resolved_args: Dictionary of arg_name -> resolved_path from resolve_templates()
        template_paths: Original template_paths from pipeline.info

    Raises:
        OSError: If directory creation fails
    """
    for arg_name, resolved_path in resolved_args.items():
        if arg_name not in template_paths:
            continue

        path_type = template_paths[arg_name].get("type", "file")

        try:
            if path_type == "directory":
                # Create the directory itself
                os.makedirs(resolved_path, exist_ok=True)
            elif path_type == "file":
                # Create parent directories for the file
                parent_dir = Path(resolved_path).parent
                os.makedirs(parent_dir, exist_ok=True)
        except OSError as e:
            raise OSError(f"Failed to create directory for '{arg_name}': {e}") from e


def extract_user_args(
    pipeline: Any, argv: List[str], profile_name: str
) -> tuple[Dict[str, str], Dict[str, str]]:
    """Extract user-provided arguments and build vars dictionary for templates.

    Simple approach: parse argv directly looking for --key value patterns
    and build both user_args and vars_dict.

    Args:
        pipeline: Pipeline object with template_paths
        argv: Command-line arguments from parse_known_args
        profile_name: Name of current profile (injected into templates)

    Returns:
        Tuple of (user_args dict, vars_dict for templates)
    """
    # Parse argv to extract user-provided values
    user_args = {}
    vars_dict = {"profile_name": profile_name}

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg.startswith("--"):
            arg_name = arg[2:]  # Remove '--' prefix
            if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                arg_value = argv[i + 1]
                # Store both in user_args and vars_dict
                user_args[arg_name] = arg_value
                vars_dict[arg_name] = arg_value

                i += 2
            else:
                # Flag without value
                user_args[arg_name] = True
                vars_dict[arg_name] = True
                i += 1
        else:
            i += 1

    return user_args, vars_dict


def build_run_argparse(pipeline: Any, parser: ArgumentParser) -> ArgumentParser:
    """Build argparse UI for templated pipeline execution.

    Creates argument parser groups for:
    - Template variables (user inputs used in path templates)
    - Other required/optional arguments

    Args:
        pipeline: Pipeline object with template_paths
        parser: Parent ArgumentParser to add arguments to

    Returns:
        Modified parser with added arguments
    """
    # Get all arguments required by pipeline steps
    all_step_args = set()
    for item in pipeline.pipelineitems:
        arguments_items = dump_arguments(item.arguments)
        for arg in arguments_items:
            if hasattr(arg, "value") and arg.value:
                arg_str = arg.value
                if arg_str.startswith("%(") and arg_str.endswith(")s"):
                    clean_arg = arg_str[2:-2]
                    all_step_args.add(clean_arg)

    # Get template argument names
    template_arg_names = set()
    if hasattr(pipeline, "info") and "template_paths" in pipeline.info:
        template_arg_names = set(pipeline.info["template_paths"].keys())

    # Also find variables used in templates (e.g., %(project_dir)s)
    template_variables = set()
    if hasattr(pipeline, "info") and "template_paths" in pipeline.info:
        for arg_name, template_spec in pipeline.info["template_paths"].items():
            template_str = template_spec.get("template", "")
            # Find all %(var)s patterns in the template
            matches = re.findall(r"%\((\w+)\)s", template_str)
            template_variables.update(matches)

    # User input args are those NOT in templates, plus template variables
    # But exclude auto-injected variables like profile_name
    auto_injected = {"profile_name"}
    user_input_args = sorted(
        ((all_step_args - template_arg_names) | template_variables) - auto_injected
    )

    # Create argument groups
    parser_req = parser.add_argument_group(
        title="Template Variables",
        description="Variables used to generate paths from templates",
    )

    parser_opt = None
    try:
        if hasattr(pipeline, "info") and "defaults" in pipeline.info:
            default_args = len(pipeline.info["defaults"].keys())
            if default_args >= 1:
                parser_opt = parser.add_argument_group(
                    title="Optional", description="Optional arguments with defaults"
                )
    except (KeyError, AttributeError):
        pass

    # Add arguments to parser
    for arg_name in user_input_args:
        # Get description from template_arguments first (for template variables),
        # then fall back to arguments section (for pipeline arguments)
        description = arg_name
        try:
            if hasattr(pipeline, "info") and "template_arguments" in pipeline.info:
                description = pipeline.info["template_arguments"].get(
                    arg_name, description
                )
            if description == arg_name:  # Still using default
                description = pipeline.info["arguments"].get(arg_name, arg_name)
        except (KeyError, AttributeError):
            pass

        # Check if it has a default value
        default_val = None
        try:
            if hasattr(pipeline, "info") and "defaults" in pipeline.info:
                default_val = pipeline.info["defaults"].get(arg_name)
        except (KeyError, AttributeError):
            pass

        if default_val is not None:
            if parser_opt is None:
                parser_opt = parser.add_argument_group(
                    title="Optional", description="Optional arguments"
                )
            parser_opt.add_argument(
                f"--{arg_name}",
                dest=arg_name,
                help=f"{description}. Default: {default_val}",
                type=str,
                default=default_val,
            )
        else:
            parser_req.add_argument(
                f"--{arg_name}",
                dest=arg_name,
                help=description,
                type=str,
                required=True,
            )

    return parser


def add_parser(subparsers: _SubParsersAction, module_name: str) -> ArgumentParser:
    """Add run command parser to subparsers.

    Args:
        subparsers: ArgumentParser subparsers object
        module_name: Name of this module ('run')

    Returns:
        ArgumentParser for the run command
    """
    return subparsers.add_parser(
        module_name,
        help="Execute pipelines with template-based path resolution",
        description="Run bioinformatics pipelines using simplified template-based interface",
        add_help=False,
    )


def run_args(parser: ArgumentParser, argv: List[str], profile: str) -> Optional[Any]:
    """Process run command arguments.

    Follows exact same pattern as pipelines_args but with template resolution:
    1. Get available queues
    2. Add common arguments (--queue, --log, --run-name)
    3. Load only templated pipelines
    4. Parse known arguments
    5. For selected pipeline:
       - Extract user args and resolve templates
       - Create directories
       - Build full argv with resolved args
       - Submit pipeline

    Args:
        parser: Command parser
        argv: Command line arguments
        profile: Profile name to use

    Returns:
        None if pipeline executed successfully

    Raises:
        PypeError: If no queue systems available or pipeline execution fails
    """
    # Get available queue systems
    queues = get_modules_names(PYPE_QUEUES)
    if len(queues) < 1:
        raise PypeError(
            f"There are no queues in {PYPE_QUEUES.__path__[0]} to run a pipeline!!"
        )
    try:
        default_q = PYPE_QUEUES.default
    except AttributeError:
        default_q = queues[0]

    # Add common arguments to parser
    parser.add_argument(
        "--queue",
        dest="queue",
        action="store",
        choices=queues,
        default=default_q,
        help=("Select the queuing system to run the pipeline. Default %s" % default_q),
    )
    parser.add_argument(
        "--log",
        dest="log",
        type=str,
        default=PYPE_LOGDIR,
        help=("Path used to write the pipeline logs. Default %s" % PYPE_LOGDIR),
    )
    parser.add_argument(
        "--run-name",
        dest="run_name",
        type=str,
        default=None,
        help=(
            "Display name for this pipeline run (for tracking/reporting in compute.bio). "
            "If not specified, the pipeline name from the definition will be used. "
            "Example: --run-name 'Alignment Sample GBM00409N'"
        ),
    )

    # Load ALL pipelines first
    all_pipelines: Dict[str, Any] = get_pipelines(None, {})

    # Filter to only templated pipelines
    templated_pipelines = get_templated_pipelines(all_pipelines)

    if not templated_pipelines:
        raise PypeError(
            "No pipelines with template_paths found. "
            "Template_paths must be defined in pipeline YAML info section."
        )

    # Build metavar with only templated pipelines
    metavar_str = "{%s}" % ",".join(sorted(templated_pipelines.keys()))
    lastparsers = parser.add_subparsers(dest="pipeline", metavar=metavar_str)

    # Add only templated pipelines to subparsers
    for pipe_name in sorted(templated_pipelines.keys()):
        pipeline = templated_pipelines[pipe_name]
        pipeline_parser = lastparsers.add_parser(
            pipe_name,
            help=pipeline.info.get("description", ""),
            add_help=False,
        )
        # Just set description, don't add required arguments yet to avoid consuming args during parse_known_args()
        pipeline_parser.description = pipeline.info.get("description", "")

    # Parse known arguments
    args, extra = parser.parse_known_args(argv)

    try:
        used_pipeline = args.pipeline
        if used_pipeline in templated_pipelines.keys():
            # If no extra arguments provided, show help for this pipeline
            if not extra:
                # Build and show help for this pipeline
                pipeline = templated_pipelines[used_pipeline]
                pipeline_parser = lastparsers.choices[used_pipeline]
                build_run_argparse(pipeline, pipeline_parser)
                return pipeline_parser.print_help()

            pipeline = templated_pipelines[used_pipeline]
            profile_dict: Dict[str, Any] = get_profiles({})
            try:
                profile_obj = profile_dict[profile]
            except KeyError:
                profile_obj = profile_dict[list(profile_dict.keys())[0]]

            # Extract user args and build vars dictionary for templates
            user_args, vars_dict = extract_user_args(
                pipeline, extra, profile_obj.__name__
            )

            # Resolve templates
            resolved_args = resolve_templates(pipeline, vars_dict)

            # Create directories
            create_template_directories(
                resolved_args, pipeline.info.get("template_paths", {})
            )

            # Determine log directory
            log_dir = args.log
            if log_dir == PYPE_LOGDIR and "logs" in resolved_args:
                # User didn't explicitly set --log, and we have a templated log path
                log_dir = resolved_args["logs"]

            # Create logger
            log = PypeLogger(
                "%s_%s" % (generate_uid(), used_pipeline), log_dir, profile_obj
            )

            try:
                log.log.info(f"Starting pipeline run with template resolution")

                # Build full argv for pipeline submission
                # Include resolved template arguments only (skip template variables and non-arg templates like 'logs')
                full_argv = []

                # Get all actual pipeline arguments (from %(name)s tags in steps)
                all_step_args = set()
                for item in pipeline.pipelineitems:
                    arguments_items = dump_arguments(item.arguments)
                    for arg in arguments_items:
                        if hasattr(arg, "value") and arg.value:
                            arg_str = arg.value
                            if arg_str.startswith("%(") and arg_str.endswith(")s"):
                                clean_arg = arg_str[2:-2]
                                all_step_args.add(clean_arg)

                # Add resolved template arguments that are actually used in pipeline
                for arg_name, resolved_path in resolved_args.items():
                    if arg_name in all_step_args:
                        full_argv.extend([f"--{arg_name}", resolved_path])

                # Add user-provided arguments that are actually pipeline arguments
                template_arg_names = set(pipeline.info.get("template_paths", {}).keys())
                for arg_name, arg_value in user_args.items():
                    if arg_name not in template_arg_names and arg_name in all_step_args:
                        if isinstance(arg_value, bool):
                            if arg_value:
                                full_argv.append(f"--{arg_name}")
                        else:
                            full_argv.extend([f"--{arg_name}", str(arg_value)])

                log.log.info("Template paths resolved and directories created")
                log.log.info(
                    f"Submitting pipeline {used_pipeline} with resolved arguments"
                )

                # Submit pipeline using existing pipeline submission logic
                pipeline.submit(
                    lastparsers, full_argv, args.queue, profile_obj.__name__, log
                )
                log.log.info("Pipeline %s terminated" % log.__name__)

                # Write pipeline metadata

                _write_pipeline_metadata(
                    log,
                    used_pipeline,
                    args.run_name,
                    vars(args),
                    args.queue,
                    profile_obj.__name__,
                    pipeline_obj=pipeline,
                )
                _write_pipeline_environment(log)

                # Execute post-run processes
                log.log.info(
                    "Execute post run processes of queue %s, if any" % args.queue
                )
                post_run = get_module_method(PYPE_QUEUES, args.queue, "post_run")
                if post_run is not None:
                    post_run(log)
            except KeyboardInterrupt:
                log.log.info("Shutdown requested (Ctrl+C)")
                sys.exit(0)
            return
        try:
            if args.pipeline is None:
                return parser.print_help()
            return parser.parse_args(args)
        except AttributeError:
            return parser.print_help()
    except IndexError:
        return parser.print_help()
    except KeyError as e:
        raise PypeError(
            f"Missing template variable: {e.args[0]}. "
            "Check that all required template variables are provided."
        ) from e


def run(
    subparsers: _SubParsersAction, module_name: str, argv: List[str], profile: str
) -> Optional[Any]:
    """Module entry point for 'pype run' command.

    Args:
        subparsers: ArgumentParser subparsers
        module_name: Module name ('run')
        argv: Command-line arguments
        profile: Profile name

    Returns:
        Result from run_args processing
    """
    return run_args(add_parser(subparsers, module_name), argv, profile)
