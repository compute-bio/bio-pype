"""Conflict detection for package updates using git.

Each installed version is a local git repository (initialized at install time).
User changes are detected via `git status`, and exported as patches via `git diff`.
"""

from pathlib import Path
from typing import Optional

from pype import __config__
from pype.registry.database import PackageDatabase
from pype.registry.git_utils import run_git


class ConflictDetector:
    """Detects and exports user changes in installed packages using git."""

    def __init__(self, cache_dir: Path = None, db: PackageDatabase = None):
        if cache_dir is None:
            cache_dir = Path(__config__.PYPE_HOME) / "cache" / ".registry_cache"
        self.cache_dir = Path(cache_dir)
        self.installed_dir = self.cache_dir / "installed"

        if db is None:
            db = PackageDatabase(self.cache_dir / "db" / "installed.db")
        self.db = db

    def _version_dir(self, package_name: str, version: str) -> Optional[Path]:
        """Return the installed path for a specific package version."""
        versions = [
            v
            for v in self.db.get_package_versions(package_name)
            if v["version"] == version
        ]
        if not versions:
            return None
        return self.installed_dir / versions[0]["category"] / package_name / version

    def has_changes(self, package_name: str, version: str) -> bool:
        """Return True if the user has modified any files in the installed version."""
        path = self._version_dir(package_name, version)
        if not path or not (path / ".git").exists():
            return False
        return bool(run_git(path, ["status", "--porcelain"]).stdout.strip())

    def changed_files(self, package_name: str, version: str) -> list[str]:
        """Return list of modified/added/deleted files relative to install state."""
        path = self._version_dir(package_name, version)
        if not path or not (path / ".git").exists():
            return []
        result = run_git(path, ["status", "--porcelain"])
        return [line[3:].strip() for line in result.stdout.splitlines() if line.strip()]

    def export_patch(self, package_name: str, version: str) -> Optional[str]:
        """Export user changes as a unified diff patch string.

        Returns None if there are no changes or the version dir is not a git repo.
        """
        path = self._version_dir(package_name, version)
        if not path or not (path / ".git").exists():
            return None
        patch = run_git(path, ["diff", "HEAD"]).stdout.strip()
        return patch if patch else None

    def apply_patch(self, patch: str, target_dir: Path) -> bool:
        """Apply a patch to a target directory using git apply --3way.

        Returns True if the patch applied cleanly (possibly with auto-merges).
        """
        if not (target_dir / ".git").exists():
            return False
        return run_git(target_dir, ["apply", "--3way"], input=patch).returncode == 0
