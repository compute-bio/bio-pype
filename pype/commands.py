#!/usr/bin/env python
# -*- coding: utf-8 -*-

import sys

import pype.modules
from pype.__config__ import PYPE_TRACEBACK
from pype.__version__ import AUTHOR, DATE, VERSION
from pype.exceptions import PypeError
from pype.misc import DefaultHelpParser, SubcommandHelpFormatter, get_modules


def main():
    """CLI entry point.

    Reports pype's own errors as a plain message instead of a traceback: they
    describe a problem with a snippet, pipeline or profile, so the stack that
    produced them is noise for anyone not debugging bio_pype itself. Set
    PYPE_TRACEBACK (env var or config file) to get the traceback back. Any
    other exception is a bug in bio_pype and still raises normally.
    """
    try:
        # Only an int is an exit code; a module returning anything else (or
        # nothing) means success.
        result = _run()
        return result if isinstance(result, int) else 0
    except PypeError as error:
        if PYPE_TRACEBACK:
            raise
        print("\n%s\n" % error, file=sys.stderr)
        print(
            "(set PYPE_TRACEBACK=1 to see the full Python traceback)",
            file=sys.stderr,
        )
        sys.exit(1)


def _run():
    """
    Execute the function with args
    """
    # No implicit default: --profile is required for pipelines/run (each
    # resolves it via _get_profile_object, which errors loudly if it's
    # missing or doesn't match a configured profile) and optional for
    # snippets (which fall back to a warned-about dummy profile).
    default_p = None
    parser = DefaultHelpParser(
        prog="pype",
        formatter_class=lambda prog: SubcommandHelpFormatter(
            prog, max_help_position=20, width=75
        ),
        description=("A python pipeliens manager oriented for bioinformatics"),
        add_help=False,
        epilog="This is version %s - %s - %s" % (VERSION, AUTHOR, DATE),
    )
    parser.add_argument(
        "-p",
        "--profile",
        dest="profile",
        type=str,
        default=default_p,
        help=(
            "Choose the pype profile from the available options "
            "(see pype profiles). Required for pipelines/run; optional "
            "for snippets (runs without one if omitted)."
        ),
    )
    subparsers = parser.add_subparsers(dest="module")

    modules = get_modules(pype.modules, subparsers, {})
    args, extra = parser.parse_known_args()
    try:
        use_module = args.module
        use_profile = args.profile
        if use_module in modules.keys():
            # Propagate the module's exit code so a failed command is
            # detectable by a caller; modules returning None still exit 0.
            return modules[use_module](
                subparsers, use_module, extra, use_profile
            )
        if args.module is None:
            return parser.print_help()
        return parser.parse_args(args)
    except IndexError:
        return parser.print_help()


if __name__ == "__main__":
    sys.exit(main())
