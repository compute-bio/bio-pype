"""Registry management - sync and fetch package metadata.

This module handles registry synchronization via git and provides methods
for querying package metadata, versions, and categories.
"""

import re
import subprocess
from pathlib import Path
from typing import Dict, List, Optional

import yaml

from pype import __config__
from pype.registry.database import PackageDatabase


class RegistryManager:
    """Manages registry synchronization and metadata lookups."""

    def __init__(self, registry_url: str, cache_dir: Path = None):
        """Initialize registry manager.

        Args:
            registry_url: Git URL or local path to registry
            cache_dir: Local cache directory (defaults to PYPE_HOME/cache/.registry_cache)
        """
        self.registry_url = registry_url
        if cache_dir is None:
            cache_dir = Path(__config__.PYPE_HOME) / "cache"
        self.cache_dir = Path(cache_dir)
        self.sync_dir = self.cache_dir / "registries" / self._registry_name(registry_url)
        self.db = PackageDatabase(self.cache_dir / "db" / "installed.db")

    @staticmethod
    def _registry_name(url: str) -> str:
        """Derive a filesystem-safe registry name from a URL or local path.

        Examples:
            https://codeberg.org/user/bio-pype-registry.git -> bio-pype-registry
            git@codeberg.org:user/bio-pype-registry.git     -> bio-pype-registry
            /local/path/to/my-registry                      -> my-registry
        """
        name = re.sub(r"\.git$", "", url.rstrip("/"))
        name = name.split("/")[-1].split(":")[-1]
        return name or "default"

    def sync(self) -> Dict[str, List[str]]:
        """Sync registry using git clone/pull.

        Returns:
            Dict with 'new' and 'updated' package lists
        """
        print(f"Syncing registry from {self.registry_url}...")

        if self.sync_dir.exists():
            # Update existing
            print(f"Pulling updates...")
            result = subprocess.run(
                ["git", "-C", str(self.sync_dir), "pull", "--ff-only"],
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                raise RuntimeError(f"Git pull failed: {result.stderr}")
        else:
            # Clone new
            print(f"Cloning registry...")
            result = subprocess.run(
                ["git", "clone", self.registry_url, str(self.sync_dir)],
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                raise RuntimeError(f"Git clone failed: {result.stderr}")

        # Build search index and detect changes
        changes = self._analyze_changes()
        return changes

    def _analyze_changes(self) -> Dict[str, List[str]]:
        """Detect new and updated packages.

        Returns:
            Dict with 'new' and 'updated' lists
        """
        installed = {pkg["name"] for pkg in self.db.get_installed_packages()}
        available = set(self.list_packages())

        new = sorted(available - installed)
        updated = [
            pkg_name for pkg_name in available & installed if self._has_update(pkg_name)
        ]

        return {"new": new, "updated": updated}

    def _has_update(self, package_name: str) -> bool:
        """Check if package has newer version available."""
        installed = self.db.get_package(package_name)
        if not installed:
            return False

        latest = self.get_latest_version(package_name)
        return latest and latest != installed["version"]

    def list_packages(self, category: Optional[str] = None) -> List[str]:
        """List available packages in registry.

        Args:
            category: Filter by category (e.g., 'sci-bioinformatics/qc')

        Returns:
            List of package names
        """
        if not self.sync_dir.exists():
            return []

        packages = []

        # Scan registry structure: category/subcategory/package/
        for cat_dir in (self.sync_dir).iterdir():
            if not cat_dir.is_dir() or cat_dir.name.startswith("."):
                continue

            for subcat_dir in cat_dir.iterdir():
                if not subcat_dir.is_dir():
                    continue

                # subcat_dir itself might be a package, or contain packages
                for pkg_dir in subcat_dir.iterdir():
                    if not pkg_dir.is_dir():
                        continue

                    # Check if manifest.yaml exists (indicates a package)
                    manifest = pkg_dir / "manifest.yaml"
                    if manifest.exists():
                        full_category = (
                            f"{cat_dir.name}/{subcat_dir.name}/{pkg_dir.name}"
                        )
                        pkg_name = pkg_dir.name

                        if category is None or category in full_category:
                            packages.append(pkg_name)

                # Also check if subcat_dir itself is a package
                manifest = subcat_dir / "manifest.yaml"
                if manifest.exists():
                    full_category = f"{cat_dir.name}/{subcat_dir.name}"
                    pkg_name = subcat_dir.name

                    if category is None or category in full_category:
                        packages.append(pkg_name)

        return sorted(set(packages))

    def get_package_metadata(
        self, package_name: str, version: Optional[str] = None
    ) -> Optional[Dict]:
        """Get metadata for a package version.

        Args:
            package_name: Name of package (e.g., 'qc')
            version: Version string. If None, use latest

        Returns:
            Metadata dict or None if not found
        """
        if version is None:
            version = self.get_latest_version(package_name)

        if not version:
            return None

        # Find version YAML file
        version_file = self._find_version_file(package_name, version)
        if not version_file:
            return None

        try:
            content = version_file.read_text()
            return yaml.safe_load(content)
        except Exception as e:
            print(f"Error reading {version_file}: {e}")
            return None

    def get_latest_version(self, package_name: str) -> Optional[str]:
        """Get latest version for a package."""
        manifest = self._find_manifest(package_name)
        if not manifest:
            return None

        try:
            content = yaml.safe_load(manifest.read_text())
            return content.get("latest")
        except Exception:
            return None

    def _find_manifest(self, package_name: str) -> Optional[Path]:
        """Find manifest.yaml for a package."""
        if not self.sync_dir.exists():
            return None

        # Search through registry structure
        for manifest in self.sync_dir.rglob(f"{package_name}/manifest.yaml"):
            return manifest

        return None

    def _find_version_file(self, package_name: str, version: str) -> Optional[Path]:
        """Find version-specific YAML file."""
        if not self.sync_dir.exists():
            return None

        version_filename = f"{package_name}-{version}.yaml"

        # Search through registry structure
        for pkg_dir in self.sync_dir.rglob(package_name):
            if pkg_dir.is_dir():
                version_file = pkg_dir / version_filename
                if version_file.exists():
                    return version_file

        return None

    def get_package_category(self, package_name: str) -> Optional[str]:
        """Get category for a package."""
        manifest = self._find_manifest(package_name)
        if not manifest:
            return None

        try:
            content = yaml.safe_load(manifest.read_text())
            return content.get("category")
        except Exception:
            return None
