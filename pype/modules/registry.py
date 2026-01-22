import os
import subprocess
import sys
from pathlib import Path

from pype import __config__, argparse
from pype.exceptions import PypeError
from pype.registry import (
    ConflictResolver,
    PackageActivator,
    PackageDatabase,
    PackageInstaller,
    RegistryManager,
)


def add_parser(subparsers, module_name):
    return subparsers.add_parser(
        module_name,
        help="Manage bio-pype workflows",
        description="Workflow manager for bio-pype",
        epilog="Examples (User):\n"
        "  pype registry search\n"
        "  pype registry install qc\n"
        "  pype registry install qc==2025.12.31-1\n"
        "  pype registry list\n"
        "  pype registry update qc\n"
        "  pype registry activate qc               # Activate latest version\n"
        "  pype registry activate qc==2025.12.31-1 # Activate specific version\n"
        "  pype registry activate                  # Activate all workflows\n"
        "  pype registry remove qc==2025.12.31-1\n"
        "\n"
        "Examples (Developer - version management):\n"
        "  pype registry create-version ~/src/pype_modules/variants\n"
        "  pype registry create-version ~/src/pype_modules/qc --output /tmp\n"
        '  pype registry create-version ~/src/pype_modules/qc --maintainer "John Doe" --tags qc quality-control\n'
        "\n"
        "Examples (Developer - like ebuild digest):\n"
        "  pype registry manifest                                     # Digest current dir\n"
        "  pype registry manifest ~/.bio_pype/cache/.registry_sync    # Digest entire registry\n"
        "  pype registry manifest ~/.bio_pype/cache/.registry_sync/sci-bioinformatics/qc/qc\n",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        add_help=False,
    )


def registry_args(parser, argv):
    """Parse registry subcommands and route to appropriate handlers."""
    parser.add_argument(
        "--cache",
        default=str(Path(__config__.PYPE_HOME) / "cache"),
        help="Cache directory",
    )
    parser.add_argument(
        "--registry",
        default=f"{__config__.PYPE_REGISTRY}",
        help="Registry location (git URL or local path)",
    )

    subparsers = parser.add_subparsers(dest="command", help="Command")

    # sync command
    sync_parser = subparsers.add_parser("sync", help="Update registry")

    # install command
    install_parser = subparsers.add_parser("install", help="Install workflow")
    install_parser.add_argument(
        "package", help="Workflow name or name==version (e.g., qc or qc==2025.12.31-1)"
    )

    # list command
    list_parser = subparsers.add_parser("list", help="List installed workflows")

    # search command
    search_parser = subparsers.add_parser("search", help="Search available workflows")
    search_parser.add_argument(
        "query",
        nargs="?",
        default=None,
        help="Search term (optional, shows all if omitted)",
    )

    # update command
    update_parser = subparsers.add_parser("update", help="Update workflow")
    update_parser.add_argument("package", help="Workflow name")

    # remove command
    remove_parser = subparsers.add_parser("remove", help="Remove workflow")
    remove_parser.add_argument("package", help="Workflow name")

    # manifest command
    manifest_parser = subparsers.add_parser(
        "manifest", help="Rebuild manifest from version files (like ebuild digest)"
    )
    manifest_parser.add_argument(
        "path",
        nargs="?",
        default=None,
        help="Path to registry folder (e.g., ~/.bio_pype/cache/.registry_sync, or sci-bioinformatics/qc/qc, or . for current dir)",
    )

    # activate command
    activate_parser = subparsers.add_parser(
        "activate", help="Activate workflow(s) for use with bio-pype"
    )
    activate_parser.add_argument(
        "package",
        nargs="?",
        default=None,
        help="Workflow name or name==version (activates all if omitted)",
    )

    # create-version command
    create_version_parser = subparsers.add_parser(
        "create-version", help="Generate version YAML file from workflow module"
    )
    create_version_parser.add_argument(
        "module_path",
        help="Path to workflow module (e.g., ~/src/pype_modules/variants)",
    )
    create_version_parser.add_argument(
        "--output",
        default=".",
        help="Output directory for YAML file (default: current directory)",
    )
    create_version_parser.add_argument(
        "--maintainer", default="", help="Package maintainer name"
    )
    create_version_parser.add_argument(
        "--tags",
        nargs="*",
        default=[],
        help="Package tags for searchability (space-separated)",
    )

    args, extra = parser.parse_known_args(argv)

    if not args.command:
        parser.print_help()
        return 0

    # Import command handlers
    from pype.registry.commands import (
        cmd_activate,
        cmd_create_version,
        cmd_install,
        cmd_list,
        cmd_manifest,
        cmd_remove,
        cmd_search,
        cmd_sync,
        cmd_update,
    )

    # Route to appropriate command handler
    command_map = {
        "sync": cmd_sync,
        "install": cmd_install,
        "list": cmd_list,
        "search": cmd_search,
        "update": cmd_update,
        "remove": cmd_remove,
        "activate": cmd_activate,
        "manifest": cmd_manifest,
        "create-version": cmd_create_version,
    }

    handler = command_map.get(args.command)
    if handler:
        return handler(args)
    else:
        parser.print_help()
        return 1


def registry(subparsers, module_name, argv, profile):
    """Main entry point for registry command."""
    registry_args(add_parser(subparsers, module_name), argv)
