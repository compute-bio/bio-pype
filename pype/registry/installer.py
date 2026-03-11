"""Package installer - downloads and installs workflows.

This module handles downloading package files from registry metadata and
installing them to the local cache directory with proper versioning.
"""

import json
import os
import shutil
import urllib.request
from pathlib import Path
from typing import Dict

from pype import __config__
from pype.registry.database import PackageDatabase
from pype.registry.hashing import compute_file_hash, ensure_dir


class PackageInstaller:
    """Installs packages from registry metadata."""

    def __init__(self, cache_dir: Path = None, db: PackageDatabase = None):
        """Initialize installer.

        Args:
            cache_dir: Base cache directory (defaults to PYPE_HOME/cache/.registry_cache)
            db: Package database instance
        """
        if cache_dir is None:
            cache_dir = Path(__config__.PYPE_HOME) / "cache" / ".registry_cache"
        self.cache_dir = Path(cache_dir)

        if db is None:
            db = PackageDatabase(self.cache_dir / "db" / "installed.db")
        self.db = db

        self.installed_dir = self.cache_dir / "installed"
        self.tmp_dir = self.cache_dir / "tmp"

    def install(
        self, metadata: Dict, version: str, force: bool = False, category: str = None
    ) -> bool:
        """Install a package from metadata.

        Args:
            metadata: Package metadata from version YAML
            version: Version string
            force: Overwrite existing installation
            category: Category (e.g., 'sci-bioinformatics/qc'). If not provided,
                     will use from metadata or default to 'unknown'

        Returns:
            True if successful
        """
        workflow = metadata.get("workflow", {})
        package_name = workflow.get("name")
        # Use provided category, then metadata, then default
        if not category:
            category = metadata.get("category", "unknown")

        if not package_name:
            print("Error: Package name not found in metadata")
            return False

        # Check if already installed
        existing = self.db.get_package(package_name)
        if existing and not force:
            # Allow installing different version of same package
            if existing["version"] == version:
                print(f"Package already installed: {package_name} @ {version}")
                return False
            # Different version is OK - old version preserved on disk

        # Create versioned installation directory
        version_dir = self._create_version_dir(package_name, category, version)

        try:
            # Create subdirectories
            snippets_dir = ensure_dir(version_dir / "snippets")
            pipelines_dir = ensure_dir(version_dir / "pipelines")
            profiles_dir = ensure_dir(version_dir / "profiles")

            # Download files
            file_count = 0
            failed = []
            source = metadata.get("source", {})

            for snippet in metadata.get("snippets", []):
                raw_url = snippet.get("raw_url", "")
                if raw_url:
                    dest = snippets_dir / Path(snippet.get("path", "")).name
                    if self._download_file(raw_url, dest):
                        file_count += 1
                    else:
                        failed.append(dest.name)

            for pipeline in metadata.get("pipelines", []):
                raw_url = pipeline.get("raw_url", "")
                if raw_url:
                    dest = pipelines_dir / Path(pipeline.get("path", "")).name
                    if self._download_file(raw_url, dest):
                        file_count += 1
                    else:
                        failed.append(dest.name)

            for profile in metadata.get("profiles", []):
                raw_url = profile.get("raw_url", "")
                if raw_url:
                    dest = profiles_dir / Path(profile.get("path", "")).name
                    if self._download_file(raw_url, dest):
                        file_count += 1
                    else:
                        failed.append(dest.name)

            if failed:
                print(f"✗ {len(failed)} file(s) failed to download:")
                for f in failed:
                    print(f"  {f}")
                raise RuntimeError(f"{len(failed)} download(s) failed")

            # Save metadata
            self._save_installation_metadata(version_dir, metadata)

            # Record in database
            self.db.install_package(
                name=package_name,
                category=category,
                version=version,
                registry_url=source.get("repo", ""),
                description=workflow.get("description", ""),
            )

            print(f"✓ Installed {package_name} @ {version}")
            print(f"  Location: {version_dir}")
            print(f"  Files: {file_count}")

            return True

        except Exception as e:
            print(f"✗ Installation failed: {e}")
            # Cleanup on failure
            if version_dir.exists():
                shutil.rmtree(version_dir)
            return False

    def _create_version_dir(
        self, package_name: str, category: str, version: str
    ) -> Path:
        """Create versioned installation directory.

        Structure: installed/sci-bioinformatics/qc/qc/2025.12.31-1/
        """
        version_dir = self.installed_dir / category / package_name / version
        ensure_dir(version_dir)
        return version_dir

    def _download_file(self, url: str, dest: Path, retries: int = 3) -> bool:
        """Download a file from URL.

        Args:
            url: File URL
            dest: Destination path
            retries: Number of retries on failure

        Returns:
            True if successful
        """
        dest.parent.mkdir(parents=True, exist_ok=True)

        for attempt in range(retries):
            try:
                print(f"  Downloading {dest.name}...", end=" ")

                # Download to temp location
                tmp_dest = self.tmp_dir / dest.name
                ensure_dir(tmp_dest.parent)

                urllib.request.urlretrieve(url, tmp_dest)

                # Move to final location
                tmp_dest.rename(dest)
                print("✓")
                return True

            except Exception as e:
                if attempt < retries - 1:
                    print(f"Retry {attempt + 1}...")
                else:
                    print(f"✗ Failed: {e}")
                    return False

        return False

    def _save_installation_metadata(self, version_dir: Path, metadata: Dict) -> None:
        """Save installation metadata for conflict detection.

        Creates .metadata.json with file checksums.
        """
        meta = {
            "version": metadata.get("version"),
            "installed_at": None,  # Set when actually written
            "files": {},
        }

        # Compute checksums for tracking
        for root, dirs, files in os.walk(version_dir):
            for file in files:
                if file == ".metadata.json":
                    continue

                file_path = Path(root) / file
                rel_path = file_path.relative_to(version_dir)

                try:
                    hash_val = compute_file_hash(file_path)
                    meta["files"][str(rel_path)] = {
                        "original_hash": hash_val,
                        "current_hash": hash_val,
                        "upstream_hash": None,
                    }
                except Exception:
                    pass

        # Write metadata
        meta_file = version_dir / ".metadata.json"
        with open(meta_file, "w") as f:
            json.dump(meta, f, indent=2)

