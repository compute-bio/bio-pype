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

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Optional

from pype.registry.git_utils import GitInfo

if TYPE_CHECKING:
    from pype.utils.introspect import ArgumentInfo


@dataclass
class Interface:
    """Input/output contract of a snippet.

    Defines what a snippet requires (arguments, profile variables, namespaces)
    and what it produces (result files, outputs).
    """

    arguments: list[ArgumentInfo] = field(default_factory=list)
    results: list[str] = field(default_factory=list)
    profile_vars: list[str] = field(default_factory=list)
    namespaces: list[str] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)

    def to_canonical(self) -> str:
        """Convert to canonical JSON representation for hashing."""
        return json.dumps(
            {
                "arguments": sorted([a.name for a in self.arguments]),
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


@dataclass
class SnippetMetadata:
    """Metadata for a single snippet, in the lean form published for indexing.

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
    tools: list[str] = field(default_factory=list)
    keywords_auto: list[str] = field(default_factory=list)
    git_info: Optional[GitInfo] = None
    canonical_url: str = ""  # Browser view URL
    raw_url: str = ""  # Raw download URL

    def to_dict(self) -> dict:
        """Convert to dictionary for the published version YAML.

        `interface.profile_vars` names exactly which profile-provided reference
        data this snippet consumes; the profile entry lists what it provides.
        """
        result = {
            "path": self.path,
            "title": self.title,
            "description": self.description,
        }

        if self.requirements:
            result["requirements"] = self.requirements
        if self.tools:
            result["tools"] = self.tools
        if self.keywords_auto:
            result["keywords"] = self.keywords_auto
        if self.canonical_url:
            result["url"] = self.canonical_url
        if self.raw_url:
            result["raw_url"] = self.raw_url

        result["hashes"] = {
            "content": self.content_hash,
            "semantic": self.semantic_hash,
            "interface": self.interface_hash,
        }

        result["interface"] = {
            "args": [a.name for a in self.interface.arguments],
            "results": self.interface.results,
            "namespaces": self.interface.namespaces,
        }
        if self.interface.profile_vars:
            result["interface"]["profile_vars"] = self.interface.profile_vars

        return result


@dataclass
class ProfileMetadata:
    """Metadata from a profile, and the spec that builds it.

    Profiles in the same workflow share structure but differ in:
    - genome_build (hg19, hg38, t2t, etc.)
    - execution environment (docker, env_module, conda, etc.)
    - mode (tumorOnly, tumorNormal, etc.)

    A workflow may ship the profile, the co-located ``.yaml.spec`` that builds
    it, or both. One entry covers the pair: ``path``/``raw_url`` address the
    profile and ``spec_path``/``spec_raw_url`` the spec, and either side may be
    empty. Metadata is read from the profile whenever it is shipped, since a
    spec and the profile it builds describe the same thing and the profile is
    the resolved form.
    """

    path: str
    name: str
    description: str = ""
    genome_build: str = ""
    provides_vars: list[str] = field(default_factory=list)
    namespaces: dict[str, dict] = field(default_factory=dict)
    tools: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    canonical_url: str = ""
    raw_url: str = ""
    spec_path: str = ""
    spec_canonical_url: str = ""
    spec_raw_url: str = ""
    # Arguments `pype profiles build` will ask for; empty without a spec
    build_arguments: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        """Convert to dictionary for the published version YAML."""
        result = {
            "name": self.name,
            "path": self.path,
        }

        if self.description:
            result["description"] = self.description
        if self.genome_build:
            result["genome_build"] = self.genome_build
        # The reference data this profile defines, declared rather than
        # guessed. A snippet's interface.profile_vars names which of these it
        # consumes.
        if self.provides_vars:
            result["provides_vars"] = self.provides_vars
        if self.tools:
            result["tools"] = self.tools
        if self.tags:
            result["tags"] = self.tags

        if self.canonical_url:
            result["url"] = self.canonical_url
        if self.raw_url:
            result["raw_url"] = self.raw_url

        # The spec travels with the profile so `pype profiles build` works on
        # the installing machine; build_arguments tells the user what it needs
        # before they install.
        if self.spec_path:
            result["spec_path"] = self.spec_path
        if self.spec_canonical_url:
            result["spec_url"] = self.spec_canonical_url
        if self.spec_raw_url:
            result["spec_raw_url"] = self.spec_raw_url
        if self.build_arguments:
            result["build_arguments"] = self.build_arguments

        return result


@dataclass
class PipelineMetadata:
    """Metadata for a pipeline with step counting.

    Supports both old format (items) and new format (steps).
    """

    path: str
    name: str
    description: str = ""
    step_count: int = 0
    total_steps: Optional[int] = None
    nested_pipelines: list[str] = field(default_factory=list)
    snippets_used: list[str] = field(default_factory=list)
    arguments: list[ArgumentInfo] = field(
        default_factory=list
    )  # Full argument interface
    batches: list[str] = field(default_factory=list)
    canonical_url: str = ""
    raw_url: str = ""

    def to_dict(self) -> dict:
        """Convert to dictionary for the published version YAML."""
        result = {
            "path": self.path,
            "name": self.name,
            "description": self.description,
            "step_count": self.step_count,
        }

        if self.total_steps is not None:
            result["total_steps"] = self.total_steps

        if self.nested_pipelines:
            result["nested_pipelines"] = self.nested_pipelines

        # Argument names only, for discoverability
        if self.arguments:
            result["arguments"] = [a.name for a in self.arguments]

        if self.canonical_url:
            result["url"] = self.canonical_url
        if self.raw_url:
            result["raw_url"] = self.raw_url

        return result


@dataclass
class QueueMetadata:
    """A queue module the workflow ships; code, so only where to fetch it."""

    path: str
    name: str
    canonical_url: str = ""
    raw_url: str = ""

    def to_dict(self) -> dict:
        result = {"name": self.name, "path": self.path}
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
    description: str = ""
    snippets: list[SnippetMetadata] = field(default_factory=list)
    profiles: list[ProfileMetadata] = field(default_factory=list)
    pipelines: list[PipelineMetadata] = field(default_factory=list)
    queues: list[QueueMetadata] = field(default_factory=list)
    dependencies: list[dict] = field(default_factory=list)
