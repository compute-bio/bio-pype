"""Bio-pype registry system for workflow metadata extraction and management.

This package provides tools for:
1. Extracting metadata from bio-pype workflows, profiles, and snippets
2. Managing package installations from remote registries
3. Git-based user change detection for installed packages

Metadata Extraction:
    SnippetRegistry: Main registry for extracting workflow metadata
    RegistryBuilder: Build Portage-style package registries

Package Management:
    RegistryManager: Sync and query remote package registries
    PackageDatabase: Track installed packages
    PackageInstaller: Install and uninstall packages
    InstallResult: Outcome of an install attempt
    ConflictDetector: Detect and export user changes via git

Metadata Classes:
    WorkflowManifest: Complete workflow manifest
    SnippetMetadata: Snippet metadata
    ProfileMetadata: Profile metadata
    PipelineMetadata: Pipeline metadata
    Interface: Snippet interface definition

Utilities:
    GitInfo: Git repository information
    get_git_info: Extract git information from repository
"""

from pype.registry.builder import RegistryBuilder
from pype.registry.conflicts import ConflictDetector
from pype.registry.database import PackageDatabase
from pype.registry.extractors import SnippetMetadataExtractor
from pype.registry.git_utils import GitInfo, get_git_info, run_git
from pype.registry.installer import InstallResult, PackageInstaller
from pype.registry.manager import RegistryManager
from pype.registry.metadata import (
    Interface,
    PipelineMetadata,
    ProfileMetadata,
    SnippetMetadata,
    WorkflowManifest,
)
from pype.registry.snippet_registry import SnippetRegistry

__all__ = [
    # Metadata extraction
    "SnippetRegistry",
    "RegistryBuilder",
    "SnippetMetadataExtractor",
    # Package management
    "RegistryManager",
    "PackageDatabase",
    "PackageInstaller",
    "InstallResult",
    "ConflictDetector",
    # Metadata classes
    "WorkflowManifest",
    "SnippetMetadata",
    "ProfileMetadata",
    "PipelineMetadata",
    "Interface",
    # Git utilities
    "GitInfo",
    "get_git_info",
    "run_git",
]
