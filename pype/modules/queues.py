"""Queues command-line interface module.

This module provides the command-line interface for queues operations
defined in the queue_admin methos


The module serves as the entry point for the 'pype queues' command.

Example:
    pype queues
    pype queues slurm generate_partition_table --output <path>
"""

import sys
from typing import Any, Dict, List, Optional

from pype.__config__ import PYPE_QUEUES, PYPE_LOGDIR
from pype.argparse import ArgumentParser, _SubParsersAction
from pype.exceptions import PypeError
from pype.logger import PypeLogger
from pype.misc import (
    generate_uid,
    get_module_method,
    get_modules_names,
    _DummyProfile
)


def _get_queue_commands(parser: Any) -> dict[str, Any]|None:
    """Get available queue systems.

    Returns:
        Tuple of (list of queue names, default queue name)

    Raises:
        PypeError: If no queue systems are available
    """
    queues_commands = {}
    for queue in get_modules_names(PYPE_QUEUES):
        queue_admin = get_module_method(
            PYPE_QUEUES, queue, 'QueueAdmin')
        if queue_admin:
            queues_commands[queue] = queue_admin()
            queues_commands[queue].add_parser(parser)

    if len(queues_commands) < 1:
        return None
    return queues_commands


def add_parser(subparsers: _SubParsersAction, module_name: str) -> ArgumentParser:
    """Add Queues command parser."""
    return subparsers.add_parser(
        module_name,
        help="Execute queue commands helpers",
        description="Execute queue-specific tasks implemented in pype queues",
        add_help=False,
    )


def queues_args(
    parser: ArgumentParser, argv: List[str], profile: str
) -> Optional[Any]:
    """Process queues command arguments.

    Args:
        parser: Command parser
        argv: Command line arguments
        profile: Profile name to use

    Returns:
        None if the task executed successfully, parser namespace otherwise

    Raises:
        Exception: If no queue systems are available
    """
    lastparsers = parser.add_subparsers(dest="queue")
    parser.add_argument(
        "--log",
        dest="log",
        type=str,
        default=PYPE_LOGDIR,
        help=(f"Path used for the queue commands logs. Default: {PYPE_LOGDIR}"),
    )
    queue_list: Dict[str, Any] = _get_queue_commands(lastparsers)
    args, extra = parser.parse_known_args(argv)
    try:
        used_queue = args.queue
        profile_obj = _DummyProfile()
        if used_queue in queue_list.keys():

            log = PypeLogger(
                "%s_%s" % (generate_uid(), used_queue), args.log, profile_obj
            )
            try:
                log.log.info(
                    f"Logging queue tasks at: {log.__path__}"
                )

                queue_list[used_queue].queue_admin(
                    lastparsers, args.queue, extra, log
                )

            except KeyboardInterrupt:
                log.log.info("Shutdown requested (Ctrl+C)")
                sys.exit(0)
            return
        try:
            if args.queues is None:
                return parser.print_help()
            return parser.parse_args(args)
        except AttributeError:
            return parser.print_help()
    except IndexError:
        return parser.print_help()


def queues(subparsers, module_name, argv, profile):
    args = queues_args(add_parser(subparsers, module_name), argv, profile)
    return args
