"""Portage-style registry builder for bio-pype workflows.

This module generates a Portage-style registry structure from source workflow modules,
creating versioned package directories with manifests and metadata files.

The registry structure follows:
    registry_path/
    ├── repo.yaml
    └── sci-bioinformatics/
        ├── qc/
        │   └── qc/
        │       ├── manifest.yaml
        │       └── qc-2025.01.01-1.yaml
        └── alignment/
            └── gatk4/
                ├── manifest.yaml
                └── gatk4-2025.01.01-1.yaml

Classes:
    RegistryBuilder: Main builder class for creating and managing registries
"""

from pathlib import Path
from typing import List, Optional

import yaml

from pype.registry.git_utils import GitInfo
from pype.registry.hashing import compute_file_hash
from pype.registry.metadata import WorkflowManifest
from pype.registry.snippet_registry import SnippetRegistry


class RegistryBuilder:
    """Generate Portage-style registry from source modules.

    Creates a registry structure with categories, packages, and versioned
    metadata files. Each package tracks multiple versions with full provenance.
    """

    def __init__(self, registry_path: Path):
        """Initialize registry builder.

        Args:
            registry_path: Root directory for the registry
        """
        self.registry_path = Path(registry_path)
        self.registry_path.mkdir(parents=True, exist_ok=True)

    def generate_repo_yaml(
        self,
        name: str,
        description: str = "",
        maintainer: str = "",
        source_repos: List[dict] = None,
        sync_url: str = "",
        priority: int = 100,
    ) -> Path:
        """Create repo.yaml at registry root.

        Args:
            name: Registry name (e.g., "pype-registry")
            description: Human-readable description
            maintainer: Maintainer name/email
            source_repos: List of source repositories [{name, url, type}]
            sync_url: URL to sync this registry from
            priority: Priority for overlay conflict resolution (higher wins)

        Returns:
            Path to created repo.yaml
        """
        repo_data = {
            "name": name,
            "description": description or f"{name} workflow registry",
            "maintainer": maintainer,
            "source_repos": source_repos or [],
            "sync_url": sync_url,
            "priority": priority,
        }

        repo_file = self.registry_path / "repo.yaml"
        with open(repo_file, "w") as f:
            yaml.dump(repo_data, f, default_flow_style=False, sort_keys=False)

        return repo_file

    def add_package(
        self,
        module_path: Path,
        category: str,
        maintainer: str = "",
        tags: List[str] = None,
    ) -> Path:
        """Generate registry entry for a module.

        Args:
            module_path: Path to source module (e.g., /path/to/pype_modules/qc)
            category: Full category path (e.g., "sci-bioinformatics/qc")
            maintainer: Package maintainer
            tags: Additional tags for searchability

        Returns:
            Path to created package directory

        Creates:
            registry_path/{category}/{package_name}/manifest.yaml
            registry_path/{category}/{package_name}/{package_name}-{version}.yaml
        """
        module_path = Path(module_path)
        package_name = module_path.name

        # Extract metadata using existing SnippetRegistry
        registry = SnippetRegistry(str(module_path))
        manifest = registry.generate_manifest(name=package_name)

        # Get git info for versioning
        git_info = registry.git_info
        if not git_info:
            raise ValueError(
                f"Cannot determine version: {module_path} is not in a git repository"
            )

        version = git_info.version_string()
        if not version:
            raise ValueError(
                f"Cannot determine version from git: {git_info.commit_date}"
            )

        # Create package directory
        package_dir = self.registry_path / category / package_name
        package_dir.mkdir(parents=True, exist_ok=True)

        # Handle version collision (same date)
        version = self._resolve_version_collision(package_dir, package_name, version)

        # Generate manifest.yaml (package info + version list)
        manifest_file = self._write_manifest_yaml(
            package_dir=package_dir,
            package_name=package_name,
            category=category,
            description=manifest.description,
            maintainer=maintainer,
            tags=tags or [],
            git_info=git_info,
            version=version,
        )

        # Generate version-specific metadata file
        version_file = self._write_version_yaml(
            package_dir=package_dir,
            package_name=package_name,
            version=version,
            git_info=git_info,
            manifest=manifest,
            module_path=module_path,
        )

        return package_dir

    def _resolve_version_collision(
        self, package_dir: Path, package_name: str, version: str
    ) -> str:
        """Resolve version collision if same date version already exists.

        Args:
            package_dir: Package directory
            package_name: Package name
            version: Base version (e.g., "2025.01.01")

        Returns:
            Unique version string (e.g., "2025.01.01-1", "2025.01.01-2")
        """
        base_version = version
        counter = 1

        while True:
            version_with_suffix = f"{base_version}-{counter}"
            version_file = package_dir / f"{package_name}-{version_with_suffix}.yaml"
            if not version_file.exists():
                return version_with_suffix
            counter += 1

    def _write_manifest_yaml(
        self,
        package_dir: Path,
        package_name: str,
        category: str,
        description: str,
        maintainer: str,
        tags: List[str],
        git_info: GitInfo,
        version: str,
    ) -> Path:
        """Write or update manifest.yaml for a package.

        The manifest contains package info and list of available versions.
        """
        manifest_file = package_dir / "manifest.yaml"

        # Load existing manifest if present
        existing = {}
        if manifest_file.exists():
            with open(manifest_file) as f:
                existing = yaml.safe_load(f) or {}

        # Get existing versions list
        versions = existing.get("versions", [])
        if version not in versions:
            versions.insert(0, version)  # Newest first

        # Build homepage URL
        homepage = ""
        if git_info:
            base_url = git_info._normalize_remote_url()
            if base_url:
                # Get module path relative to repo
                if git_info.repo_root:
                    try:
                        rel_path = Path(
                            package_dir.name
                        )  # Use package name as path hint
                        homepage = f"{base_url}/src/{git_info.branch}/{package_name}"
                    except Exception:
                        pass

        manifest_data = {
            "name": package_name,
            "category": category,
            "description": description,
            "homepage": homepage,
            "maintainer": maintainer or existing.get("maintainer", ""),
            "tags": sorted(set(tags + existing.get("tags", []))),
            "versions": versions,
            "latest": versions[0] if versions else "",
        }

        with open(manifest_file, "w") as f:
            yaml.dump(manifest_data, f, default_flow_style=False, sort_keys=False)

        return manifest_file

    def _write_version_yaml(
        self,
        package_dir: Path,
        package_name: str,
        version: str,
        git_info: GitInfo,
        manifest: WorkflowManifest,
        module_path: Path,
    ) -> Path:
        """Write version-specific metadata file.

        Contains full extracted metadata plus source information.
        """
        version_file = package_dir / f"{package_name}-{version}.yaml"

        # Calculate raw_url_base for the module
        raw_url_base = ""
        if git_info:
            module_rel_path = git_info.get_path_from_repo_root(module_path)
            raw_url_base = git_info.raw_url(module_rel_path + "/")

        # Add hashes to profiles for conflict detection
        profiles_with_hashes = []
        for profile in manifest.profiles:
            profile_dict = profile.to_dict(lean=True)
            # Calculate hash from the profile file
            if profile.raw_url:
                # Get the module-relative path for hashing
                profile_path = module_path / profile.path
                if profile_path.exists():
                    content_hash = compute_file_hash(profile_path)
                    profile_dict["hashes"] = {"content": content_hash}
            profiles_with_hashes.append(profile_dict)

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
                "raw_url_base": raw_url_base,
            },
            "workflow": {
                "name": manifest.name,
                "version": manifest.version,
                "description": manifest.description,
            },
            "snippets": [s.to_dict(lean=True) for s in manifest.snippets],
            "pipelines": [p.to_dict(lean=True) for p in manifest.pipelines],
            "profiles": profiles_with_hashes,
        }

        with open(version_file, "w") as f:
            yaml.dump(version_data, f, default_flow_style=False, sort_keys=False)

        return version_file

    def update_package(self, package_name: str, module_path: Path = None) -> Path:
        """Re-extract metadata and create new version file.

        Args:
            package_name: Name of package to update
            module_path: Path to source module (required if not found in registry)

        Returns:
            Path to package directory
        """
        # Find existing package
        package_info = self._find_package(package_name)
        if not package_info and not module_path:
            raise ValueError(
                f"Package '{package_name}' not found and no module_path provided"
            )

        if package_info:
            category = package_info["category"]
            if not module_path:
                # Try to determine from existing version files
                raise ValueError(
                    f"module_path required to update package '{package_name}'"
                )
        else:
            raise ValueError(f"Package '{package_name}' not found")

        return self.add_package(module_path, category)

    def _find_package(self, package_name: str) -> Optional[dict]:
        """Find a package in the registry by name.

        Returns:
            Package info dict with category, or None if not found
        """
        for category_dir in self.registry_path.iterdir():
            if not category_dir.is_dir() or category_dir.name.startswith("."):
                continue
            # Check sub-categories
            for subcat_dir in category_dir.iterdir():
                if not subcat_dir.is_dir():
                    continue
                package_dir = subcat_dir / package_name
                manifest_file = package_dir / "manifest.yaml"
                if manifest_file.exists():
                    with open(manifest_file) as f:
                        data = yaml.safe_load(f) or {}
                    return {
                        "name": package_name,
                        "category": data.get(
                            "category", f"{category_dir.name}/{subcat_dir.name}"
                        ),
                        "path": package_dir,
                        "manifest": data,
                    }
        return None

    def list_packages(self) -> List[dict]:
        """List all packages with their categories and latest versions.

        Returns:
            List of package info dicts
        """
        packages = []

        for category_dir in sorted(self.registry_path.iterdir()):
            if not category_dir.is_dir() or category_dir.name.startswith("."):
                continue
            if category_dir.name in ("repo.yaml", "categories.yaml"):
                continue

            # Iterate through sub-categories
            for subcat_dir in sorted(category_dir.iterdir()):
                if not subcat_dir.is_dir():
                    continue

                # Iterate through packages in sub-category
                for package_dir in sorted(subcat_dir.iterdir()):
                    if not package_dir.is_dir():
                        continue

                    manifest_file = package_dir / "manifest.yaml"
                    if manifest_file.exists():
                        with open(manifest_file) as f:
                            data = yaml.safe_load(f) or {}
                        packages.append(
                            {
                                "name": data.get("name", package_dir.name),
                                "category": data.get(
                                    "category", f"{category_dir.name}/{subcat_dir.name}"
                                ),
                                "description": data.get("description", ""),
                                "latest": data.get("latest", ""),
                                "versions": data.get("versions", []),
                                "tags": data.get("tags", []),
                            }
                        )

        return packages

    def rebuild_manifest(self, package_name: str) -> Path:
        """Rebuild manifest.yaml from actual version files in the registry.

        Scans package directory for all version files and updates manifest
        with complete version list and latest version.

        Args:
            package_name: Name of package to rebuild manifest for

        Returns:
            Path to updated manifest.yaml
        """
        # Find the package
        package_info = self._find_package(package_name)
        if not package_info:
            raise ValueError(f"Package '{package_name}' not found in registry")

        package_dir = package_info["path"]
        manifest = package_info["manifest"]

        # Scan for all version files matching {package_name}-*.yaml
        version_files = list(package_dir.glob(f"{package_name}-*.yaml"))

        # Extract version strings from filenames
        versions = []
        for version_file in version_files:
            # Extract version from filename: "qc-2025.12.31-1.yaml" -> "2025.12.31-1"
            stem = version_file.stem  # "qc-2025.12.31-1"
            if stem.startswith(f"{package_name}-"):
                version = stem[len(package_name) + 1 :]  # Remove "qc-" prefix
                versions.append(version)

        # Sort versions in reverse chronological order (newest first)
        # Using natural sort for version strings like "2026.01.01-1"
        versions.sort(
            reverse=True,
            key=lambda v: tuple(
                int(x) if x.isdigit() else x
                for part in v.split(".")
                for x in (part.split("-") if "-" in part else [part])
            ),
        )

        if not versions:
            print(f"Warning: No version files found for {package_name}")
            return package_dir / "manifest.yaml"

        # Update manifest data
        manifest_data = {
            "name": manifest.get("name", package_name),
            "category": manifest.get("category"),
            "description": manifest.get("description", ""),
            "homepage": manifest.get("homepage", ""),
            "maintainer": manifest.get("maintainer", ""),
            "tags": manifest.get("tags", []),
            "versions": versions,
            "latest": versions[0],  # Newest version
        }

        # Write updated manifest
        manifest_file = package_dir / "manifest.yaml"
        with open(manifest_file, "w") as f:
            yaml.dump(manifest_data, f, default_flow_style=False, sort_keys=False)

        print(f"✓ Updated manifest for {package_name}")
        print(f"  Versions found: {len(versions)}")
        print(f"  Latest: {versions[0]}")

        return manifest_file

    def rebuild_all_manifests(self) -> int:
        """Rebuild manifests for all packages in the registry.

        Returns:
            Number of packages updated
        """
        packages = self.list_packages()
        count = 0

        for pkg in packages:
            try:
                self.rebuild_manifest(pkg["name"])
                count += 1
            except Exception as e:
                print(f"✗ Failed to rebuild {pkg['name']}: {e}")

        return count
