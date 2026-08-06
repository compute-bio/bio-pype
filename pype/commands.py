#!/usr/bin/env python
# -*- coding: utf-8 -*-

import sys

import pype.modules
from pype.__config__ import PYPE_PROFILES, PYPE_TRACEBACK
from pype.__version__ import AUTHOR, DATE, VERSION
from pype.exceptions import ProfileError, PypeError
from pype.misc import DefaultHelpParser, SubcommandHelpFormatter, get_modules
from pype.utils.profiles import get_profiles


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
    try:
        default_p = PYPE_PROFILES.default
    except AttributeError:
        profiles = get_profiles({})
        if "default" in profiles.keys():
            default_p = "default"
        else:
            if len(profiles) > 2:
                raise ProfileError(
                    'no "default" profile set in profiles/__init__.py '
                    "nor a profile named default.yaml was found"
                )
            try:
                default_p = list(profiles.keys())[0]
            except IndexError:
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
            "Choose the pype profile from "
            "the available options ("
            "see pype profiles). "
            "Default: %s"
        )
        % default_p,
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
