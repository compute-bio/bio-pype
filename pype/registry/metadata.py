"""Metadata dataclasses for bio-pype registry system.

This module defines the core data structures used to represent and store
metadata about snippets, profiles, pipelines, and complete workflow manifests.

Classes:
    Interface: Input/output contract specification for snippets
    SnippetMetadata: Complete metadata for a single snippet
    ProfileMetadata: Metadata extracted from profile configurations
    PipelineMetadata: Metadata for pipeline definitions with step tracking
    WorkflowManifest: Complete manifest aggregating all workflow components
"""

import hashlib
import json
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import yaml

from pype.registry.git_utils import GitInfo


@dataclass
class Interface:
    """Input/output contract of a snippet.

    Defines what a snippet requires (arguments, profile variables, namespaces)
    and what it produces (result files, outputs).
    """

    arguments: list[dict] = field(default_factory=list)
    results: list[str] = field(default_factory=list)
    profile_vars: list[str] = field(default_factory=list)
    namespaces: list[str] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)

    def to_canonical(self) -> str:
        """Convert to canonical JSON representation for hashing."""
        return json.dumps(
            {
                "arguments": sorted([a["name"] for a in self.arguments]),
                "results": sorted(self.results),
                "profile_vars": sorted(self.profile_vars),
                "namespaces": sorted(self.namespaces),
                "inputs": sorted(self.inputs),
                "outputs": sorted(self.outputs),
            },
            sort_keys=True,
        )

    def hash(self) -> str:
        """Generate a hash of the interface for compatibility checking."""
        return hashlib.sha256(self.to_canonical().encode()).hexdigest()[:16]

    def is_compatible_with(self, other: "Interface") -> dict:
        """Check compatibility with another interface.

        Args:
            other: Interface to compare against

        Returns:
            Dict with compatibility analysis including:
            - args_match: Whether arguments match exactly
            - results_match: Whether results match exactly
            - drop_in: Whether this is a drop-in replacement
            - missing_args: Arguments missing in other
            - extra_args: Extra arguments in other
        """
        self_args = set(a["name"] for a in self.arguments)
        other_args = set(a["name"] for a in other.arguments)
        self_results = set(self.results)
        other_results = set(other.results)

        return {
            "args_match": self_args == other_args,
            "results_match": self_results == other_results,
            "drop_in": self_args == other_args and self_results == other_results,
            "missing_args": list(self_args - other_args),
            "extra_args": list(other_args - self_args),
        }


@dataclass
class SnippetMetadata:
    """Metadata for a single snippet - lean format for indexing.

    Contains all extracted information about a snippet including its interface,
    requirements, and provenance information from git.
    """

    path: str
    title: str
    description: str
    snippet_type: str = "markdown"  # "markdown" or "python"
    requirements: dict = field(default_factory=dict)
    content_hash: str = ""
    semantic_hash: str = ""
    interface_hash: str = ""
    interface: Interface = field(default_factory=Interface)
    references: List[str] = field(default_factory=list)
    tools: List[str] = field(default_factory=list)
    keywords_auto: List[str] = field(default_factory=list)
    git_info: Optional[GitInfo] = None
    canonical_url: str = ""  # Browser view URL
    raw_url: str = ""  # Raw download URL

    def to_dict(self, lean: bool = True) -> dict:
        """Convert to dictionary.

        Args:
            lean: If True, output minimal metadata for indexing.
                  If False, include full interface details.

        Returns:
            Dictionary representation of metadata
        """
        result = {
            "path": self.path,
            "title": self.title,
            "description": self.description,
        }

        # Only include non-empty/non-default values
        if self.requirements:
            result["requirements"] = self.requirements
        if self.tools:
            result["tools"] = self.tools
        if self.keywords_auto:
            result["keywords"] = self.keywords_auto
        if self.references:
            result["references"] = self.references
        if self.canonical_url:
            result["url"] = self.canonical_url
        if self.raw_url:
            result["raw_url"] = self.raw_url

        # Hashes for similarity detection
        result["hashes"] = {
            "content": self.content_hash,
            "semantic": self.semantic_hash,
            "interface": self.interface_hash,
        }

        if lean:
            # Lean format: just counts and key names
            result["interface"] = {
                "args": [a.get("name") or a for a in self.interface.arguments]
                if self.interface.arguments
                else [],
                "results": self.interface.results,
                "namespaces": self.interface.namespaces,
            }
            # Only include if non-empty
            if self.interface.profile_vars:
                result["interface"]["profile_vars"] = self.interface.profile_vars
        else:
            # Full format with all argument details
            result["interface"] = {
                "arguments": self.interface.arguments,
                "results": self.interface.results,
                "profile_vars": self.interface.profile_vars,
                "namespaces": self.interface.namespaces,
                "inputs": self.interface.inputs,
                "outputs": self.interface.outputs,
            }
            result["snippet_type"] = self.snippet_type
            if self.git_info:
                result["git"] = self.git_info.to_dict()

        return result


@dataclass
class ProfileMetadata:
    """Metadata from a profile.

    Profiles in the same workflow share structure but differ in:
    - genome_build (hg19, hg38, t2t, etc.)
    - execution environment (docker, env_module, conda, etc.)
    - mode (tumorOnly, tumorNormal, etc.)
    """

    path: str
    name: str
    description: str = ""
    genome_build: str = ""
    provides_vars: list[str] = field(default_factory=list)
    references: list[str] = field(default_factory=list)
    namespaces: dict[str, str] = field(default_factory=dict)
    tools: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)  # Distinctive tags for search
    canonical_url: str = ""  # Browser view URL
    raw_url: str = ""  # Raw download URL

    def to_dict(self, lean: bool = True) -> dict:
        """Convert to dictionary for manifest.

        Args:
            lean: If True, use compact format

        Returns:
            Dictionary representation
        """
        result = {
            "name": self.name,
            "path": self.path,
        }

        if self.tags:
            result["tags"] = self.tags

        if self.canonical_url:
            result["url"] = self.canonical_url
        if self.raw_url:
            result["raw_url"] = self.raw_url

        if not lean:
            if self.description:
                result["description"] = self.description
            if self.genome_build:
                result["genome_build"] = self.genome_build
            if self.references:
                result["references"] = self.references
            if self.tools:
                result["tools"] = self.tools

        return result


@dataclass
class PipelineMetadata:
    """Metadata for a pipeline with step counting.

    Supports both old format (items) and new format (steps).
    """

    path: str
    name: str
    description: str = ""
    step_count: int = 0  # Direct steps in this pipeline
    total_steps: Optional[int] = None  # Resolved count (None if unresolvable)
    nested_pipelines: List[str] = field(
        default_factory=list
    )  # Referenced pipeline names
    snippets_used: List[str] = field(default_factory=list)  # Snippet names used
    arguments: Dict[str, str] = field(default_factory=dict)  # Pipeline arguments
    batches: List[str] = field(default_factory=list)  # Batch definitions
    canonical_url: str = ""  # Browser view URL
    raw_url: str = ""  # Raw download URL

    def to_dict(self, lean: bool = True) -> dict:
        """Convert to dictionary for manifest.

        Args:
            lean: If True, use compact format

        Returns:
            Dictionary representation
        """
        result = {
            "path": self.path,
            "name": self.name,
            "description": self.description,
            "step_count": self.step_count,
        }

        # Include total_steps if resolved
        if self.total_steps is not None:
            result["total_steps"] = self.total_steps

        if self.nested_pipelines:
            result["nested_pipelines"] = self.nested_pipelines

        if not lean:
            if self.snippets_used:
                result["snippets"] = self.snippets_used
            if self.arguments:
                result["arguments"] = list(self.arguments.keys())
            if self.batches:
                result["batches"] = self.batches

        if self.canonical_url:
            result["url"] = self.canonical_url
        if self.raw_url:
            result["raw_url"] = self.raw_url

        return result


@dataclass
class WorkflowManifest:
    """Complete manifest for a workflow.

    Aggregates metadata from all components (snippets, profiles, pipelines)
    into a single manifest file suitable for publishing and indexing.
    """

    name: str
    version: str
    description: str = ""  # Aggregated from pipeline descriptions
    snippets: List[SnippetMetadata] = field(default_factory=list)
    profiles: List[ProfileMetadata] = field(default_factory=list)
    pipelines: List[PipelineMetadata] = field(default_factory=list)
    dependencies: List[dict] = field(default_factory=list)

    def save(self, path: str, lean: bool = True):
        """Save manifest to YAML file.

        Args:
            path: Output file path
            lean: If True, use compact format suitable for indexing
        """
        workflow_info = {"name": self.name, "version": self.version}
        if self.description:
            workflow_info["description"] = self.description

        data = {
            "workflow": workflow_info,
            "snippets": [s.to_dict(lean=lean) for s in self.snippets],
            "pipelines": [p.to_dict(lean=lean) for p in self.pipelines],
        }

        # Only include profiles if they have useful info
        if self.profiles:
            data["profiles"] = [p.to_dict(lean=lean) for p in self.profiles]

        with open(path, "w") as f:
            yaml.dump(data, f, default_flow_style=False, sort_keys=False)
