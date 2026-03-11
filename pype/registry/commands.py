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
from pype.registry.conflicts import ConflictDetector
from pype.registry.database import PackageDatabase
from pype.registry.installer import PackageInstaller
from pype.registry.manager import RegistryManager


def _cache_dir(cache_dir):
    if cache_dir is None:
        return Path(__config__.PYPE_HOME) / "cache"
    return Path(cache_dir)


def cmd_sync(args, cache_dir: Path = None):
    """Sync one or all registries.

    With a URL: clone/pull that registry into the cache.
    Without a URL: read sync_url from each registries/*/repo.yaml and sync all.

    Returns:
        Exit code (0 for success, 1 if nothing to sync)
    """
    import yaml

    cache_dir = _cache_dir(cache_dir)

    url = getattr(args, "url", None)

    if url:
        urls = [url]
    else:
        # Discover all registered registries from their repo.yaml
        registries_dir = cache_dir / "registries"
        urls = []
        if registries_dir.exists():
            for repo_yaml in sorted(registries_dir.glob("*/repo.yaml")):
                try:
                    with open(repo_yaml) as f:
                        data = yaml.safe_load(f) or {}
                    sync_url = data.get("sync_url", "")
                    if sync_url:
                        urls.append(sync_url)
                    else:
                        print(f"Warning: {repo_yaml.parent.name} has no sync_url, skipping")
                except Exception as e:
                    print(f"Warning: Could not read {repo_yaml}: {e}")

        if not urls:
            default_url = __config__.PYPE_REGISTRY
            if default_url:
                urls = [default_url]
            else:
                print("No registries to sync. Use: pype registry sync <url>")
                return 1

    for registry_url in urls:
        registry = RegistryManager(registry_url, cache_dir)

        # Check for name collision with a different URL
        if registry.sync_dir.exists():
            repo_yaml = registry.sync_dir / "repo.yaml"
            if repo_yaml.exists():
                try:
                    with open(repo_yaml) as f:
                        existing = yaml.safe_load(f) or {}
                    existing_url = existing.get("sync_url", "")
                    if existing_url and existing_url != registry_url:
                        print(
                            f"Error: registry '{registry.sync_dir.name}' is already registered "
                            f"with a different URL:\n"
                            f"  existing: {existing_url}\n"
                            f"  provided: {registry_url}\n"
                            f"Remove {registry.sync_dir} first if you want to replace it."
                        )
                        continue
                except Exception as e:
                    print(f"Warning: Could not check existing registry config: {e}")

        registry.sync()

    return 0


def cmd_install(args, cache_dir: Path = None):
    """Install workflow.

    Args:
        args: Argparse namespace with package, registry, and cache attributes
        cache_dir: Cache directory (defaults to PYPE_HOME/cache/.registry_cache)

    Returns:
        Exit code (0 for success, 1 for failure)
    """
    cache_dir = _cache_dir(cache_dir)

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

    # Check if switching from a different version with user changes
    current_pkg = db.get_package(package_name)
    if current_pkg and current_pkg["version"] != version:
        detector = ConflictDetector(cache_dir, db)
        changed = detector.changed_files(package_name, current_pkg["version"])
        if changed:
            print(f"\n⚠ Switching from {current_pkg['version']} → {version}")
            print("You modified these files in the current version:")
            for f in changed:
                print(f"  • {f}")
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
    cache_dir = _cache_dir(cache_dir)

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

    # Show packages with all versions on one line, marking current with *
    for pkg_name in sorted(by_package.keys()):
        versions = sorted(
            by_package[pkg_name], key=lambda p: p["version"], reverse=True
        )
        version_strs = [p["version"] for p in versions]
        print(f"  {pkg_name:30} {', '.join(version_strs)}")

    return 0


def cmd_search(args, cache_dir: Path = None):
    """Search available workflows.

    Args:
        args: Argparse namespace with query, registry, and cache attributes
        cache_dir: Cache directory (defaults to PYPE_HOME/cache/.registry_cache)

    Returns:
        Exit code (0 for success)
    """
    cache_dir = _cache_dir(cache_dir)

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

    show_all = getattr(args, "all", False)

    # Build map of installed versions per package
    db = PackageDatabase(cache_dir / "db" / "installed.db")
    installed = {}
    for row in db.get_installed_packages():
        installed.setdefault(row["name"], []).append(row["version"])

    print(f"Available workflows ({len(packages)}):")
    for pkg in sorted(packages):
        manifest = registry.get_manifest(pkg)
        latest = (manifest or {}).get("latest", "")
        description = (manifest or {}).get("description", "")
        installed_versions = installed.get(pkg, [])
        installed_str = f"  [installed: {', '.join(installed_versions)}]" if installed_versions else ""

        if not show_all:
            print(f"  {pkg:30} {latest:20} {description}{installed_str}")
        else:
            versions = (manifest or {}).get("versions", [latest])
            maintainer = (manifest or {}).get("maintainer", "")
            tags = (manifest or {}).get("tags", [])
            homepage = (manifest or {}).get("homepage", "")
            print(f"  {pkg}")
            print(f"    description: {description}")
            print(f"    latest:      {latest}")
            print(f"    versions:    {', '.join(str(v) for v in versions)}")
            if installed_versions:
                print(f"    installed:   {', '.join(installed_versions)}")
            if maintainer:
                print(f"    maintainer:  {maintainer}")
            if tags:
                print(f"    tags:        {', '.join(tags)}")
            if homepage:
                print(f"    homepage:    {homepage}")

    return 0


def cmd_update(args, cache_dir: Path = None):
    """Update workflow.

    Args:
        args: Argparse namespace with package, registry, and cache attributes
        cache_dir: Cache directory (defaults to PYPE_HOME/cache/.registry_cache)

    Returns:
        Exit code (0 for success, 1 for failure)
    """
    cache_dir = _cache_dir(cache_dir)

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

    # Check for user changes in current version
    detector = ConflictDetector(cache_dir, db)
    changed = detector.changed_files(args.package, current_version)
    patch = detector.export_patch(args.package, current_version) if changed else None

    if changed:
        print("\n⚠ You modified these files:")
        for f in changed:
            print(f"  • {f}")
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

    # Try to re-apply user changes to new version
    if patch:
        new_version_dir = cache_dir / "installed" / category / args.package / new_version
        if detector.apply_patch(patch, new_version_dir):
            print("✓ Your changes were re-applied to the new version")
        else:
            old_version_dir = cache_dir / "installed" / category / args.package / current_version
            print("⚠ Could not auto-apply your changes (conflicts in new version)")
            print(f"  Old version preserved at: {old_version_dir}")
            print(f"  Run: git diff to see your changes")

    return 0


def cmd_remove(args, cache_dir: Path = None):
    """Remove workflow version(s).

    Args:
        args: Argparse namespace with package attribute
        cache_dir: Cache directory (defaults to PYPE_HOME/cache/.registry_cache)

    Returns:
        Exit code (0 for success, 1 for failure)
    """
    cache_dir = _cache_dir(cache_dir)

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

    # Show what will be removed; warn about user changes
    detector = ConflictDetector(cache_dir, db)
    if version:
        print(f"Remove {package_name} {version}?")
        changed = detector.changed_files(package_name, version)
        if changed:
            print("⚠ You have local changes that will be lost:")
            for f in changed:
                print(f"  • {f}")
    else:
        print(f"Remove all versions of {package_name}:")
        for v in versions:
            changed = detector.changed_files(package_name, v["version"])
            marker = " ⚠ (local changes)" if changed else ""
            print(f"  {v['version']}{marker}")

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

    return 0


def cmd_publish(args, cache_dir: Path = None):
    """Publish a new version of a workflow module to the registry.

    Reads metadata.yaml from the module root, creates a versioned YAML in
    package_dir, and rebuilds manifest.yaml automatically.

    Returns:
        Exit code (0 for success, 1 for failure)
    """
    try:
        from pype.registry.builder import RegistryBuilder
    except ImportError:
        print("Error: RegistryBuilder module not found")
        return 1

    module_path = Path(args.module).expanduser().resolve()
    package_dir = Path(args.package_dir).expanduser().resolve()

    if not module_path.exists():
        print(f"Error: Module path does not exist: {args.module}")
        return 1

    # Pre-check: no uncommitted changes in the module
    try:
        _verify_clean_working_tree(module_path)
    except Exception as e:
        print(f"Error: {e}")
        return 1

    # Find registry root for RegistryBuilder
    registry_root = _find_registry_root(package_dir)
    if not registry_root:
        print(f"Error: Could not find registry root (no repo.yaml above {package_dir})")
        return 1

    # Set PYPE_MODULES to the module path so __config__ loads the right snippets
    import importlib
    import os
    os.environ["PYPE_MODULES"] = str(module_path)
    import pype.__config__ as pype_config
    importlib.reload(pype_config)
    from pype.utils.snippets import snippets_modules_list
    local_snippets = snippets_modules_list({}, pype_config.PYPE_SNIPPETS)

    try:
        builder = RegistryBuilder(str(registry_root))
        builder.publish(module_path, package_dir, local_snippets=local_snippets)
        return 0
    except Exception as e:
        print(f"Error: {e}")
        return 1


def cmd_init(args, cache_dir: Path = None):
    """Initialize a new registry by creating repo.yaml.

    Args:
        args: Argparse namespace with path, name, description, maintainer attributes
        cache_dir: Not used

    Returns:
        Exit code (0 for success, 1 for failure)
    """
    try:
        from pype.registry.builder import RegistryBuilder
    except ImportError:
        print("Error: RegistryBuilder module not found")
        return 1

    path_arg = getattr(args, "path", None)
    target_path = Path(path_arg).expanduser().resolve() if path_arg else Path.cwd()
    target_path.mkdir(parents=True, exist_ok=True)

    name = getattr(args, "name", None) or target_path.name
    description = getattr(args, "description", "") or ""
    maintainer = getattr(args, "maintainer", "") or ""

    if (target_path / "repo.yaml").exists():
        print(f"Registry already initialized: {target_path}/repo.yaml")
        return 0

    builder = RegistryBuilder(str(target_path))
    repo_file = builder.generate_repo_yaml(name=name, description=description, maintainer=maintainer)
    print(f"✓ Initialized registry: {repo_file}")
    return 0


def _find_registry_root(start: Path) -> Path:
    """Walk up directory tree to find the registry root (directory with repo.yaml).

    Returns:
        Path to registry root, or None if not found.
    """
    p = start
    while p != p.parent:
        if (p / "repo.yaml").exists():
            return p
        p = p.parent
    return None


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
    try:
        from pype.registry.builder import RegistryBuilder
    except ImportError:
        print("Error: RegistryBuilder module not found")
        return 1

    import yaml

    path_arg = getattr(args, "path", None)
    target_path = Path(path_arg).expanduser().resolve() if path_arg else Path.cwd()

    if not target_path.exists():
        print(f"Error: Path does not exist: {path_arg}")
        return 1

    # If a file was passed, use its parent directory
    if target_path.is_file():
        target_path = target_path.parent

    # Case 1: target is a registry root
    if (target_path / "repo.yaml").exists():
        print(f"Digesting all manifests in: {target_path}")
        builder = RegistryBuilder(str(target_path))
        count = builder.rebuild_all_manifests()
        print(f"\n✓ Updated {count} manifest(s)")
        return 0

    # Case 2: target is a package directory
    if list(target_path.glob("*-*.yaml")):
        registry_root = _find_registry_root(target_path.parent)
        if not registry_root:
            print(f"Error: Could not find registry root (no repo.yaml above {target_path})")
            return 1

        pkg_name = target_path.name
        print(f"Digesting package: {pkg_name}")
        try:
            builder = RegistryBuilder(str(registry_root))
            manifest_path = builder.rebuild_manifest(pkg_name, package_dir=target_path)
            with open(manifest_path) as f:
                manifest = yaml.safe_load(f)
            versions = manifest.get("versions", [])
            latest = manifest.get("latest")
            print(f"  Versions: {len(versions)}, latest: {latest}")
            for v in versions:
                marker = "●" if v == latest else " "
                print(f"    {marker} {v}")
            return 0
        except Exception as e:
            print(f"Error: {e}")
            return 1

    print(f"Error: {target_path} is not a registry root (no repo.yaml) or package directory (no *-*.yaml files)")
    print("Usage: pype registry manifest /path/to/registry")
    print("   or: pype registry manifest /path/to/package/folder")
    print("   or: pype registry manifest (in current directory)")
    return 1


def cmd_path(args, cache_dir: Path = None):
    """Print the local path of an installed workflow version.

    Args:
        args: Argparse namespace with `package` attribute (format: name==version)
        cache_dir: Cache directory (defaults to PYPE_HOME/cache/.registry_cache)

    Returns:
        Exit code (0 for success, 1 for failure)
    """
    cache_dir = _cache_dir(cache_dir)
    db = PackageDatabase(cache_dir / "db" / "installed.db")

    if "==" not in args.package:
        print("Error: specify package==version (e.g. qc==2025.12.31-1)", file=sys.stderr)
        return 1

    package_name, version = args.package.split("==", 1)
    versions = [v for v in db.get_package_versions(package_name) if v["version"] == version]
    if not versions:
        print(f"Error: {package_name}=={version} not installed", file=sys.stderr)
        return 1

    path = cache_dir / "installed" / versions[0]["category"] / package_name / version
    if not path.exists():
        print(f"Error: path not found: {path}", file=sys.stderr)
        return 1

    print(path)
    return 0




def _verify_clean_working_tree(module_path: Path) -> None:
    """Check git status for the module directory.

    Raises ValueError on uncommitted changes to tracked files (version integrity).
    Prints a warning for untracked files (harmless but worth noting).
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
    uncommitted = []
    untracked = []
    for line in result.stdout.split("\n"):
        if not line.strip():
            continue
        filename = line[3:].strip()
        if filename.startswith(str(rel_module_path)):
            if line.startswith("??"):
                untracked.append(filename)
            else:
                uncommitted.append(line)

    if uncommitted:
        print("Error: Module has uncommitted changes — version YAML would not match the commit:", file=sys.stderr)
        for f in uncommitted:
            print(f"  {f}", file=sys.stderr)
        raise ValueError("Please commit all changes before publishing")

    if untracked:
        print("Warning: Untracked files in module (not included in version):")
        for f in untracked:
            print(f"  {f}")
