"""Pipeline command-line interface module.

This module provides the command-line interface for pipeline operations:
- Pipeline listing and discovery
- Pipeline execution and monitoring
- Queue system integration
- Logging configuration

The module serves as the entry point for the 'pype pipelines' command.

Example:
    pype pipelines rev_compl_low_fa --input_fa input.fasta
    pype pipelines --queue slurm complex_pipeline --batch_file samples.txt
"""

import os
from typing import Any, Optional, List
from pype.argparse import ArgumentParser, _SubParsersAction

from pype.misc import get_modules_names, get_module_method, generate_uid
from pype.modules.profiles import get_profiles
from pype.utils.pipeline import get_pipelines, get_visible_pipelines
from pype.utils.queues import Progress
from pype.logger import PypeLogger
from pype.__config__ import PYPE_QUEUES, PYPE_LOGDIR
from pype.exceptions import PypeError


def add_parser(subparsers: _SubParsersAction, module_name: str) -> ArgumentParser:
    """Add pipeline command parser.

    Args:
        subparsers: Parent parser's subparsers
        module_name: Name of this module

    Returns:
        Parser for pipeline commands
    """
    return subparsers.add_parser(
        module_name,
        help="Execute pipeline workflows",
        description="Run bioinformatics pipelines with queue system integration",
        add_help=False,
    )


def pipelines_args(
    parser: ArgumentParser, argv: List[str], profile: str
) -> Optional[Any]:
    """Process pipeline command arguments.

    Args:
        parser: Command parser
        argv: Command line arguments
        profile: Profile name to use

    Returns:
        None if pipeline executed successfully, parser namespace otherwise

    Raises:
        Exception: If no queue systems are available
    """
    queues = get_modules_names(PYPE_QUEUES)
    if len(queues) < 1:
        raise PypeError(
            f"There are no queues in {PYPE_QUEUES.__path__[0]} to run a pipeline!!"
        )
    try:
        default_q = PYPE_QUEUES.default
    except AttributeError:
        default_q = queues[0]
    metavar_str = "{%s}" % ",".join(get_visible_pipelines())
    lastparsers = parser.add_subparsers(dest="pipeline", metavar=metavar_str)

    parser.add_argument(
        "--queue",
        dest="queue",
        action="store",
        choices=queues,
        default=default_q,
        help=(
            "Select the queuing system "
            "to run the pipeline. "
            "Default %s" % default_q
        ),
    )
    parser.add_argument(
        "--log",
        dest="log",
        type=str,
        default=PYPE_LOGDIR,
        help=("Path used to write the pipeline logs. " "Default %s" % PYPE_LOGDIR),
    )
    parser.add_argument(
        "--restart",
        dest="restart",
        action="store_true",
        default=False,
        help=(
            "Restart pipeline from scratch, ignoring existing progress file. "
            "Only relevant when used with --progress-file. "
            "By default, each run starts fresh with isolated progress tracking."
        ),
    )
    parser.add_argument(
        "--progress-file",
        dest="progress_file",
        type=str,
        default=None,
        help=(
            "Path to existing progress file for resuming a previous run. "
            "If not specified, a fresh run is started with isolated progress tracking. "
            "Example: --progress-file logs/<UUID>_pipeline_name/progress.json"
        ),
    )
    pipelines_list = get_pipelines(lastparsers, {})
    args, extra = parser.parse_known_args(argv)
    try:
        used_pipeline = args.pipeline
        if used_pipeline in pipelines_list.keys():
            profile_dict = get_profiles({})
            try:
                profile = profile_dict[profile]
            except KeyError:
                profile = profile_dict[profile_dict.keys()[0]]
            log = PypeLogger(
                "%s_%s" % (generate_uid(), used_pipeline), args.log, profile
            )

            # Initialize Progress tracker
            # Each run gets isolated progress tracking in its own log folder
            # Only resume from previous runs when explicitly specified with --progress-file
            if args.progress_file:
                # Explicit resume: user specified a progress file
                progress_file = args.progress_file
                log.log.info(f"Using explicit progress file: {progress_file}")

                if args.restart:
                    # User requested restart despite providing progress file
                    log.log.info("Starting pipeline from scratch (--restart flag)")
                    progress = Progress(used_pipeline, progress_file)
                else:
                    # Attempt to resume from the specified progress file
                    progress = Progress.load(progress_file)
                    if progress:
                        log.log.info(
                            f"Resuming pipeline from existing progress: {progress_file}"
                        )
                        log.log.info(f"Pipeline status: {progress.get_stats()}")
                        if progress.can_resume():
                            log.log.info(
                                "Pipeline can be resumed - continuing from where it left off"
                            )
                        elif progress.is_complete():
                            log.log.info(
                                "Pipeline already completed. Use --restart to run again."
                            )
                            return None
                        else:
                            log.log.warning(
                                "Pipeline has running jobs. Resume may not be possible."
                            )
                    else:
                        # Progress file doesn't exist - create new one at specified location
                        log.log.info(f"Creating new progress file: {progress_file}")
                        progress = Progress(used_pipeline, progress_file)
            else:
                # Default: no explicit progress file - start fresh run with isolated progress
                # Progress is stored in the run-specific log folder
                progress_file = os.path.join(log.__path__, "progress.json")
                log.log.info(
                    f"Starting new pipeline run (progress tracking: {progress_file})"
                )
                progress = Progress(used_pipeline, progress_file)

            # NOTE: Do NOT save progress before pipeline execution
            # The pipeline/queue system will save progress as jobs are tracked
            # This ensures only runs with actual work have persistent state

            pipelines_list[used_pipeline].submit(
                lastparsers, extra, args.queue, profile.__name__, log, progress
            )
            log.log.info("Pipeline %s terminated" % log.__name__)
            log.log.info("Execute post run processes of queue %s, if any" % args.queue)
            post_run = get_module_method(PYPE_QUEUES, args.queue, "post_run")
            if post_run is not None:
                post_run(log)
            return None
        try:
            if args.pipeline is None:
                return parser.print_help()
            return parser.parse_args(args)
        except AttributeError:
            return parser.print_help()
    except IndexError:
        return parser.print_help()


def pipelines(subparsers, module_name, argv, profile):
    args = pipelines_args(add_parser(subparsers, module_name), argv, profile)
    return args
