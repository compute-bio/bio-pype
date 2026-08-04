"""SQLite database for tracking installed packages.

This module provides the PackageDatabase class for managing installed packages,
their versions and registry information.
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
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS packages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                registry_name TEXT NOT NULL DEFAULT '',
                version TEXT NOT NULL,
                installed_at TEXT NOT NULL,
                registry_url TEXT,
                description TEXT,
                homepage TEXT,
                UNIQUE(registry_name, category, name, version)
            )
        """)
        self.conn.commit()

    def install_package(
        self,
        name: str,
        category: str,
        version: str,
        registry_name: str = "",
        registry_url: str = "",
        description: str = "",
        homepage: str = "",
    ) -> None:
        """Record a newly installed package version."""
        cursor = self.conn.cursor()
        cursor.execute(
            """
            INSERT OR REPLACE INTO packages
            (name, category, registry_name, version, installed_at, registry_url, description, homepage)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name,
                category,
                registry_name,
                version,
                datetime.now().isoformat(),
                registry_url,
                description,
                homepage,
            ),
        )
        self.conn.commit()

    def get_installed_packages(self) -> List[Dict]:
        """Get list of all installed package versions."""
        cursor = self.conn.cursor()
        cursor.execute(
            "SELECT * FROM packages ORDER BY registry_name, category, name, version"
        )
        return [dict(row) for row in cursor.fetchall()]

    def get_package(
        self, name: str, registry_name: str = "", category: str = ""
    ) -> Optional[Dict]:
        """Get the most recently installed version of a package.

        If registry_name or category are given, filter to that specific atom.
        """
        cursor = self.conn.cursor()
        query = "SELECT * FROM packages WHERE name = ?"
        params = [name]
        if registry_name:
            query += " AND registry_name = ?"
            params.append(registry_name)
        if category:
            query += " AND category = ?"
            params.append(category)
        query += " ORDER BY installed_at DESC LIMIT 1"
        cursor.execute(query, params)
        row = cursor.fetchone()
        return dict(row) if row else None

    def get_package_versions(
        self, name: str, registry_name: str = "", category: str = ""
    ) -> List[Dict]:
        """Get all installed versions of a package.

        If registry_name or category are given, filter to that specific atom.
        """
        cursor = self.conn.cursor()
        query = "SELECT * FROM packages WHERE name = ?"
        params = [name]
        if registry_name:
            query += " AND registry_name = ?"
            params.append(registry_name)
        if category:
            query += " AND category = ?"
            params.append(category)
        query += " ORDER BY installed_at DESC"
        cursor.execute(query, params)
        return [dict(row) for row in cursor.fetchall()]

    def find_package_matches(
        self, name: str, registry_name: str = "", category: str = ""
    ) -> List[Dict]:
        """Return all distinct (registry_name, category) combinations for a package name.

        Used to detect ambiguity when an unqualified atom matches multiple installs.
        """
        cursor = self.conn.cursor()
        query = "SELECT DISTINCT registry_name, category FROM packages WHERE name = ?"
        params = [name]
        if registry_name:
            query += " AND registry_name = ?"
            params.append(registry_name)
        if category:
            query += " AND category = ?"
            params.append(category)
        cursor.execute(query, params)
        return [dict(row) for row in cursor.fetchall()]

    def remove_package(
        self,
        name: str,
        version: str = None,
        registry_name: str = "",
        category: str = "",
    ) -> None:
        """Remove a package record.

        Args:
            name: Package name
            version: Specific version to remove. If None, removes all versions.
            registry_name: Filter to specific registry (optional).
            category: Filter to specific category (optional).
        """
        cursor = self.conn.cursor()
        query = "DELETE FROM packages WHERE name = ?"
        params = [name]
        if version:
            query += " AND version = ?"
            params.append(version)
        if registry_name:
            query += " AND registry_name = ?"
            params.append(registry_name)
        if category:
            query += " AND category = ?"
            params.append(category)
        cursor.execute(query, params)
        self.conn.commit()

    def close(self):
        """Close database connection."""
        self.conn.close()
