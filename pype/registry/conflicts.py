"""Conflict detection and resolution for package updates.

This module handles detecting conflicts when updating packages, comparing
file hashes between original, current (user-modified), and upstream versions.
"""

import difflib
import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from pype import __config__
from pype.registry.database import PackageDatabase
from pype.registry.hashing import compute_file_hash


class ConflictResolver:
    """Detects and resolves conflicts when updating packages."""

    def __init__(self, cache_dir: Path = None, db: PackageDatabase = None):
        """Initialize conflict resolver.

        Args:
            cache_dir: Cache directory (defaults to PYPE_HOME/cache/.registry_cache)
            db: Package database instance
        """
        if cache_dir is None:
            cache_dir = Path(__config__.PYPE_HOME) / "cache" / ".registry_cache"
        self.cache_dir = Path(cache_dir)
        self.installed_dir = self.cache_dir / "installed"

        if db is None:
            db = PackageDatabase(self.cache_dir / "db" / "installed.db")
        self.db = db

    def detect_conflicts(
        self, package_name: str, new_metadata: Dict
    ) -> Dict[str, Dict]:
        """Detect conflicts between current and upstream versions.

        Args:
            package_name: Package name
            new_metadata: New version metadata

        Returns:
            Dict mapping file paths to conflict info:
            {
                'profiles/hg38.yaml': {
                    'status': 'conflict'|'clean'|'modified_user'|'modified_upstream',
                    'original_hash': '...',
                    'current_hash': '...',
                    'upstream_hash': '...',
                    'path': Path object
                },
                ...
            }
        """
        pkg = self.db.get_package(package_name)
        if not pkg:
            return {}

        conflicts = {}
        category = pkg["category"]
        version = pkg["version"]
        pkg_path = self.installed_dir / category / package_name / version

        # Get file hashes from .metadata.json (the source of truth for installed files)
        metadata_file = pkg_path / ".metadata.json"
        db_files = {}

        if metadata_file.exists():
            try:
                with open(metadata_file) as f:
                    metadata = json.load(f)
                    for rel_path, file_info in metadata.get("files", {}).items():
                        db_files[rel_path] = file_info
            except Exception:
                # Fall back to database if .metadata.json is corrupted
                db_files = {
                    f["path"]: f for f in self.db.get_package_files(package_name)
                }

        # Get upstream hashes from new metadata
        upstream_hashes = self._extract_hashes_from_metadata(new_metadata)

        # Compare hashes
        for rel_path, db_file in db_files.items():
            full_path = pkg_path / rel_path

            original_hash = db_file["original_hash"]
            upstream_hash = upstream_hashes.get(rel_path, "")

            # Compute actual current hash from the file on disk
            current_hash = ""
            if full_path.exists():
                current_hash = compute_file_hash(full_path)

            # Determine conflict status
            if original_hash == current_hash == upstream_hash:
                status = "clean"
            elif original_hash == current_hash != upstream_hash:
                # User didn't modify, upstream changed
                status = "clean_update"
            elif original_hash != current_hash and current_hash != upstream_hash:
                # Both user and upstream changed - USER MODIFIED AND UPSTREAM ALSO CHANGED
                status = "conflict"
            elif original_hash != current_hash == upstream_hash:
                # User modified but upstream reverted (file back to original)
                status = "user_modified"
            elif original_hash != current_hash and upstream_hash == "":
                # File was modified by user, but upstream doesn't track it (no hash available)
                status = "user_modified_no_upstream"
            else:
                status = "user_modified"

            conflicts[rel_path] = {
                "status": status,
                "original_hash": original_hash,
                "current_hash": current_hash,
                "upstream_hash": upstream_hash,
                "path": full_path if full_path.exists() else None,
            }

        return conflicts

    def _extract_hashes_from_metadata(self, metadata: Dict) -> Dict[str, str]:
        """Extract file hashes from metadata.

        Args:
            metadata: New version metadata

        Returns:
            Dict mapping file paths to content hashes
        """
        hashes = {}

        # Extract from snippets
        for snippet in metadata.get("snippets", []):
            path = snippet.get("path", "")
            snippet_hashes = snippet.get("hashes", {})
            content_hash = snippet_hashes.get("content", "")
            if path and content_hash:
                hashes[path] = content_hash

        # Extract from pipelines
        for pipeline in metadata.get("pipelines", []):
            path = pipeline.get("path", "")
            pipeline_hashes = pipeline.get("hashes", {})
            content_hash = pipeline_hashes.get("content", "")
            if path and content_hash:
                hashes[path] = content_hash

        # Extract from profiles
        for profile in metadata.get("profiles", []):
            path = profile.get("path", "")
            profile_hashes = profile.get("hashes", {})
            content_hash = profile_hashes.get("content", "")
            if path and content_hash:
                hashes[path] = content_hash

        return hashes

    def suggest_resolution(self, conflicts: Dict[str, Dict]) -> Dict[str, str]:
        """Suggest resolution strategy for each conflict.

        Args:
            conflicts: Conflicts dict from detect_conflicts()

        Returns:
            Dict mapping file paths to suggested actions:
            'keep_user' | 'accept_upstream' | 'manual_review'
        """
        suggestions = {}

        for rel_path, conflict in conflicts.items():
            status = conflict["status"]

            if status == "clean":
                suggestions[rel_path] = "skip"
            elif status == "clean_update":
                suggestions[rel_path] = "accept_upstream"
            elif status == "user_modified":
                # User changed, but original and upstream are same
                suggestions[rel_path] = "keep_user"
            elif status == "conflict":
                # Both changed - need manual review
                suggestions[rel_path] = "manual_review"

        return suggestions

    def show_summary(self, conflicts: Dict[str, Dict]) -> None:
        """Show human-readable summary of conflicts.

        Args:
            conflicts: Conflicts dict from detect_conflicts()
        """
        clean = sum(1 for c in conflicts.values() if c["status"] == "clean")
        clean_update = sum(
            1 for c in conflicts.values() if c["status"] == "clean_update"
        )
        user_modified = sum(
            1 for c in conflicts.values() if c["status"] == "user_modified"
        )
        conflicts_count = sum(
            1 for c in conflicts.values() if c["status"] == "conflict"
        )

        print("\n=== Update Summary ===")
        print(f"Total files: {len(conflicts)}")
        if clean:
            print(f"  {clean} unchanged")
        if clean_update:
            print(f"  {clean_update} can be updated automatically")
        if user_modified:
            print(f"  {user_modified} modified by you (unchanged upstream)")
        if conflicts_count:
            print(f"  {conflicts_count} CONFLICTS (both modified)")

        if conflicts_count > 0:
            print("\nConflicted files:")
            for rel_path, conflict in conflicts.items():
                if conflict["status"] == "conflict":
                    print(f"  • {rel_path}")

    def show_diff(
        self, file_path: Path, original_content: str, new_content: str
    ) -> None:
        """Show unified diff between versions.

        Args:
            file_path: Path to file (for reference)
            original_content: Original file content
            new_content: New file content
        """
        original_lines = original_content.splitlines(keepends=True)
        new_lines = new_content.splitlines(keepends=True)

        diff = difflib.unified_diff(
            original_lines,
            new_lines,
            fromfile=f"{file_path} (your version)",
            tofile=f"{file_path} (updated)",
            lineterm="",
        )

        print(f"\n--- Diff for {file_path} ---")
        for line in diff:
            print(line.rstrip())

    def merge_update(
        self,
        package_name: str,
        new_metadata: Dict,
        new_version: str,
        force: bool = False,
        preserve_user: bool = False,
    ) -> Tuple[bool, List[str]]:
        """Merge update handling user modifications.

        Args:
            package_name: Package name
            new_metadata: New version metadata
            new_version: New version string
            force: Overwrite all user changes
            preserve_user: Keep all user modifications

        Returns:
            (success: bool, backed_up_files: List[str])
        """
        pkg = self.db.get_package(package_name)
        if not pkg:
            print(f"Error: Package not found: {package_name}")
            return False, []

        category = pkg["category"]
        old_version = pkg["version"]
        old_pkg_path = self.installed_dir / category / package_name / old_version
        new_pkg_path = self.installed_dir / category / package_name / new_version

        # Detect conflicts
        conflicts = self.detect_conflicts(package_name, new_metadata)
        suggestions = self.suggest_resolution(conflicts)

        # Show summary
        self.show_summary(conflicts)

        # Create backup directory
        backup_dir = old_pkg_path.parent / f".backup_{old_version}"
        backup_dir.mkdir(exist_ok=True)

        backed_up = []

        # Apply resolution
        for rel_path, suggestion in suggestions.items():
            conflict = conflicts[rel_path]
            old_file = old_pkg_path / rel_path
            new_file = new_pkg_path / rel_path

            if suggestion == "skip":
                continue
            elif suggestion == "accept_upstream":
                # File is clean, can update
                if new_file.exists():
                    old_file.unlink()
                    # Copy new file (would be done in installer)
                    print(f"  ✓ Updated: {rel_path}")
            elif suggestion == "keep_user":
                # User modified but upstream same
                if force:
                    # Backup user version
                    backup_file = backup_dir / rel_path
                    backup_file.parent.mkdir(parents=True, exist_ok=True)
                    old_file.rename(backup_file)
                    backed_up.append(str(rel_path))
                    print(f"  ↻ Backed up (user modified): {rel_path}")
                else:
                    print(f"  ⊘ Keeping: {rel_path} (user modified)")
            elif suggestion == "manual_review":
                # Both changed - need user decision
                if force:
                    # Backup user version
                    backup_file = backup_dir / rel_path
                    backup_file.parent.mkdir(parents=True, exist_ok=True)
                    old_file.rename(backup_file)
                    backed_up.append(str(rel_path))
                    print(f"  ⚠ CONFLICT RESOLVED (forced): {rel_path}")
                    print(f"    Your version backed up to: {backup_file}")
                elif preserve_user:
                    print(f"  ⊘ Keeping: {rel_path} (preserving user changes)")
                else:
                    # Show the conflict
                    print(f"\n⚠ CONFLICT: {rel_path}")
                    print(f"  Your version hash: {conflict['current_hash'][:8]}")
                    print(f"  Upstream version hash: {conflict['upstream_hash'][:8]}")
                    print(f"  Backup location: {backup_dir / rel_path}")

        if backed_up:
            print(f"\n✓ Created backup: {backup_dir}")
            return True, backed_up
        else:
            return True, []

    def interactive_merge(self, conflicts: Dict[str, Dict]) -> Dict[str, str]:
        """Interactive merge for conflicts.

        Args:
            conflicts: Conflicts dict from detect_conflicts()

        Returns:
            Dict mapping file paths to chosen actions
        """
        choices = {}

        for rel_path, conflict in conflicts.items():
            if conflict["status"] != "conflict":
                continue

            print(f"\n⚠ Conflict in {rel_path}")
            print(f"  [K]eep your version, [A]ccept upstream, [D]iff, [S]kip? ", end="")

            while True:
                response = input().strip().lower()
                if response in ["k", "a", "d", "s"]:
                    if response == "k":
                        choices[rel_path] = "keep_user"
                    elif response == "a":
                        choices[rel_path] = "accept_upstream"
                    elif response == "d":
                        # Would show diff here
                        choices[rel_path] = "manual_review"
                    elif response == "s":
                        choices[rel_path] = "skip"
                    break
                else:
                    print("Invalid choice. Please enter K, A, D, or S: ", end="")

        return choices
