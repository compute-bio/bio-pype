"""Conflict detection for package updates using git.

Each installed version is a local git repository (initialized at install time).
User changes are detected via `git status`, and exported as patches via `git diff`.
"""

import logging
import shutil
from pathlib import Path
from typing import Optional

from pype import __config__

logger = logging.getLogger(__name__)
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
        v = versions[0]
        return (
            self.installed_dir
            / v["registry_name"]
            / v["category"]
            / package_name
            / version
        )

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
        return [
            line[3:].strip()
            for line in result.stdout.splitlines()
            if line.strip()
        ]

    def export_patch(self, package_name: str, version: str) -> Optional[str]:
        """Export user changes as a unified diff patch string.

        Returns None if there are no changes or the version dir is not a git repo.
        """
        path = self._version_dir(package_name, version)
        if not path or not (path / ".git").exists():
            return None
        patch = run_git(path, ["diff", "HEAD"]).stdout
        return patch if patch.strip() else None

    def copy_untracked(
        self, package_name: str, version: str, target_dir: Path
    ) -> list[str]:
        """Copy untracked files from an installed version to target_dir.

        Returns list of relative paths copied.
        """
        path = self._version_dir(package_name, version)
        if not path or not (path / ".git").exists():
            return []
        result = run_git(path, ["ls-files", "--others", "--exclude-standard"])
        files = [f.strip() for f in result.stdout.splitlines() if f.strip()]
        copied = []
        for rel_path in files:
            src = path / rel_path
            dst = target_dir / rel_path
            if src.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                copied.append(rel_path)
        return copied

    def pick_version_to_carry(
        self, package_name: str, to_version: str
    ) -> Optional[str]:
        """Scan installed versions for user changes; prompt user to pick one to carry forward.

        Returns the version string to carry changes from, or None to skip.
        """
        other_versions = [
            v
            for v in self.db.get_package_versions(package_name)
            if v["version"] != to_version
        ]
        if not other_versions:
            return None
        modified = [
            (v, self.changed_files(package_name, v["version"]))
            for v in other_versions
        ]
        modified = [(v, files) for v, files in modified if files]
        if not modified:
            return None
        if len(modified) == 1:
            v, files = modified[0]
            print(f"\nWarning: you modified these files in {v['version']}:")
            for f in files:
                print(f"  {f}")
            response = (
                input(f"\nCarry changes to {to_version}? [y/n] ")
                .strip()
                .lower()
            )
            return v["version"] if response == "y" else None
        print("\nWarning: multiple installed versions have local changes:")
        for i, (v, files) in enumerate(modified, 1):
            print(f"  {i}) {v['version']}: {', '.join(files)}")
        print("  0) Skip")
        choice = input(
            f"\nCarry changes from which version to {to_version}? [0-{len(modified)}] "
        ).strip()
        if choice.isdigit() and 1 <= int(choice) <= len(modified):
            return modified[int(choice) - 1][0]["version"]
        return None

    def carry_changes(
        self, package_name: str, from_version: str, target_dir: Path
    ) -> None:
        """Apply tracked patch and copy untracked files from from_version to target_dir."""
        patch = self.export_patch(package_name, from_version)
        if patch:
            if self.apply_patch(patch, target_dir):
                logger.info("Tracked changes re-applied to the new version")
            else:
                logger.warning(
                    "Could not re-apply tracked changes automatically"
                )
        copied = self.copy_untracked(package_name, from_version, target_dir)
        if copied:
            logger.info(
                "Copied %d untracked file(s): %s",
                len(copied),
                ", ".join(copied),
            )

    def apply_patch(self, patch: str, target_dir: Path) -> bool:
        """Apply a patch to a target directory using git apply --3way.

        Returns True if the patch applied cleanly (possibly with auto-merges).
        """
        if not (target_dir / ".git").exists():
            return False
        result = run_git(target_dir, ["apply", "--3way"], input=patch)
        if result.returncode != 0 and result.stderr.strip():
            logger.error("%s", result.stderr.strip())
        return result.returncode == 0
