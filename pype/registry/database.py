"""SQLite database for tracking installed packages.

This module provides the PackageDatabase class for managing installed packages,
their versions, file checksums, and registry information.
"""

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional


class PackageDatabase:
    """Manages SQLite database for installed packages and metadata."""

    def __init__(self, db_path: Path):
        """Initialize database connection and create schema if needed."""
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self._create_schema()

    def _create_schema(self):
        """Create tables if they don't exist."""
        cursor = self.conn.cursor()

        # Packages table - supports multiple versions per package
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS packages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                version TEXT NOT NULL,
                is_current INTEGER DEFAULT 0,
                installed_at TEXT NOT NULL,
                registry_url TEXT,
                description TEXT,
                homepage TEXT,
                UNIQUE(name, version)
            )
        """)

        # Files table for tracking checksums
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                package_name TEXT NOT NULL,
                package_version TEXT NOT NULL,
                path TEXT NOT NULL,
                type TEXT,
                original_hash TEXT,
                current_hash TEXT,
                UNIQUE(package_name, package_version, path)
            )
        """)

        self.conn.commit()

    def install_package(
        self,
        name: str,
        category: str,
        version: str,
        registry_url: str = "",
        description: str = "",
        homepage: str = "",
    ) -> None:
        """Record a newly installed package version.

        Sets this version as current and marks any other versions of this package as not current.
        """
        cursor = self.conn.cursor()
        installed_at = datetime.now().isoformat()

        # Set all other versions of this package to not current
        cursor.execute(
            """
            UPDATE packages SET is_current = 0 WHERE name = ?
        """,
            (name,),
        )

        # Insert or update this version
        cursor.execute(
            """
            INSERT OR REPLACE INTO packages
            (name, category, version, is_current, installed_at, registry_url, description, homepage)
            VALUES (?, ?, ?, 1, ?, ?, ?, ?)
        """,
            (
                name,
                category,
                version,
                installed_at,
                registry_url,
                description,
                homepage,
            ),
        )

        self.conn.commit()

    def get_installed_packages(self) -> List[Dict]:
        """Get list of all installed package versions."""
        cursor = self.conn.cursor()
        cursor.execute("SELECT * FROM packages ORDER BY category, name, version")
        return [dict(row) for row in cursor.fetchall()]

    def get_package(self, name: str) -> Optional[Dict]:
        """Get the current (active) version of a package."""
        cursor = self.conn.cursor()
        cursor.execute(
            "SELECT * FROM packages WHERE name = ? AND is_current = 1", (name,)
        )
        row = cursor.fetchone()
        return dict(row) if row else None

    def get_package_versions(self, name: str) -> List[Dict]:
        """Get all installed versions of a package."""
        cursor = self.conn.cursor()
        cursor.execute(
            "SELECT * FROM packages WHERE name = ? ORDER BY version", (name,)
        )
        return [dict(row) for row in cursor.fetchall()]

    def set_current_version(self, name: str, version: str) -> None:
        """Set a specific version as the current (active) version."""
        cursor = self.conn.cursor()
        cursor.execute(
            """
            UPDATE packages SET is_current = 0 WHERE name = ?
        """,
            (name,),
        )
        cursor.execute(
            """
            UPDATE packages SET is_current = 1 WHERE name = ? AND version = ?
        """,
            (name, version),
        )
        self.conn.commit()

    def remove_package(self, name: str, version: str = None) -> None:
        """Remove a package record.

        Args:
            name: Package name
            version: Specific version to remove. If None, removes all versions.
        """
        cursor = self.conn.cursor()

        if version:
            # Remove specific version
            cursor.execute(
                "DELETE FROM packages WHERE name = ? AND version = ?", (name, version)
            )
            cursor.execute(
                "DELETE FROM files WHERE package_name = ? AND package_version = ?",
                (name, version),
            )
        else:
            # Remove all versions
            cursor.execute("DELETE FROM packages WHERE name = ?", (name,))
            cursor.execute("DELETE FROM files WHERE package_name = ?", (name,))

        self.conn.commit()

    def get_package_files(self, package_name: str) -> List[Dict]:
        """Get all files for a package with checksums."""
        cursor = self.conn.cursor()
        cursor.execute(
            "SELECT * FROM files WHERE package_name = ? ORDER BY path", (package_name,)
        )
        return [dict(row) for row in cursor.fetchall()]

    def close(self):
        """Close database connection."""
        self.conn.close()
