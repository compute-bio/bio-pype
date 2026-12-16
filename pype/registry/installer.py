"""Package installer - downloads and installs workflows.

This module handles downloading package files from registry metadata and
installing them to the local cache directory with proper versioning.
"""

import logging
import random
import shutil
import time
import urllib.request
from enum import Enum
from pathlib import Path

from pype import __config__

logger = logging.getLogger(__name__)

# Seconds to wait for a registry file server to answer (per attempt)
DOWNLOAD_TIMEOUT = 30
from pype.registry.database import PackageDatabase
from pype.registry.git_utils import run_git
from pype.registry.hashing import ensure_dir


class InstallResult(str, Enum):
    """Outcome of an install attempt.

    ALREADY_INSTALLED is a success with nothing to do, and must stay
    distinguishable from FAILED so callers do not report an error for it.
    """

    INSTALLED = "installed"
    ALREADY_INSTALLED = "already_installed"
    FAILED = "failed"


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
        self,
        metadata: dict,
        version: str,
        force: bool = False,
        category: str = None,
        registry_name: str = "",
    ) -> "InstallResult":
        """Install a package from metadata.

        Args:
            metadata: Package metadata from version YAML
            version: Version string
            force: Overwrite existing installation
            category: Category (e.g., 'sci-genomics'). If not provided,
                     will use from metadata or default to 'unknown'
            registry_name: Registry directory name (e.g., 'workflows-registry')

        Returns:
            InstallResult. ALREADY_INSTALLED is not FAILED: this used to return
            False for both, so re-installing the current version reported an
            error and exited non-zero.
        """
        workflow = metadata.get("workflow", {})
        package_name = workflow.get("name")
        # Use provided category, then metadata, then default
        if not category:
            category = metadata.get("category", "unknown")

        if not package_name:
            logger.error("Package name not found in metadata")
            return InstallResult.FAILED

        # Check if already installed
        existing = self.db.get_package(
            package_name, registry_name=registry_name, category=category
        )
        if existing and not force:
            if existing["version"] == version:
                logger.info(
                    "Package already installed: %s @ %s", package_name, version
                )
                return InstallResult.ALREADY_INSTALLED

        # Create versioned installation directory
        version_dir = self._create_version_dir(
            package_name, category, registry_name, version
        )

        try:
            # Create subdirectories
            snippets_dir = ensure_dir(version_dir / "snippets")
            pipelines_dir = ensure_dir(version_dir / "pipelines")
            profiles_dir = ensure_dir(version_dir / "profiles")
            queues_dir = ensure_dir(version_dir / "queues")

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

            for queue in metadata.get("queues", []):
                raw_url = queue.get("raw_url", "")
                if raw_url:
                    logger.warning(
                        "%s ships a queue module (%s); it runs on the "
                        "coordinator",
                        package_name,
                        queue.get("name", ""),
                    )
                    dest = queues_dir / Path(queue.get("path", "")).name
                    if self._download_file(raw_url, dest):
                        file_count += 1
                    else:
                        failed.append(dest.name)

            # A profile entry may carry the profile, its .yaml.spec, or both;
            # the spec is what `pype profiles build` reads after install.
            for profile in metadata.get("profiles", []):
                for url_key, path_key in (
                    ("raw_url", "path"),
                    ("spec_raw_url", "spec_path"),
                ):
                    raw_url = profile.get(url_key, "")
                    if not raw_url:
                        continue
                    dest = profiles_dir / Path(profile.get(path_key, "")).name
                    if self._download_file(raw_url, dest):
                        file_count += 1
                    else:
                        failed.append(dest.name)

            if failed:
                logger.error(
                    "%d file(s) failed to download: %s",
                    len(failed),
                    ", ".join(failed),
                )
                raise RuntimeError(f"{len(failed)} download(s) failed")

            # Init git repo to track user changes
            self._git_init_version(version_dir, package_name, version)

            # Record in database
            self.db.install_package(
                name=package_name,
                category=category,
                registry_name=registry_name,
                version=version,
                registry_url=source.get("repo", ""),
                description=workflow.get("description", ""),
            )

            logger.info(
                "Installed %s @ %s (%d files) -> %s",
                package_name,
                version,
                file_count,
                version_dir,
            )

            return InstallResult.INSTALLED

        except Exception as e:
            logger.error("Installation failed: %s", e)
            # Cleanup on failure
            if version_dir.exists():
                shutil.rmtree(version_dir)
            return InstallResult.FAILED

    def _create_version_dir(
        self, package_name: str, category: str, registry_name: str, version: str
    ) -> Path:
        """Create versioned installation directory.

        Structure: installed/{registry_name}/{category}/{name}/{version}/
        """
        version_dir = (
            self.installed_dir
            / registry_name
            / category
            / package_name
            / version
        )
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
                logger.info("Downloading %s...", dest.name)

                # Download to temp location
                tmp_dest = self.tmp_dir / dest.name
                ensure_dir(tmp_dest.parent)

                # urlretrieve has no timeout: a host that never answers
                # would hang the install with no error
                with urllib.request.urlopen(
                    url, timeout=DOWNLOAD_TIMEOUT
                ) as resp, open(tmp_dest, "wb") as out:
                    shutil.copyfileobj(resp, out)

                # Move to final location
                tmp_dest.rename(dest)
                return True

            except Exception as e:
                if attempt < retries - 1:
                    delay = 2**attempt + random.uniform(0, 1)
                    logger.warning(
                        "Retry %d/%d for %s in %.1fs: %s",
                        attempt + 1,
                        retries - 1,
                        dest.name,
                        delay,
                        e,
                    )
                    time.sleep(delay)
                else:
                    logger.error(
                        "Failed to download %s after %d attempts: %s",
                        dest.name,
                        retries,
                        e,
                    )
                    return False

    def _git_init_version(
        self, version_dir: Path, package_name: str, version: str
    ) -> None:
        """Initialize a git repo in the version dir to track user changes."""
        (version_dir / ".gitignore").write_text("__pycache__/\n*.pyc\n")
        for args in [
            ["init"],
            ["config", "user.email", "pype@pype"],
            ["config", "user.name", "pype"],
            ["add", "."],
            ["commit", "-m", f"install {package_name}=={version}"],
        ]:
            run_git(version_dir, args)
