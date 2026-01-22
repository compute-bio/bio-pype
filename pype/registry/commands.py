"""Command handlers for registry operations.

This module contains the command handler functions for registry operations
like sync, install, list, search, update, remove, activate, and manifest.
These handlers are called by the CLI in pype/modules/registry.py.
"""

import shutil
import subprocess
import sys
from pathlib import Path

from pype import __config__
from pype.registry.activation import PackageActivator
from pype.registry.conflicts import ConflictResolver
from pype.registry.database import PackageDatabase
from pype.registry.installer import PackageInstaller
from pype.registry.manager import RegistryManager


def cmd_sync(args, cache_dir: Path = None):
    """Sync registry.

    Args:
        args: Argparse namespace with registry and cache attributes
        cache_dir: Cache directory (defaults to PYPE_HOME/cache/.registry_cache)

    Returns:
        Exit code (0 for success)
    """
    if cache_dir is None:
        cache_dir = Path(__config__.PYPE_HOME) / "cache" / ".registry_cache"

    registry_url = getattr(args, "registry", __config__.PYPE_REGISTRY)
    registry = RegistryManager(registry_url, cache_dir)
    print("Syncing registry...")
    registry.sync()
    print("✓ Registry updated")
    return 0


def cmd_install(args, cache_dir: Path = None):
    """Install workflow.

    Args:
        args: Argparse namespace with package, registry, and cache attributes
        cache_dir: Cache directory (defaults to PYPE_HOME/cache/.registry_cache)

    Returns:
        Exit code (0 for success, 1 for failure)
    """
    if cache_dir is None:
        cache_dir = Path(__config__.PYPE_HOME) / "cache" / ".registry_cache"

    # Parse package==version syntax
    if "==" in args.package:
        package_name, version = args.package.split("==", 1)
    else:
        package_name = args.package
        version = None

    registry_url = getattr(args, "registry", __config__.PYPE_REGISTRY)
    registry = RegistryManager(registry_url, cache_dir)
    db = PackageDatabase(cache_dir / "db" / "installed.db")

    # Sync registry if needed
    if not registry.sync_dir.exists():
        print("Syncing registry...")
        registry.sync()

    # Get version if not specified
    if not version:
        version = registry.get_latest_version(package_name)

    if not version:
        print(f"Error: Workflow '{package_name}' not found")
        return 1

    # Get metadata and category
    metadata = registry.get_package_metadata(package_name, version)
    if not metadata:
        print(f"Error: Cannot load metadata for {package_name}@{version}")
        return 1

    category = registry.get_package_category(package_name)
    if not category:
        category = "unknown"

    # Check if switching from a different version with conflicts
    current_pkg = db.get_package(package_name)
    if current_pkg and current_pkg["version"] != version:
        # Check for conflicts when switching versions
        resolver = ConflictResolver(cache_dir, db)
        conflicts = resolver.detect_conflicts(package_name, metadata)
        modified_by_user = [
            p
            for p, c in conflicts.items()
            if c["status"] in ["conflict", "user_modified", "user_modified_no_upstream"]
        ]

        if modified_by_user:
            print(f"\n⚠ Switching from {current_pkg['version']} → {version}")
            print("You modified these files in current version:")
            for file_path in modified_by_user:
                print(f"  • {file_path}")
            print("\nOld version will be preserved on disk.")

            response = input("\nProceed? [y/n] ").strip().lower()
            if response != "y":
                print("Installation cancelled")
                return 0

    # Install
    installer = PackageInstaller(cache_dir, db)

    print(f"Installing {package_name} {version}...")
    if installer.install(metadata, version, category=category):
        print(f"✓ Installed {package_name} {version}")
        return 0
    else:
        return 1


def cmd_list(args, cache_dir: Path = None):
    """List installed workflows and all versions.

    Args:
        args: Argparse namespace
        cache_dir: Cache directory (defaults to PYPE_HOME/cache/.registry_cache)

    Returns:
        Exit code (0 for success)
    """
    if cache_dir is None:
        cache_dir = Path(__config__.PYPE_HOME) / "cache" / ".registry_cache"

    db = PackageDatabase(cache_dir / "db" / "installed.db")
    packages = db.get_installed_packages()

    if not packages:
        print("No workflows installed")
        return 0

    print("Installed workflows:")

    # Group by package name
    by_package = {}
    for pkg in packages:
        name = pkg["name"]
        if name not in by_package:
            by_package[name] = []
        by_package[name].append(pkg)

    # Show packages with versions
    for pkg_name in sorted(by_package.keys()):
        versions = sorted(
            by_package[pkg_name], key=lambda p: p["version"], reverse=True
        )
        for i, pkg in enumerate(versions):
            marker = "●" if pkg["is_current"] else " "
            if i == 0:
                # First line shows package name
                print(f"  {marker} {pkg_name:28} {pkg['version']}")
            else:
                # Other versions indented
                print(f"    {pkg['version']}")

    return 0


def cmd_search(args, cache_dir: Path = None):
    """Search available workflows.

    Args:
        args: Argparse namespace with query, registry, and cache attributes
        cache_dir: Cache directory (defaults to PYPE_HOME/cache/.registry_cache)

    Returns:
        Exit code (0 for success)
    """
    if cache_dir is None:
        cache_dir = Path(__config__.PYPE_HOME) / "cache" / ".registry_cache"

    registry_url = getattr(args, "registry", __config__.PYPE_REGISTRY)
    registry = RegistryManager(registry_url, cache_dir)

    # Sync registry if needed
    if not registry.sync_dir.exists():
        print("Syncing registry...")
        registry.sync()

    # Get all packages
    packages = registry.list_packages()

    if not packages:
        print("No workflows available")
        return 0

    # Filter by query if provided
    query = getattr(args, "query", None)
    if query:
        query_lower = query.lower()
        packages = [p for p in packages if query_lower in p.lower()]

    if not packages:
        print(f"No workflows found matching '{query}'")
        return 0

    print(f"Available workflows ({len(packages)}):")
    for pkg in sorted(packages):
        latest = registry.get_latest_version(pkg)
        print(f"  {pkg:30} {latest}")

    return 0


def cmd_update(args, cache_dir: Path = None):
    """Update workflow.

    Args:
        args: Argparse namespace with package, registry, and cache attributes
        cache_dir: Cache directory (defaults to PYPE_HOME/cache/.registry_cache)

    Returns:
        Exit code (0 for success, 1 for failure)
    """
    if cache_dir is None:
        cache_dir = Path(__config__.PYPE_HOME) / "cache" / ".registry_cache"

    registry_url = getattr(args, "registry", __config__.PYPE_REGISTRY)
    registry = RegistryManager(registry_url, cache_dir)
    db = PackageDatabase(cache_dir / "db" / "installed.db")

    # Sync registry if needed
    if not registry.sync_dir.exists():
        print("Syncing registry...")
        registry.sync()

    # Check if installed
    pkg = db.get_package(args.package)
    if not pkg:
        print(f"Error: {args.package} not installed")
        return 1

    current_version = pkg["version"]
    new_version = registry.get_latest_version(args.package)

    if not new_version:
        print(f"Error: {args.package} not found in registry")
        return 1

    if new_version == current_version:
        print(f"✓ {args.package} already at latest version ({current_version})")
        return 0

    print(f"Updating {args.package}: {current_version} → {new_version}")

    # Get metadata
    new_metadata = registry.get_package_metadata(args.package, new_version)
    if not new_metadata:
        print(f"Error: Cannot load metadata for {new_version}")
        return 1

    # Detect conflicts
    resolver = ConflictResolver(cache_dir, db)
    conflicts = resolver.detect_conflicts(args.package, new_metadata)

    # Show what's changing
    modified_by_user = [
        p
        for p, c in conflicts.items()
        if c["status"] in ["conflict", "user_modified", "user_modified_no_upstream"]
    ]

    if modified_by_user:
        print("\n⚠ You modified these files:")
        for file_path in modified_by_user:
            print(f"  • {file_path}")
        print("\nBackup will be created before update.")

        # Ask for confirmation
        response = input("\nProceed with update? [y/n] ").strip().lower()
        if response != "y":
            print("Update cancelled")
            return 0

    # Install new version
    category = pkg["category"]
    installer = PackageInstaller(cache_dir, db)

    print(f"\nDownloading {args.package} {new_version}...")
    if not installer.install(new_metadata, new_version, force=True, category=category):
        print("Installation failed")
        return 1

    print(f"✓ Updated to {new_version}")

    if modified_by_user:
        old_version_dir = (
            cache_dir / "installed" / category / args.package / current_version
        )
        print(f"\nYour modified version saved at:")
        print(f"  {old_version_dir}")
        print(f"\nYou can compare and manually merge changes if needed.")

    return 0


def cmd_remove(args, cache_dir: Path = None):
    """Remove workflow version(s).

    Args:
        args: Argparse namespace with package attribute
        cache_dir: Cache directory (defaults to PYPE_HOME/cache/.registry_cache)

    Returns:
        Exit code (0 for success, 1 for failure)
    """
    if cache_dir is None:
        cache_dir = Path(__config__.PYPE_HOME) / "cache" / ".registry_cache"

    db = PackageDatabase(cache_dir / "db" / "installed.db")

    # Parse package==version syntax
    if "==" in args.package:
        package_name, version = args.package.split("==", 1)
    else:
        package_name = args.package
        version = None

    # Get versions to remove
    if version:
        # Specific version
        versions = [
            v for v in db.get_package_versions(package_name) if v["version"] == version
        ]
        if not versions:
            print(f"Error: {package_name}=={version} not installed")
            return 1
    else:
        # All versions of package
        versions = db.get_package_versions(package_name)
        if not versions:
            print(f"Error: {package_name} not installed")
            return 1

    # Show what will be removed
    if version:
        print(f"Remove {package_name} {version}?")
    else:
        print(f"Remove all versions of {package_name}:")
        for v in versions:
            marker = "●" if v["is_current"] else " "
            print(f"  {marker} {v['version']}")

    response = input("[y/n] ").strip().lower()
    if response != "y":
        print("Remove cancelled")
        return 0

    # Remove versions
    for v in versions:
        category = v["category"]
        ver = v["version"]
        pkg_path = cache_dir / "installed" / category / package_name / ver

        # Remove directory
        shutil.rmtree(pkg_path, ignore_errors=True)

        # Remove from database
        db.remove_package(package_name, ver)

        print(f"✓ Removed {package_name} {ver}")

    # If we removed the current version, set another version as current
    remaining = db.get_package_versions(package_name)
    if remaining and not db.get_package(package_name):
        # No current version set, set the most recent remaining as current
        remaining_sorted = sorted(remaining, key=lambda x: x["version"], reverse=True)
        newest = remaining_sorted[0]
        db.set_current_version(package_name, newest["version"])
        print(f"✓ Set {newest['version']} as current")

    return 0


def cmd_manifest(args, cache_dir: Path = None):
    """Rebuild manifest files from version YAML files.

    Like 'ebuild digest' in Gentoo - scans for all version files and
    updates manifest.yaml with complete version list and latest version.

    Args:
        args: Argparse namespace with path attribute
        cache_dir: Cache directory (not used in this command)

    Returns:
        Exit code (0 for success, 1 for failure)
    """
    # Import RegistryBuilder for manifest rebuilding
    try:
        from pype.registry.builder import RegistryBuilder
    except ImportError:
        print("Error: RegistryBuilder module not found")
        print("Make sure pype.registry.builder exists")
        return 1

    # Determine target path
    path_arg = getattr(args, "path", None)
    if path_arg:
        target_path = Path(path_arg).expanduser().resolve()
    else:
        # Use current directory
        target_path = Path.cwd()

    # Verify path exists
    if not target_path.exists():
        print(f"Error: Path does not exist: {path_arg}")
        return 1

    print(f"Digesting manifest in: {target_path}")

    # Check if this is a registry root (contains sci-bioinformatics/)
    if (target_path / "sci-bioinformatics").exists():
        # This is a registry root - rebuild all manifests
        builder = RegistryBuilder(str(target_path))
        packages = builder.list_packages()

        if not packages:
            print("No packages found")
            return 0

        print(f"Found {len(packages)} packages\n")
        updated = 0
        for pkg_name in sorted(packages):
            try:
                manifest_path = builder.rebuild_manifest(pkg_name)
                import yaml

                with open(manifest_path) as f:
                    manifest = yaml.safe_load(f)
                versions = manifest.get("versions", [])
                latest = manifest.get("latest")
                marker = " " if versions else "✗"
                print(
                    f"  {marker} {pkg_name:30} {len(versions)} versions (latest: {latest})"
                )
                updated += 1
            except ValueError as e:
                print(f"  ✗ {pkg_name:30} Error: {e}")

        print(f"\n✓ Updated {updated} manifest(s)")
        return 0

    # Check if this is a package folder (contains *-YYYY.MM.DD-N.yaml files)
    elif target_path.parent.is_dir():
        # This might be a package folder - try to digest it
        yaml_files = list(target_path.glob("*-*.yaml"))
        if yaml_files:
            # This looks like a package folder
            pkg_name = target_path.name
            print(f"Digesting package folder: {pkg_name}\n")

            try:
                # Find the registry root
                registry_root = target_path
                while registry_root.parent != registry_root:
                    if (registry_root / "sci-bioinformatics").exists() or (
                        registry_root.parent / "sci-bioinformatics"
                    ).exists():
                        if (registry_root.parent / "sci-bioinformatics").exists():
                            registry_root = registry_root.parent
                        break
                    registry_root = registry_root.parent

                builder = RegistryBuilder(str(registry_root))

                # Extract package name from path (last component)
                manifest_path = builder.rebuild_manifest(pkg_name)

                import yaml

                with open(manifest_path) as f:
                    manifest = yaml.safe_load(f)

                versions = manifest.get("versions", [])
                latest = manifest.get("latest")

                print(f"✓ Rebuilt: {manifest_path}")
                print(f"  Versions: {len(versions)}")
                print(f"  Latest: {latest}")
                for v in versions:
                    marker = "●" if v == latest else " "
                    print(f"    {marker} {v}")

                return 0
            except Exception as e:
                print(f"Error: {e}")
                return 1
        else:
            print(f"Error: {target_path} does not contain version YAML files")
            print("Usage: pype registry manifest /path/to/registry")
            print("   or: pype registry manifest /path/to/package/folder")
            print("   or: pype registry manifest (for current directory)")
            return 1

    else:
        print(f"Error: {target_path} is not a recognized registry structure")
        print(
            "Expected: a folder containing 'sci-bioinformatics/', or a package folder with *-YYYY.MM.DD-N.yaml files"
        )
        return 1


def cmd_activate(args, cache_dir: Path = None):
    """Activate workflow(s) for use with bio-pype.

    Updates ~/.bio_pype/config with PYPE_MODULES setting.

    Args:
        args: Argparse namespace with package, registry, and cache attributes
        cache_dir: Cache directory (defaults to PYPE_HOME/cache/.registry_cache)

    Returns:
        Exit code (0 for success, 1 for failure)
    """
    if cache_dir is None:
        cache_dir = Path(__config__.PYPE_HOME) / "cache" / ".registry_cache"

    db = PackageDatabase(cache_dir / "db" / "installed.db")
    registry_url = getattr(args, "registry", __config__.PYPE_REGISTRY)
    registry = RegistryManager(registry_url, cache_dir)
    activator = PackageActivator(cache_dir, registry)

    package_arg = getattr(args, "package", None)
    if package_arg:
        # Parse package==version syntax
        if "==" in package_arg:
            package_name, version = package_arg.split("==", 1)
            # Find specific version
            versions = [
                v
                for v in db.get_package_versions(package_name)
                if v["version"] == version
            ]
            if not versions:
                print(
                    f"Error: {package_name}=={version} not installed", file=sys.stderr
                )
                return 1
            # Switch to this version before activating
            db.set_current_version(package_name, version)

        # Activate the package (will use current version)
        if not activator.activate(package_arg.split("==")[0]):
            return 1
        return 0
    else:
        # Activate all installed packages
        if not activator.activate(None):
            return 1
        return 0


def cmd_create_version(args, cache_dir: Path = None):
    """Generate version YAML file from workflow module.

    Args:
        args: Argparse namespace with module_path, output, maintainer, and tags attributes
        cache_dir: Cache directory (not used in this command)

    Returns:
        Exit code (0 for success, 1 for failure)
    """
    try:
        from pype.registry.snippet_registry import SnippetRegistry
    except ImportError:
        print("Error: snippet_registry module not found", file=sys.stderr)
        return 1

    module_path = Path(args.module_path).resolve()
    output_dir = Path(args.output).resolve()

    if not module_path.exists():
        print(f"Error: Module path does not exist: {module_path}", file=sys.stderr)
        return 1

    if not module_path.is_dir():
        print(f"Error: Module path must be a directory: {module_path}", file=sys.stderr)
        return 1

    if not output_dir.exists():
        print(f"Error: Output directory does not exist: {output_dir}", file=sys.stderr)
        return 1

    print(f"Generating version YAML for {module_path.name}...")

    try:
        # Verify clean working tree (only for this module)
        _verify_clean_working_tree(module_path)

        # Generate YAML from module
        registry = SnippetRegistry(str(module_path))
        git_info = registry.git_info

        if not git_info:
            raise ValueError(f"Module is not in a git repository: {module_path}")

        version = git_info.version_string()
        if not version:
            raise ValueError(f"Cannot determine version from git commit date")

        # Generate the manifest (which contains all the metadata)
        manifest = registry.generate_manifest(name=module_path.name)

        # Build the version data dict similar to manifest.save()
        workflow_info = {"name": manifest.name, "version": version}
        if manifest.description:
            workflow_info["description"] = manifest.description

        version_data = {
            "version": version,
            "source": {
                "repo": git_info._normalize_remote_url().split("/")[-1]
                if git_info
                else "",
                "commit": git_info.commit if git_info else "",
                "date": git_info.iso_date() if git_info else "",
                "path": git_info.get_path_from_repo_root(module_path)
                if git_info
                else str(module_path),
            },
            "workflow": workflow_info,
            "snippets": [s.to_dict(lean=False) for s in manifest.snippets],
            "pipelines": [p.to_dict(lean=False) for p in manifest.pipelines],
        }

        # Add optional metadata fields
        maintainer = getattr(args, "maintainer", "")
        tags = getattr(args, "tags", [])

        if maintainer:
            version_data["maintainer"] = maintainer
        if tags:
            version_data["tags"] = tags

        # Only include profiles if present
        if manifest.profiles:
            version_data["profiles"] = [
                p.to_dict(lean=False) for p in manifest.profiles
            ]

        # Write YAML file
        import yaml

        yaml_filename = f"{module_path.name}-{version}.yaml"
        yaml_path = output_dir / yaml_filename

        with open(yaml_path, "w") as f:
            yaml.dump(version_data, f, default_flow_style=False, sort_keys=False)

        print(f"✓ Created {yaml_filename}")
        print(f"  Location: {yaml_path}")
        return 0

    except ValueError as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"✗ Failed to create version YAML: {e}", file=sys.stderr)
        import traceback

        traceback.print_exc()
        return 1


def _verify_clean_working_tree(module_path: Path) -> None:
    """Verify no uncommitted changes in the specific module.

    Only checks files within the module directory, ignoring changes in other modules.

    Raises:
        ValueError: If there are uncommitted or untracked files in this module.
    """
    # Get the git repo root
    result = subprocess.run(
        ["git", "-C", str(module_path), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )

    if result.returncode != 0:
        raise ValueError(f"Failed to get git root: {result.stderr}")

    repo_root = Path(result.stdout.strip())
    module_abs_path = Path(module_path).resolve()

    # Get relative path from repo root to module
    try:
        rel_module_path = module_abs_path.relative_to(repo_root)
    except ValueError:
        raise ValueError(
            f"Module {module_path} is not within git repository {repo_root}"
        )

    # Get git status for the entire repo
    result = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )

    if result.returncode != 0:
        raise ValueError(f"git status failed: {result.stderr}")

    # Filter status output to only files within this module
    module_changes = []
    for line in result.stdout.split("\n"):
        if not line.strip():
            continue
        # Format: "XY filename"
        # Extract the filename (everything after the first 3 characters)
        filename = line[3:].strip()
        # Check if file is within this module
        if filename.startswith(str(rel_module_path)):
            module_changes.append(line)

    if module_changes:
        print("Error: Module has uncommitted or untracked changes:", file=sys.stderr)
        print("\n".join(module_changes), file=sys.stderr)
        raise ValueError("Please commit all changes before creating version")
