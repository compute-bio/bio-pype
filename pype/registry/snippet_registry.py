"""Main registry for extracting and managing snippet metadata.

This module provides the primary SnippetRegistry class which coordinates the
extraction of metadata from all workflow components (snippets, profiles, pipelines)
and generates complete workflow manifests.

The registry integrates with existing bio-pype classes:
- Uses Profile class from pype.utils.profiles for profile parsing
- Uses Pipeline class from pype.utils.pipeline for pipeline parsing
- Uses SnippetMetadataExtractor for snippet metadata extraction

Classes:
    SnippetRegistry: Main registry class for metadata extraction
"""

import logging
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

from pype.__config__ import PYPE_PIPELINES
from pype.registry.extractors import SnippetMetadataExtractor
from pype.registry.git_utils import get_git_info, run_git
from pype.registry.metadata import (
    PipelineMetadata,
    ProfileMetadata,
    QueueMetadata,
    SnippetMetadata,
    WorkflowManifest,
)
from pype.utils.introspect import get_pipeline_interface, get_profile_interface
from pype.utils.pipeline import Pipeline
from pype.utils.profiles import Profile, ProfileSpec


class SnippetRegistry:
    """Main registry for extracting and managing snippet metadata.

    Coordinates the extraction of metadata from all workflow components
    and generates complete manifests suitable for publishing and indexing.
    """

    def __init__(
        self,
        workflow_root: str,
        local_snippets: dict = None,
        local_pipelines: Any = None,
    ):
        """Initialize registry for a workflow directory.

        Args:
            workflow_root: Root directory of the workflow module
            local_snippets: Snippet dict to pass to Pipeline for resolving snippet
                            references. Build by setting PYPE_MODULES and reloading
                            __config__, then calling snippets_modules_list.
            local_pipelines: Pipelines package to pass to Pipeline for resolving
                            dotted dependencies (step.sub_step). Build the same
                            way, from the reloaded __config__.PYPE_PIPELINES.
                            Without it a pipeline with a dotted dependency is
                            resolved against whichever package was bound when
                            pype.utils.pipeline was first imported, which on the
                            publish path is the built-in one.
        """
        self.root = Path(workflow_root)
        self.git_info = get_git_info(self.root)
        self.extractor = SnippetMetadataExtractor(git_info=self.git_info)
        self._profiles: dict[str, ProfileMetadata] = {}
        self._local_snippets = local_snippets or {}
        self._local_pipelines = (
            local_pipelines if local_pipelines is not None else PYPE_PIPELINES
        )
        self._tracked_files: Optional[set[Path]] = None  # cached on first call

    def generate_manifest(
        self, name: str = None, version: str = "0.0.0"
    ) -> WorkflowManifest:
        """Generate complete workflow manifest.

        Args:
            name: Workflow name (defaults to directory name)
            version: Version string (defaults to git commit hash)

        Returns:
            WorkflowManifest with all extracted metadata
        """
        if name is None:
            name = self.root.name

        # Use git commit as version if available
        if version == "0.0.0" and self.git_info and self.git_info.commit:
            version = self.git_info.commit[:8]

        manifest = WorkflowManifest(name=name, version=version)
        manifest.profiles = self._parse_profiles()
        self._profiles = {p.name: p for p in manifest.profiles}
        manifest.snippets = self._parse_snippets()
        self._resolve_references(manifest.snippets)
        manifest.pipelines = self._parse_pipelines()
        manifest.queues = self._parse_queues()
        self._resolve_pipeline_total_steps(manifest.pipelines)

        # Aggregate workflow description from pipeline descriptions
        if manifest.pipelines:
            descriptions = [
                p.description for p in manifest.pipelines if p.description
            ]
            if descriptions:
                manifest.description = "; ".join(
                    descriptions[:3]
                )  # Use first 3

        return manifest

    def _git_tracked_files(self) -> set[Path]:
        """Return the set of files tracked by git at HEAD in this module.

        Used to skip untracked files when building raw_url references: a file
        on disk but not committed would generate a URL that 404s.

        Returns an empty set (no filtering) if git info is unavailable.
        Result is cached after the first call.
        """
        if self._tracked_files is not None:
            return self._tracked_files

        if not self.git_info or not self.git_info.repo_root:
            self._tracked_files = set()
            return self._tracked_files

        result = run_git(
            Path(self.git_info.repo_root),
            ["ls-files", str(self.root)],
            timeout=10,
        )
        if result.returncode != 0:
            logger.warning("git ls-files failed: %s", result.stderr.strip())
            self._tracked_files = set()
        else:
            repo_root = Path(self.git_info.repo_root)
            self._tracked_files = {
                (repo_root / line.strip()).resolve()
                for line in result.stdout.splitlines()
                if line.strip()
            }

        return self._tracked_files

    def _parse_snippets(self) -> list[SnippetMetadata]:
        """Parse all snippets (both .md and .py).

        Only includes files tracked by git so that raw_url references are valid.

        Returns:
            List of SnippetMetadata objects
        """
        snippets = []
        tracked = self._git_tracked_files()

        def _process(path: Path):
            # `_name` snippets are hidden from listings, not from the registry
            if path.stem == "__init__" or "__pycache__" in str(path):
                return
            # Skip files not tracked in git — their raw_url would 404
            if tracked and path.resolve() not in tracked:
                logger.warning(
                    "Skipping untracked file (not in git): %s",
                    path.relative_to(self.root),
                )
                return
            name = path.stem
            snippet_obj = self._local_snippets.get(name)
            if snippet_obj is None:
                logger.warning(
                    "%s not loaded in local_snippets, skipping", name
                )
                return
            try:
                snippet = self.extractor.extract(snippet_obj, path)
                snippet.path = str(path.relative_to(self.root))
                snippets.append(snippet)
            except Exception as e:
                logger.warning("Failed to parse %s: %s", path, e)

        for pattern in [
            "**/snippets/**/*.md",
            "**/snippets/**/*.py",
        ]:
            for path in self.root.glob(pattern):
                _process(path)

        return snippets

    def _parse_profiles(self) -> list[ProfileMetadata]:
        """Parse all profiles and profile specs, pairing co-located ones.

        A workflow may ship ``t2t.yaml``, ``t2t.yaml.spec``, or both; the two
        describe the same profile, so they produce one entry. Shipping both is
        the recommended practice, and the spec must be published either way or
        `pype profiles build` has nothing to work from after install.

        Returns:
            List of ProfileMetadata objects
        """
        tracked = self._git_tracked_files()

        def keep(path: Path, label: str) -> bool:
            if "__pycache__" in str(path):
                return False
            if tracked and path.resolve() not in tracked:
                logger.warning(
                    "Skipping untracked %s (not in git): %s",
                    label,
                    path.relative_to(self.root),
                )
                return False
            return True

        # Keyed by the profile path, so a spec lands on the same key as the
        # .yaml it builds (t2t.yaml.spec -> t2t.yaml).
        pairs: dict[Path, dict[str, Path]] = {}
        for pattern in ["**/profiles/**/*.yaml"]:
            for path in self.root.glob(pattern):
                if keep(path, "profile"):
                    pairs.setdefault(path, {})["profile"] = path
        for pattern in [
            "**/profiles/**/*.yaml.spec",
        ]:
            for path in self.root.glob(pattern):
                if keep(path, "profile spec"):
                    pairs.setdefault(path.with_suffix(""), {})["spec"] = path

        profiles = []
        for key, entry in sorted(pairs.items()):
            try:
                profiles.append(
                    self._parse_profile(entry.get("profile"), entry.get("spec"))
                )
            except Exception as e:
                logger.warning("Failed to parse profile %s: %s", key, e)
        return profiles

    def _parse_profile(
        self, path: Optional[Path], spec_path: Optional[Path] = None
    ) -> ProfileMetadata:
        """Parse a profile and/or its spec into a single ProfileMetadata.

        Args:
            path: Path to the profile YAML, or None if only a spec is shipped
            spec_path: Path to the co-located .yaml.spec, or None

        Returns:
            ProfileMetadata object
        """
        # The profile is the metadata source when shipped; a spec-only package
        # falls back to the spec, whose files section names the same keys.
        source = path or spec_path
        name = (
            source.name[: -len(".yaml.spec")]
            if source.name.endswith(".yaml.spec")
            else source.stem
        )
        profile = (
            Profile(str(path), name)
            if path is not None
            else ProfileSpec(str(spec_path), name)
        )
        pi = get_profile_interface(profile)

        provides_vars = pi.provides_vars
        build_arguments: list[str] = []
        if spec_path is not None:
            spec = (
                profile if path is None else ProfileSpec(str(spec_path), name)
            )
            build_arguments = spec.user_arguments()
            # ProfileSpec empties .files during build, so get_profile_interface
            # reports nothing for a spec-only package.
            if not provides_vars:
                provides_vars = list(spec.spec_files.keys())

        # Build distinctive tags for search (registry-specific)
        namespace_types = {p["type"] for p in pi.programs.values() if p["type"]}
        tags = self._extract_profile_tags(
            name, pi.genome_build, pi.programs_load, namespace_types
        )

        urls = self._file_urls(path)
        spec_urls = self._file_urls(spec_path)

        return ProfileMetadata(
            path=str(path.relative_to(self.root)) if path else "",
            name=name,
            description=pi.description,
            genome_build=pi.genome_build,
            provides_vars=provides_vars,
            namespaces=pi.programs,
            tools=pi.tools,
            tags=tags,
            canonical_url=urls["canonical_url"],
            raw_url=urls["raw_url"],
            spec_path=(
                str(spec_path.relative_to(self.root)) if spec_path else ""
            ),
            spec_canonical_url=spec_urls["canonical_url"],
            spec_raw_url=spec_urls["raw_url"],
            build_arguments=build_arguments,
        )

    def _parse_queues(self) -> list[QueueMetadata]:
        """List queue modules (``queues/*.py``); they are code, not parsed."""
        tracked = self._git_tracked_files()
        queues = []
        for path in sorted(self.root.glob("**/queues/*.py")):
            if path.stem == "__init__" or "__pycache__" in str(path):
                continue
            if tracked and path.resolve() not in tracked:
                logger.warning(
                    "Skipping untracked queue (not in git): %s",
                    path.relative_to(self.root),
                )
                continue
            urls = self._file_urls(path)
            queues.append(
                QueueMetadata(
                    path=str(path.relative_to(self.root)),
                    name=path.stem,
                    canonical_url=urls["canonical_url"],
                    raw_url=urls["raw_url"],
                )
            )
        return queues

    def _file_urls(self, path: Optional[Path]) -> dict[str, str]:
        """Return canonical and raw URLs for a file, empty without git info."""
        if path is None or not self.git_info:
            return {"canonical_url": "", "raw_url": ""}
        repo_rel_path = self.git_info.get_path_from_repo_root(path)
        return {
            "canonical_url": self.git_info.canonical_url(repo_rel_path),
            "raw_url": self.git_info.raw_url(repo_rel_path),
        }

    def _extract_profile_tags(
        self,
        name: str,
        genome_build: str,
        programs_load: str,
        namespace_types: set,
    ) -> list[str]:
        """Extract distinctive tags from profile for search/filtering.

        Tags include:
        - genome_build (hg19, hg38, t2t, chm13, etc.)
        - execution environment (docker, singularity, env_module, conda, etc.)
        - mode indicators from name (tumorOnly, tumorNormal, hpc, etc.)
        """
        tags = set()

        # Add genome build
        if genome_build:
            tags.add(genome_build.lower())

        # Add namespace types (execution environments)
        for ns_type in namespace_types:
            if ns_type:
                # Normalize common variants
                ns_type_lower = ns_type.lower()
                tags.add(ns_type_lower)

        # Add programs_load types (may have multiple: "env_module, singularity")
        if programs_load:
            for pl in programs_load.replace(",", " ").split():
                pl = pl.strip().lower()
                if pl:
                    tags.add(pl)

        return sorted(tags)

    def _resolve_references(self, snippets: list[SnippetMetadata]):
        """Enrich each snippet's tools from the profiles that define them.

        A namespace is the tool: the profile resolves it to a concrete image or
        environment (docker@aidenlab/juicer -> ['docker', 'aidenlab/juicer']),
        which is more than the namespace name alone. A snippet whose namespaces
        no profile defines keeps the namespace names it already carries.
        """
        for snippet in snippets:
            tools = []

            for ns in snippet.interface.namespaces:
                for profile in self._profiles.values():
                    if ns in profile.namespaces:
                        prog_info = profile.namespaces[ns]
                        if isinstance(prog_info, dict):
                            # Add type and tool (e.g., ['docker', 'aidenlab/juicer'])
                            ns_type = prog_info.get("type", "")
                            ns_tool = prog_info.get("tool", ns)
                            if ns_type:
                                tools.append(ns_type)
                            tools.append(ns_tool)
                            # Add dependencies (just program names, not resolved)
                            tools.extend(prog_info.get("dependencies", []))
                        break  # Found in one profile, no need to check others

            # Remove duplicates while preserving order
            seen = set()
            unique_tools = []
            for t in tools:
                if t not in seen:
                    seen.add(t)
                    unique_tools.append(t)
            snippet.tools = unique_tools if unique_tools else snippet.tools

    def _parse_pipelines(self) -> list[PipelineMetadata]:
        """Parse all pipeline YAML files using existing Pipeline class.

        Returns:
            List of PipelineMetadata objects
        """
        pipelines = []
        tracked = self._git_tracked_files()
        for pattern in ["**/pipelines/**/*.yaml"]:
            for path in self.root.glob(pattern):
                if "__pycache__" in str(path):
                    continue
                if tracked and path.resolve() not in tracked:
                    logger.warning(
                        "Skipping untracked pipeline (not in git): %s",
                        path.relative_to(self.root),
                    )
                    continue
                try:
                    pipeline = self._parse_pipeline(path)
                    pipelines.append(pipeline)
                except Exception as e:
                    logger.warning("Failed to parse pipeline %s: %s", path, e)
        return pipelines

    def _parse_pipeline(self, path: Path) -> PipelineMetadata:
        """Parse a single pipeline YAML file using existing Pipeline class.

        Supports both old format (items, api 2.0.0) and new format (steps, api 2.1.0).

        Args:
            path: Path to pipeline YAML file

        Returns:
            PipelineMetadata object
        """
        # Use existing Pipeline class for parsing, using local snippets dict
        pipeline = Pipeline(
            str(path),
            path.stem,
            self._local_snippets,
            pype_pipelines=self._local_pipelines,
        )

        # Delegate interface extraction to introspect
        pi = get_pipeline_interface(pipeline)
        description = pi.description
        arguments = pi.arguments  # List[ArgumentInfo]

        # Batches are not part of the CLI interface; read from pipeline.info directly
        batches = (
            list(pipeline.info.get("batches", {}).keys())
            if hasattr(pipeline.info, "get")
            else []
        )

        # Count steps and extract snippet/pipeline references
        step_count = len(pipeline.pipelineitems)
        nested_pipelines = []
        snippets_used = []

        for item in pipeline.pipelineitems:
            item_type = getattr(item, "type", "snippet")
            item_name = getattr(item, "name", "")

            if item_type in ("pipeline", "batch_pipeline"):
                nested_pipelines.append(item_name)
            elif item_type in ("snippet", "batch_snippet"):
                snippets_used.append(item_name)

        # Remove duplicates
        nested_pipelines = list(set(nested_pipelines))
        snippets_used = list(set(snippets_used))

        # Build URLs
        rel_path = str(path.relative_to(self.root))
        canonical_url = ""
        raw_url = ""
        if self.git_info:
            # Use full path to get correct repo-relative path
            repo_rel_path = self.git_info.get_path_from_repo_root(path)
            canonical_url = self.git_info.canonical_url(repo_rel_path)
            raw_url = self.git_info.raw_url(repo_rel_path)

        return PipelineMetadata(
            path=rel_path,
            name=path.stem,
            description=description,
            step_count=step_count,
            total_steps=None,  # Resolved later
            nested_pipelines=nested_pipelines,
            snippets_used=snippets_used,
            arguments=arguments,
            batches=batches,
            canonical_url=canonical_url,
            raw_url=raw_url,
        )

    def _resolve_pipeline_total_steps(self, pipelines: list[PipelineMetadata]):
        """Resolve total_steps for pipelines with nested pipeline references.

        For each pipeline:
        - If no nested_pipelines, total_steps = step_count
        - If nested_pipelines exist, sum their total_steps recursively
        - If a nested pipeline can't be resolved, total_steps remains None
        """
        # Build lookup by name
        by_name = {p.name: p for p in pipelines}

        def resolve(pipeline: PipelineMetadata, visited: set) -> Optional[int]:
            if pipeline.name in visited:
                # Circular reference - can't resolve
                return None
            visited.add(pipeline.name)

            if not pipeline.nested_pipelines:
                return pipeline.step_count

            total = pipeline.step_count
            for nested_name in pipeline.nested_pipelines:
                if nested_name not in by_name:
                    # Can't resolve - nested pipeline not found
                    return None
                nested = by_name[nested_name]
                nested_total = resolve(nested, visited.copy())
                if nested_total is None:
                    return None
                total += nested_total

            return total

        for pipeline in pipelines:
            pipeline.total_steps = resolve(pipeline, set())
