"""Profile command-line interface module.

This module provides the command-line interface for profile management:
- Profile validation and checking
- Software/tool version verification
- Resource path validation
- Profile information display

The module serves as the entry point for the 'pype profiles' command.

Example:
    pype profiles info
    pype profiles check my_profile
    pype profiles check my_profile --files
"""

import subprocess

from pype.__config__ import (
    PYPE_DOCKER,
    PYPE_EDITOR,
    PYPE_LOGDIR,
    PYPE_SINGULARITY_CACHE,
    PYPE_TMP,
)
from pype.argparse import ArgumentParser, _SubParsersAction
from pype.logger import PypeLogger
from pype.utils.profiles import (
    check_profile_files,
    get_profiles,
    print_checks,
    pull_profile_images,
    validate_all_programs,
)


def add_parser(subparsers: _SubParsersAction, module_name: str) -> ArgumentParser:
    """Add profile command parser."""
    return subparsers.add_parser(
        module_name,
        help="Manage execution profiles",
        description="Configure and validate execution environments",
        add_help=False,
    )


def profiles_args(parser, argv):
    lastparsers = parser.add_subparsers(dest="profile")
    lastparsers.add_parser(
        "info", add_help=False, help="Retrieve details from available profiles"
    )
    lastparsers.add_parser("check", add_help=False, help="Check if a profile is valid")
    lastparsers.add_parser(
        "edit", add_help=False, help="Edit a profile to adjust files paths"
    )
    lastparsers.add_parser(
        "pull", add_help=False, help="Pull Singularity images for a profile"
    )
    args, extra = parser.parse_known_args(argv)
    profiles_list = get_profiles({})
    if args.profile == "info":
        info_profiles(lastparsers, profiles_list, extra)
    elif args.profile == "check":
        check_profiles(lastparsers, profiles_list, extra)
    elif args.profile == "edit":
        edit_profiles(lastparsers, profiles_list, extra)
    elif args.profile == "pull":
        pull_profiles(lastparsers, profiles_list, extra)
    else:
        parser.print_help()


def profiles(subparsers, module_name, argv, profile):
    profiles_args(add_parser(subparsers, module_name), argv)


def edit_profiles(parser, profiles_list, argv):
    subparser = parser.add_parser("edit", add_help=False)
    subparser.add_argument(
        "name",
        action="store",
        choices=profiles_list.keys(),
        help="Name of profile to edit",
    )
    args = subparser.parse_args(argv)
    profile = profiles_list[args.name]
    subprocess.run([PYPE_EDITOR, profile.__path__])


def check_profiles(parser, profiles_list, argv):
    subparser = parser.add_parser("check", add_help=False)
    subparser.add_argument(
        "name",
        action="store",
        choices=profiles_list.keys(),
        help="Name of profile to check",
    )
    subparser.add_argument(
        "-f",
        "--files",
        dest="files",
        action="store_true",
        help="Check only the Profile files",
    )
    subparser.add_argument(
        "-p",
        "--programs",
        dest="programs",
        action="store_true",
        help="Check only the Profile programs",
    )
    subparser.add_argument(
        "--log",
        dest="log",
        type=str,
        default=PYPE_LOGDIR,
        help=("Path used to write the profile check logs. Default %s" % PYPE_LOGDIR),
    )
    args = subparser.parse_args(argv)
    profile = profiles_list[args.name]

    # Create logger for validation
    log = PypeLogger(f"{args.name}_profile_check", path=args.log, profile=profile)

    if args.files == args.programs:
        files = True
        programs = True
    else:
        files = args.files
        programs = args.programs
    if files is True:
        files_check = check_profile_files(profiles_list[args.name])
        print_checks(files_check, profile.files)
    if programs is True:
        programs_check = validate_all_programs(profile, log)
        print_checks(programs_check, profile.programs)


def info_profiles(parser, profiles_list, argv):
    subparser = parser.add_parser("info", add_help=False)
    subparser.add_argument(
        "-p",
        "--profile",
        dest="profile",
        action="store",
        choices=profiles_list.keys(),
        help="Print details of a selected profile",
    )
    subparser.add_argument(
        "-a", "--all", dest="all", action="store_true", help="List all profiles"
    )
    args = subparser.parse_known_args(argv)[0]
    if args.all:
        for profile in profiles_list:
            print("%s:\t%s" % (profile, profiles_list[profile].info["description"]))
    elif args.profile:
        used_profile = args.profile
        if used_profile in profiles_list.keys():
            profiles_list[used_profile].describe()
    else:
        subparser.print_help()


def pull_profiles(parser, profiles_list, argv):
    """Pull container images and check/create conda environments for a profile.

    Fetches all docker-namespace container images in a profile to the
    Singularity cache or Docker. Checks conda-namespace environments and
    optionally creates them from embedded specifications. Images and
    environments are stored using paths that match the Namespace class
    construction.

    Args:
        parser: Argument subparsers object
        profiles_list: Dict of available profiles
        argv: Command-line arguments
    """
    subparser = parser.add_parser("pull", add_help=False)
    subparser.add_argument(
        "name",
        action="store",
        choices=profiles_list.keys(),
        help="Name of profile to pull images for",
    )
    subparser.add_argument(
        "--force",
        dest="force",
        action="store_true",
        help="Re-pull images even if they already exist",
    )
    subparser.add_argument(
        "--cache",
        dest="cache",
        action="store",
        default=PYPE_SINGULARITY_CACHE,
        help=f"Singularity cache directory (default: {PYPE_SINGULARITY_CACHE})",
    )

    subparser.add_argument(
        "--tmp",
        dest="tmp",
        action="store",
        default=PYPE_TMP,
        help=f"Temporary directory used by conda or singularity (default: {PYPE_TMP})",
    )

    subparser.add_argument(
        "--conda",
        dest="conda",
        action="store",
        default=None,
        help="Path to conda executable (default: PYPE_CONDA environment variable)",
    )
    subparser.add_argument(
        "--create",
        dest="create",
        action="store_true",
        help="Create missing conda environments from profile specifications",
    )
    args = subparser.parse_args(argv)

    profile = profiles_list[args.name]

    # Create a simple logger
    class SimpleLogger:
        """Minimal logger for pull command output."""

        class Log:
            @staticmethod
            def info(msg):
                print(f"INFO: {msg}")

            @staticmethod
            def error(msg):
                print(f"ERROR: {msg}")

            @staticmethod
            def debug(msg):
                pass  # Suppress debug output for cleaner output

        log = Log()

    log = SimpleLogger()

    print(f"Profile: {args.name}")
    print(f"Cache: {args.cache}")
    print("=" * 80)

    # Pull images and check/create conda environments
    results = pull_profile_images(
        profile,
        args.cache,
        PYPE_DOCKER,
        args.tmp,
        log,
        force=args.force,
        conda_exec=args.conda,
        create_conda_envs=args.create,
    )

    # Display results
    print()
    print("Pull Results:")
    print("-" * 80)

    success_count = 0
    failed_count = 0
    skipped_count = 0

    for program_name, result in results.items():
        status = (
            "OK"
            if result["success"]
            else "ERROR"
            if result["message"].startswith("Not a docker")
            else "ERROR"
        )

        if result["success"]:
            success_count += 1
        elif "skipped" in result["message"].lower():
            skipped_count += 1
        else:
            failed_count += 1

        print(f"  {status} {program_name:20} {result['message']}")

    print("-" * 80)
    print(
        f"Summary: {success_count} success, {failed_count} failed, {skipped_count} skipped"
    )

    if failed_count > 0:
        import sys

        sys.exit(1)
