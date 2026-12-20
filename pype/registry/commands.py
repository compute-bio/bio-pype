"""Command handlers for registry operations.

This module contains the command handler functions for registry operations
like sync, install, list, search, update, remove, path, and manifest.
These handlers are called by the CLI in pype/modules/registry.py.
"""

import importlib
import logging
import os
import shutil
from pathlib import Path

import yaml

from pype import __config__
from pype.registry.builder import RegistryBuilder
from pype.registry.conflicts import ConflictDetector
from pype.registry.database import PackageDatabase
from pype.registry.git_utils import run_git
from pype.registry.installer import InstallResult, PackageInstaller
from pype.registry.manager import RegistryManager

logger = logging.getLogger(__name__)


def _cache_dir(cache_dir, args=None):
    """Resolve the cache directory.

    An explicit argument wins (library callers and tests pass one), then the
    --cache flag, then PYPE_HOME. Without the args fallback --cache parsed
    fine and was never read, so every command silently used PYPE_HOME.
    """
    if cache_dir is not None:
        return Path(cache_dir)
    cache_arg = getattr(args, "cache", None)
    if cache_arg:
        return Path(cache_arg)
    return Path(__config__.PYPE_HOME) / "cache"


def _parse_atom(atom: str) -> tuple:
    """Parse a package atom into (registry, category, name, version).

    Supported formats:
        name
        name==version
        category/name==version
        registry::category/name==version

    Any component except name may be empty string.
    """
    registry = ""
    category = ""
    version = ""

    if "::" in atom:
        registry, atom = atom.split("::", 1)

    if "==" in atom:
        atom, version = atom.split("==", 1)

    if "/" in atom:
        category, atom = atom.split("/", 1)

    return registry, category, atom, version


def _all_registries(cache_dir: Path):
    """Yield a RegistryManager for each synced registry found in cache_dir/registries/."""
    registries_dir = cache_dir / "registries"
    if not registries_dir.exists():
        return
    for reg_dir in sorted(registries_dir.iterdir()):
        if not reg_dir.is_dir() or reg_dir.name.startswith("."):
            continue
        repo_yaml = reg_dir / "repo.yaml"
        if not repo_yaml.exists():
            continue
        try:
            with open(repo_yaml) as f:
                sync_url = (yaml.safe_load(f) or {}).get("sync_url", "") or str(
                    reg_dir
                )
        except Exception as e:
            # Usable as a local registry, but `sync` will not know where to
            # pull from, so say why rather than falling back in silence.
            logger.warning(
                "Could not read %s (%s); using the local path as its sync url",
                repo_yaml,
                e,
            )
            sync_url = str(reg_dir)
        yield RegistryManager(sync_url, cache_dir)


def cmd_sync(args, cache_dir: Path = None):
    """Sync one or all registries.

    With a URL: clone/pull that registry into the cache.
    Without a URL: read sync_url from each registries/*/repo.yaml and sync all.

    Returns:
        Exit code (0 for success, 1 if nothing to sync)
    """
    cache_dir = _cache_dir(cache_dir, args)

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
                        logger.warning(
                            "%s has no sync_url, skipping",
                            repo_yaml.parent.name,
                        )
                except Exception as e:
                    logger.warning("Could not read %s: %s", repo_yaml, e)

        if not urls:
            default_url = __config__.PYPE_REGISTRY
            if default_url:
                urls = [default_url]
            else:
                logger.error(
                    "No registries to sync. Use: pype registry sync <url>"
                )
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
                        logger.error(
                            "Registry '%s' is already registered with a different URL:\n"
                            "  existing: %s\n  provided: %s\n"
                            "Remove %s first if you want to replace it.",
                            registry.sync_dir.name,
                            existing_url,
                            registry_url,
                            registry.sync_dir,
                        )
                        continue
                except Exception as e:
                    logger.warning(
                        "Could not check existing registry config: %s", e
                    )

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
    cache_dir = _cache_dir(cache_dir, args)

    reg_filter, cat_filter, package_name, version = _parse_atom(args.package)

    db = PackageDatabase(cache_dir / "db" / "installed.db")

    # Find package across all synced registries
    matches = []  # list of RegistryManager that have this package
    for reg in _all_registries(cache_dir):
        if reg_filter and reg.sync_dir.name != reg_filter:
            continue
        manifest = reg.get_manifest(package_name)
        if not manifest:
            continue
        pkg_category = manifest.get("category", "")
        if cat_filter and pkg_category != cat_filter:
            continue
        matches.append(reg)

    if not matches:
        # Fall back to explicit --registry argument
        registry_url = getattr(args, "registry", __config__.PYPE_REGISTRY)
        registry = RegistryManager(registry_url, cache_dir)
        if not registry.sync_dir.exists():
            registry.sync()
        matches = [registry]

    if len(matches) > 1:
        logger.error(
            "Ambiguous package '%s' found in multiple registries/categories:\n%s\n"
            "Qualify with registry::category/name==version",
            package_name,
            "\n".join(
                f"  {r.sync_dir.name}::{r.get_package_category(package_name)}/{package_name}"
                for r in matches
            ),
        )
        return 1

    registry = matches[0]
    registry_name = registry.sync_dir.name
    logger.info("Found '%s' in registry: %s", package_name, registry_name)

    # Get version if not specified
    if not version:
        version = registry.get_latest_version(package_name)

    if not version:
        logger.error(
            "Workflow '%s' not found in any synced registry", package_name
        )
        return 1

    # Get metadata and category
    metadata = registry.get_package_metadata(package_name, version)
    if not metadata:
        logger.error("Cannot load metadata for %s@%s", package_name, version)
        return 1

    category = registry.get_package_category(package_name) or "unknown"

    detector = ConflictDetector(cache_dir, db)
    source_version = detector.pick_version_to_carry(package_name, version)

    installer = PackageInstaller(cache_dir, db)
    logger.info("Installing %s %s...", package_name, version)
    result = installer.install(
        metadata, version, category=category, registry_name=registry_name
    )
    if result is InstallResult.FAILED:
        return 1
    if result is InstallResult.ALREADY_INSTALLED:
        # Nothing was written, so there is nothing to carry changes into.
        return 0

    if source_version:
        install_path = (
            cache_dir
            / "installed"
            / registry_name
            / category
            / package_name
            / version
        )
        detector.carry_changes(package_name, source_version, install_path)

    return 0


def cmd_list(args, cache_dir: Path = None):
    """List installed workflows and all versions.

    Args:
        args: Argparse namespace
        cache_dir: Cache directory (defaults to PYPE_HOME/cache/.registry_cache)

    Returns:
        Exit code (0 for success)
    """
    cache_dir = _cache_dir(cache_dir, args)

    db = PackageDatabase(cache_dir / "db" / "installed.db")
    packages = db.get_installed_packages()

    if not packages:
        print("No workflows installed")
        return 0

    print("Installed workflows:")  # header for table output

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
    cache_dir = _cache_dir(cache_dir, args)

    # Collect (pkg, reg) pairs from all synced registries — keep all, including duplicates
    all_entries = []  # list of (pkg_name, RegistryManager)
    for reg in _all_registries(cache_dir):
        for pkg in reg.list_packages():
            all_entries.append((pkg, reg))

    if not all_entries:
        logger.info("No workflows available")
        return 0

    # Filter by query if provided
    query = getattr(args, "query", None)
    if query:
        query_lower = query.lower()
        all_entries = [
            (p, r) for p, r in all_entries if query_lower in p.lower()
        ]

    if not all_entries:
        logger.info("No workflows found matching '%s'", query)
        return 0

    show_all = getattr(args, "all", False)

    # Build map of installed versions per package
    db = PackageDatabase(cache_dir / "db" / "installed.db")
    installed = {}
    for row in db.get_installed_packages():
        installed.setdefault(row["name"], []).append(row["version"])

    print(f"Available workflows ({len(all_entries)}):")
    for pkg, reg in sorted(all_entries, key=lambda x: x[0]):
        registry_name = reg.sync_dir.name
        manifest = reg.get_manifest(pkg)
        latest = (manifest or {}).get("latest", "")
        category = (manifest or {}).get("category", "")
        description = (manifest or {}).get("description", "")
        installed_versions = installed.get(pkg, [])
        installed_str = (
            f"  [installed: {', '.join(installed_versions)}]"
            if installed_versions
            else ""
        )

        if not show_all:
            atom = (
                f"{registry_name}::{category}/{pkg}"
                if category
                else f"{registry_name}::{pkg}"
            )
            print(
                f"  {pkg:30} {latest:20} {description}{installed_str}  [{atom}]"
            )
        else:
            versions = (manifest or {}).get("versions", [latest])
            maintainer = (manifest or {}).get("maintainer", "")
            tags = (manifest or {}).get("tags", [])
            homepage = (manifest or {}).get("homepage", "")
            repository = (manifest or {}).get("repository", "")
            print(f"  {pkg}")
            print(f"    registry:    {registry_name}")
            print(f"    category:    {category}")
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
            if repository:
                print(f"    repository:  {repository}")

    return 0


def cmd_update(args, cache_dir: Path = None):
    """Update workflow.

    Args:
        args: Argparse namespace with package, registry, and cache attributes
        cache_dir: Cache directory (defaults to PYPE_HOME/cache/.registry_cache)

    Returns:
        Exit code (0 for success, 1 for failure)
    """
    cache_dir = _cache_dir(cache_dir, args)

    reg_filter, cat_filter, package_name, _ = _parse_atom(args.package)
    db = PackageDatabase(cache_dir / "db" / "installed.db")

    # Check if installed; handle ambiguity
    pkg = db.get_package(
        package_name, registry_name=reg_filter, category=cat_filter
    )
    if not pkg:
        logger.error("%s not installed", args.package)
        return 1

    # Check for ambiguity (same name in multiple registry/category combos)
    all_matches = db.find_package_matches(
        package_name, registry_name=reg_filter, category=cat_filter
    )
    if len(all_matches) > 1:
        logger.error(
            "Ambiguous package '%s' installed from multiple registries/categories:\n%s\n"
            "Qualify with registry::category/name",
            package_name,
            "\n".join(
                f"  {m['registry_name']}::{m['category']}/{package_name}"
                for m in all_matches
            ),
        )
        return 1

    registry_name = pkg["registry_name"]
    category = pkg["category"]
    current_version = pkg["version"]

    # Find this package's registry manager
    registry = None
    for reg in _all_registries(cache_dir):
        if reg.sync_dir.name == registry_name:
            registry = reg
            break
    if registry is None:
        registry_url = getattr(args, "registry", __config__.PYPE_REGISTRY)
        registry = RegistryManager(registry_url, cache_dir)
        if not registry.sync_dir.exists():
            registry.sync()

    new_version = registry.get_latest_version(package_name)
    if not new_version:
        logger.error("%s not found in registry", package_name)
        return 1

    if new_version == current_version:
        logger.info(
            "%s already at latest version (%s)", package_name, current_version
        )
        return 0

    logger.info(
        "Updating %s: %s -> %s", package_name, current_version, new_version
    )

    new_metadata = registry.get_package_metadata(package_name, new_version)
    if not new_metadata:
        logger.error("Cannot load metadata for %s", new_version)
        return 1

    detector = ConflictDetector(cache_dir, db)
    changed = detector.changed_files(package_name, current_version)
    if changed:
        print("\nWarning: you modified these files:")
        for f in changed:
            print(f"  {f}")
        if input("\nProceed with update? [y/n] ").strip().lower() != "y":
            logger.info("Update cancelled")
            return 0

    installer = PackageInstaller(cache_dir, db)
    logger.info("Downloading %s %s...", package_name, new_version)
    if (
        installer.install(
            new_metadata,
            new_version,
            force=True,
            category=category,
            registry_name=registry_name,
        )
        is InstallResult.FAILED
    ):
        logger.error("Installation failed")
        return 1

    install_path = (
        cache_dir
        / "installed"
        / registry_name
        / category
        / package_name
        / new_version
    )
    detector.carry_changes(package_name, current_version, install_path)

    return 0


def cmd_remove(args, cache_dir: Path = None):
    """Remove workflow version(s).

    Args:
        args: Argparse namespace with package attribute
        cache_dir: Cache directory (defaults to PYPE_HOME/cache/.registry_cache)

    Returns:
        Exit code (0 for success, 1 for failure)
    """
    cache_dir = _cache_dir(cache_dir, args)

    reg_filter, cat_filter, package_name, version = _parse_atom(args.package)
    db = PackageDatabase(cache_dir / "db" / "installed.db")

    versions = db.get_package_versions(
        package_name, registry_name=reg_filter, category=cat_filter
    )
    if version:
        versions = [v for v in versions if v["version"] == version]

    if not versions:
        logger.error("%s not installed", args.package)
        return 1

    # Ambiguity check: unqualified name matching multiple registry/category combos
    combos = {(v["registry_name"], v["category"]) for v in versions}
    if not reg_filter and not cat_filter and len(combos) > 1:
        logger.error(
            "Ambiguous package '%s' installed from multiple registries/categories:\n%s\n"
            "Qualify with registry::category/name",
            package_name,
            "\n".join(f"  {r}::{c}/{package_name}" for r, c in sorted(combos)),
        )
        return 1

    detector = ConflictDetector(cache_dir, db)
    if version:
        print(f"Remove {package_name} {version}?")
        changed = detector.changed_files(package_name, version)
        if changed:
            print("Warning: you have local changes that will be lost:")
            for f in changed:
                print(f"  {f}")
    else:
        print(f"Remove all versions of {package_name}:")
        for v in versions:
            changed = detector.changed_files(package_name, v["version"])
            marker = " (local changes)" if changed else ""
            print(f"  {v['version']}{marker}")

    if input("[y/n] ").strip().lower() != "y":
        logger.info("Remove cancelled")
        return 0

    for v in versions:
        pkg_path = (
            cache_dir
            / "installed"
            / v["registry_name"]
            / v["category"]
            / package_name
            / v["version"]
        )
        shutil.rmtree(pkg_path, ignore_errors=True)
        db.remove_package(
            package_name,
            v["version"],
            registry_name=v["registry_name"],
            category=v["category"],
        )
        logger.info("Removed %s %s", package_name, v["version"])

    return 0


def cmd_publish(args, cache_dir: Path = None):
    """Publish a new version of a workflow module to the registry.

    Reads metadata.yaml from the module root, creates a versioned YAML in
    package_dir, and rebuilds manifest.yaml automatically.

    Returns:
        Exit code (0 for success, 1 for failure)
    """
    module_path = Path(args.module).expanduser().resolve()
    package_dir = Path(args.package_dir).expanduser().resolve()

    if not module_path.exists():
        logger.error("Module path does not exist: %s", args.module)
        return 1

    # Pre-check: no uncommitted changes in the module
    try:
        _verify_clean_working_tree(module_path)
    except Exception as e:
        logger.error("%s", e)
        return 1

    # Find registry root for RegistryBuilder
    registry_root = _find_registry_root(package_dir)
    if not registry_root:
        logger.error(
            "Could not find registry root (no repo.yaml above %s)", package_dir
        )
        return 1

    # Set PYPE_MODULES to the module path so __config__ loads the right snippets
    os.environ["PYPE_MODULES"] = str(module_path)
    import pype.__config__ as pype_config

    importlib.reload(pype_config)
    from pype.utils.snippets import snippets_modules_list

    local_snippets = snippets_modules_list({}, pype_config.PYPE_SNIPPETS)

    try:
        builder = RegistryBuilder(str(registry_root))
        builder.publish(
            module_path,
            package_dir,
            local_snippets=local_snippets,
            local_pipelines=pype_config.PYPE_PIPELINES,
        )
        return 0
    except Exception as e:
        logger.error("%s", e)
        return 1


def cmd_init(args, cache_dir: Path = None):
    """Initialize a new registry by creating repo.yaml.

    Args:
        args: Argparse namespace with path, name, description, maintainer attributes
        cache_dir: Not used

    Returns:
        Exit code (0 for success, 1 for failure)
    """
    path_arg = getattr(args, "path", None)
    target_path = (
        Path(path_arg).expanduser().resolve() if path_arg else Path.cwd()
    )
    target_path.mkdir(parents=True, exist_ok=True)

    name = getattr(args, "name", None) or target_path.name
    description = getattr(args, "description", "") or ""
    maintainer = getattr(args, "maintainer", "") or ""

    if (target_path / "repo.yaml").exists():
        logger.info("Registry already initialized: %s/repo.yaml", target_path)
        return 0

    builder = RegistryBuilder(str(target_path))
    repo_file = builder.generate_repo_yaml(
        name=name, description=description, maintainer=maintainer
    )
    logger.info("Initialized registry: %s", repo_file)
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
    path_arg = getattr(args, "path", None)
    target_path = (
        Path(path_arg).expanduser().resolve() if path_arg else Path.cwd()
    )

    if not target_path.exists():
        logger.error("Path does not exist: %s", path_arg)
        return 1

    # If a file was passed, use its parent directory
    if target_path.is_file():
        target_path = target_path.parent

    # Case 1: target is a registry root
    if (target_path / "repo.yaml").exists():
        logger.info("Digesting all manifests in: %s", target_path)
        builder = RegistryBuilder(str(target_path))
        count = builder.rebuild_all_manifests()
        logger.info("Updated %d manifest(s)", count)
        return 0

    # Case 2: target is a package directory
    if list(target_path.glob("*-*.yaml")):
        registry_root = _find_registry_root(target_path.parent)
        if not registry_root:
            logger.error(
                "Could not find registry root (no repo.yaml above %s)",
                target_path,
            )
            return 1

        pkg_name = target_path.name
        logger.info("Digesting package: %s", pkg_name)
        try:
            builder = RegistryBuilder(str(registry_root))
            manifest_path = builder.rebuild_manifest(
                pkg_name, package_dir=target_path
            )
            with open(manifest_path) as f:
                manifest = yaml.safe_load(f)
            versions = manifest.get("versions", [])
            latest = manifest.get("latest")
            print(f"  Versions: {len(versions)}, latest: {latest}")
            for v in versions:
                marker = "*" if v == latest else " "
                print(f"    {marker} {v}")
            return 0
        except Exception as e:
            logger.error("%s", e)
            return 1

    logger.error(
        "%s is not a registry root (no repo.yaml) or package directory (no *-*.yaml files)\n"
        "Usage: pype registry manifest /path/to/registry\n"
        "   or: pype registry manifest /path/to/package/folder\n"
        "   or: pype registry manifest (in current directory)",
        target_path,
    )
    return 1


def cmd_path(args, cache_dir: Path = None):
    """Print the local path of an installed workflow version.

    Args:
        args: Argparse namespace with `package` attribute (format: name==version)
        cache_dir: Cache directory (defaults to PYPE_HOME/cache/.registry_cache)

    Returns:
        Exit code (0 for success, 1 for failure)
    """
    cache_dir = _cache_dir(cache_dir, args)
    db = PackageDatabase(cache_dir / "db" / "installed.db")

    reg_filter, cat_filter, package_name, version = _parse_atom(args.package)

    if not version:
        logger.error("specify package==version (e.g. qc==2025.12.31-1)")
        return 1

    versions = [
        v
        for v in db.get_package_versions(
            package_name, registry_name=reg_filter, category=cat_filter
        )
        if v["version"] == version
    ]
    if not versions:
        logger.error("%s not installed", args.package)
        return 1

    if len(versions) > 1:
        logger.error(
            "Ambiguous: '%s' installed from multiple registries/categories:\n%s\n"
            "Qualify with registry::category/name==version",
            args.package,
            "\n".join(
                f"  {v['registry_name']}::{v['category']}/{package_name}"
                for v in versions
            ),
        )
        return 1

    v = versions[0]
    path = (
        cache_dir
        / "installed"
        / v["registry_name"]
        / v["category"]
        / package_name
        / version
    )
    if not path.exists():
        logger.error("path not found: %s", path)
        return 1

    print(path)
    return 0


def _verify_clean_working_tree(module_path: Path) -> None:
    """Check git status for the module directory.

    Raises ValueError on uncommitted changes to tracked files (version integrity).
    Prints a warning for untracked files (harmless but worth noting).
    """
    # Get the git repo root
    result = run_git(module_path, ["rev-parse", "--show-toplevel"])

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
    result = run_git(repo_root, ["status", "--porcelain"])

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
        logger.error(
            "Module has uncommitted changes — version YAML would not match the commit:"
        )
        for f in uncommitted:
            logger.error("  %s", f)
        raise ValueError("Please commit all changes before publishing")

    if untracked:
        logger.warning("Untracked files in module (not included in version):")
        for f in untracked:
            logger.warning("  %s", f)
