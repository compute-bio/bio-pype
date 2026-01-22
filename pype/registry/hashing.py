"""Hashing utilities for registry operations.

Consolidated from both snippet_registry and pype_registry_manager utils.
"""

import hashlib
import re
from pathlib import Path
from typing import Optional

# Regex patterns for parsing
PROFILE_VAR_PATTERN = re.compile(r"%\(profile_(\w+)\)s")
NAMESPACE_PATTERN = re.compile(r"namespace=(\w+)")


def compute_file_hash(file_path: Path, algorithm: str = "sha256") -> str:
    """Compute hash of a file.

    Args:
        file_path: Path to file
        algorithm: Hash algorithm ('sha256', 'md5', etc.)

    Returns:
        Hex digest of file hash
    """
    hasher = hashlib.new(algorithm)
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(8192)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def short_hash(full_hash: str, length: int = 8) -> str:
    """Shorten a hash to N characters.

    Args:
        full_hash: Full hash string
        length: Number of characters to keep

    Returns:
        Shortened hash
    """
    return full_hash[:length]


def find_package_path(registry_dir: Path, package_name: str) -> Optional[Path]:
    """Find a package directory in registry.

    Args:
        registry_dir: Root of registry
        package_name: Name of package to find

    Returns:
        Path to package directory or None
    """
    for pkg_dir in registry_dir.rglob(f"{package_name}"):
        if pkg_dir.is_dir() and (pkg_dir / "manifest.yaml").exists():
            return pkg_dir
    return None


def ensure_dir(path: Path) -> Path:
    """Ensure directory exists, creating if needed.

    Args:
        path: Directory path to ensure exists

    Returns:
        The path (for chaining)
    """
    path.mkdir(parents=True, exist_ok=True)
    return path


def safe_symlink(target: Path, link: Path, force: bool = False) -> None:
    """Create symlink safely.

    Args:
        target: Target path
        link: Symlink path
        force: If True, remove existing symlink

    Raises:
        FileExistsError: If symlink exists and force=False
    """
    if link.exists() or link.is_symlink():
        if force:
            link.unlink()
        else:
            raise FileExistsError(f"Symlink already exists: {link}")

    link.symlink_to(target)


def human_readable_size(bytes_size: int) -> str:
    """Convert bytes to human-readable format.

    Args:
        bytes_size: Size in bytes

    Returns:
        Human-readable string (e.g., "1.5MB")
    """
    for unit in ["B", "KB", "MB", "GB"]:
        if bytes_size < 1024:
            return f"{bytes_size:.1f}{unit}"
        bytes_size /= 1024
    return f"{bytes_size:.1f}TB"
