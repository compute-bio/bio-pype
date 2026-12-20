import logging
from pathlib import Path
from typing import ClassVar

from pype import __config__, argparse
from pype.misc import SubcommandHelpFormatter

# Import command handlers
from pype.registry.commands import (
    cmd_init,
    cmd_install,
    cmd_list,
    cmd_manifest,
    cmd_path,
    cmd_publish,
    cmd_remove,
    cmd_search,
    cmd_sync,
    cmd_update,
)


class RegistryHelpFormatter(SubcommandHelpFormatter):
    """Separates the commands a workflow user needs from the publishing ones.

    Reading the flat list gave no clue which half of the tool a command
    belonged to; the split mirrors how docs/registry.rst is organised.
    """

    CATEGORIES: ClassVar[dict[str, list[str]]] = {
        "Using workflows": [
            "sync",
            "search",
            "install",
            "list",
            "path",
            "update",
            "remove",
        ],
        "Publishing workflows (developers)": ["init", "publish", "manifest"],
    }


def add_parser(subparsers, module_name):
    return subparsers.add_parser(
        module_name,
        help="Manage bio-pype workflows",
        description="Workflow manager for bio-pype",
        formatter_class=RegistryHelpFormatter,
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
    sync_parser = subparsers.add_parser(
        "sync", help="Sync registry or registries"
    )
    sync_parser.add_argument(
        "url",
        nargs="?",
        default=None,
        help="Registry URL to sync (if omitted, syncs all registered registries)",
    )

    # install command
    install_parser = subparsers.add_parser("install", help="Install workflow")
    install_parser.add_argument(
        "package",
        help="Workflow name or name==version (e.g., qc or qc==2025.12.31-1)",
    )

    # list command
    list_parser = subparsers.add_parser("list", help="List installed workflows")

    # search command
    search_parser = subparsers.add_parser(
        "search", help="Search available workflows"
    )
    search_parser.add_argument(
        "query",
        nargs="?",
        default=None,
        help="Search term (optional, shows all if omitted)",
    )
    search_parser.add_argument(
        "-a",
        "--all",
        action="store_true",
        default=False,
        help="Show all versions, maintainer, tags, homepage and repository",
    )

    # update command
    update_parser = subparsers.add_parser("update", help="Update workflow")
    update_parser.add_argument("package", help="Workflow name")

    # remove command
    remove_parser = subparsers.add_parser("remove", help="Remove workflow")
    remove_parser.add_argument("package", help="Workflow name")

    # init command
    init_parser = subparsers.add_parser(
        "init", help="Initialize a new registry (creates repo.yaml)"
    )
    init_parser.add_argument(
        "path",
        nargs="?",
        default=None,
        help="Path to registry directory (default: current directory)",
    )
    init_parser.add_argument(
        "--name", default=None, help="Registry name (default: directory name)"
    )
    init_parser.add_argument(
        "--description", default="", help="Registry description"
    )
    init_parser.add_argument(
        "--maintainer", default="", help="Maintainer name/email"
    )

    # manifest command
    manifest_parser = subparsers.add_parser(
        "manifest",
        help="Rebuild manifest from version files (like ebuild digest)",
    )
    manifest_parser.add_argument(
        "path",
        nargs="?",
        default=None,
        help="Path to a registry folder or subfolder (e.g., ~/.bio_pype/cache/registries/my_custom_registry, or sci-bioinformatics/qc, or . for current dir)",
    )

    # path command
    path_parser = subparsers.add_parser(
        "path",
        help="Print local path of an installed workflow version",
        description=(
            "Resolves the local path for an installed workflow version.\n\n"
            "Usage:\n"
            "  source pype-activate qc==2025.12.31-1          # bash/zsh\n"
            "  export PYPE_MODULES=$(pype registry path qc==2025.12.31-1)\n"
            "  set -x PYPE_MODULES (pype registry path qc==2025.12.31-1)  # fish"
        ),
    )
    path_parser.add_argument(
        "package",
        help="Workflow name==version (e.g. qc==2025.12.31-1)",
    )

    # publish command
    publish_parser = subparsers.add_parser(
        "publish",
        help="Publish a new version of a workflow module to the registry",
    )
    publish_parser.add_argument(
        "module",
        help="Path to workflow module directory",
    )
    publish_parser.add_argument(
        "package_dir",
        help="Destination package directory in the registry (e.g. ~/registry/sci-genomics/somatic/)",
    )

    args, extra = parser.parse_known_args(argv)

    if not args.command:
        parser.print_help()
        return 0

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    # Route to appropriate command handler
    command_map = {
        "init": cmd_init,
        "publish": cmd_publish,
        "sync": cmd_sync,
        "install": cmd_install,
        "list": cmd_list,
        "search": cmd_search,
        "update": cmd_update,
        "remove": cmd_remove,
        "path": cmd_path,
        "manifest": cmd_manifest,
    }

    handler = command_map.get(args.command)
    if handler:
        return handler(args)
    else:
        parser.print_help()
        return 1


def registry(subparsers, module_name, argv, profile):
    """Main entry point for registry command.

    Returns the handler's exit code so a failed command is detectable by a
    caller; dropping it made every failure exit 0.
    """
    return registry_args(add_parser(subparsers, module_name), argv)
