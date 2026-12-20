"""Portage-style registry builder for bio-pype workflows.

This module generates a Portage-style registry structure from source workflow modules,
creating versioned package directories with manifests and metadata files.

The registry structure follows:
    registry_path/
    ├── repo.yaml
    └── sci-genomics/
        ├── somatic/
        │   ├── manifest.yaml
        │   └── somatic-2026.01.01.yaml
        └── gatk4/
            ├── manifest.yaml
            └── gatk4-2026.01.01.yaml

Each workflow module may contain a metadata.yaml at its root:
    description: Human-readable description
    homepage: https://...
    repository: https://...   (the source repository, shown as given)
    icon: https://...         (an image shown next to the workflow name)
    maintainer: Name <email>
    tags: [tag1, tag2]

Classes:
    RegistryBuilder: Main builder class for creating and managing registries
"""

import logging
from pathlib import Path
from typing import Any, Optional

import yaml

logger = logging.getLogger(__name__)

# metadata.yaml keys a published workflow is expected to set (all optional)
METADATA_KEYS = ("description", "homepage", "repository", "maintainer", "tags")

from pype.registry.git_utils import GIT_PROVIDERS
from pype.registry.hashing import compute_file_hash
from pype.registry.snippet_registry import SnippetRegistry


class RegistryBuilder:
    """Generate Portage-style registry from source modules.

    Creates a registry structure with categories, packages, and versioned
    metadata files. Each package tracks multiple versions with full provenance.
    """

    def __init__(self, registry_path: Path):
        self.registry_path = Path(registry_path)
        self.registry_path.mkdir(parents=True, exist_ok=True)

    def generate_repo_yaml(
        self,
        name: str,
        description: str = "",
        maintainer: str = "",
        sync_url: str = "",
        priority: int = 100,
    ) -> Path:
        """Create repo.yaml at registry root.

        Args:
            name: Registry name
            description: Human-readable description
            maintainer: Maintainer name/email
            sync_url: Git URL to sync this registry from
            priority: Priority for conflict resolution when multiple registries
                      provide the same package (higher wins)

        Returns:
            Path to created repo.yaml
        """
        repo_data = {
            "name": name,
            "description": description or f"{name} workflow registry",
            "maintainer": maintainer,
            "sync_url": sync_url,
            "priority": priority,
        }

        repo_file = self.registry_path / "repo.yaml"
        with open(repo_file, "w") as f:
            yaml.dump(repo_data, f, default_flow_style=False, sort_keys=False)

        return repo_file

    def publish(
        self,
        module_path: Path,
        package_dir: Path,
        local_snippets: dict = None,
        local_pipelines: Any = None,
    ) -> Path:
        """Publish a new version of a workflow module to the registry.

        Reads metadata.yaml from the module root (if present), creates a
        versioned YAML file in package_dir, and rebuilds manifest.yaml.

        Args:
            module_path: Path to the source workflow module
            package_dir: Destination directory in the registry
                         (e.g. ~/workflows-registry/sci-genomics/somatic/)
            local_snippets: Snippet dict for resolving snippet references.
            local_pipelines: Pipelines package for resolving dotted
                             dependencies, defaulting to the configured one.

        Returns:
            Path to the package directory
        """
        module_path = Path(module_path)
        package_dir = Path(package_dir)
        package_dir.mkdir(parents=True, exist_ok=True)
        package_name = package_dir.name

        # Read optional metadata.yaml from module root
        meta = {}
        meta_file = module_path / "metadata.yaml"
        if meta_file.exists():
            with open(meta_file) as f:
                meta = yaml.safe_load(f) or {}
        missing = [k for k in METADATA_KEYS if not meta.get(k)]
        if missing:
            logger.warning(
                "%s: %s not set, the registry and hub will show them empty",
                meta_file if meta_file.exists() else f"No {meta_file}",
                ", ".join(missing),
            )

        # Extract workflow info (snippets, pipelines, profiles)
        snippet_registry = SnippetRegistry(
            str(module_path),
            local_snippets=local_snippets,
            local_pipelines=local_pipelines,
        )
        manifest = snippet_registry.generate_manifest(name=package_name)

        # Git info for versioning
        git_info = snippet_registry.git_info
        if not git_info:
            raise ValueError(
                f"Cannot determine version: {module_path} is not in a git repository"
            )

        version = git_info.version_string()
        if not version:
            raise ValueError(
                f"Cannot determine version from git: {git_info.commit_date}"
            )

        version = self._resolve_version_collision(
            package_dir, package_name, version
        )

        self._write_version_yaml(
            package_dir=package_dir,
            package_name=package_name,
            version=version,
            git_info=git_info,
            manifest=manifest,
            module_path=module_path,
            meta=meta,
        )

        self.rebuild_manifest(package_name, package_dir=package_dir)

        return package_dir

    def _resolve_version_collision(
        self, package_dir: Path, package_name: str, version: str
    ) -> str:
        """Return a unique version string, appending -N suffix if needed."""
        base_version = version
        counter = 1
        while True:
            candidate = f"{base_version}-{counter}"
            if not (package_dir / f"{package_name}-{candidate}.yaml").exists():
                return candidate
            counter += 1

    def _write_version_yaml(
        self,
        package_dir: Path,
        package_name: str,
        version: str,
        git_info,
        manifest,
        module_path: Path,
        meta: dict,
    ) -> Path:
        """Write version-specific metadata file."""
        version_file = package_dir / f"{package_name}-{version}.yaml"

        raw_url_base = ""
        if git_info:
            module_rel_path = git_info.get_path_from_repo_root(module_path)
            raw_url_base = git_info.raw_url(module_rel_path + "/")
            if git_info.remote_url and not git_info.known_host:
                logger.warning(
                    "Unknown git host in %s: the published URLs may not "
                    "resolve (known hosts: %s, see GIT_PROVIDERS)",
                    git_info.remote_url,
                    ", ".join(GIT_PROVIDERS),
                )

        profiles_with_hashes = []
        for profile in manifest.profiles:
            profile_dict = profile.to_dict()
            # A profile entry covers up to two files: the profile and the spec
            # that builds it. Either may be absent.
            hashes = {}
            for key, rel_path in (
                ("content", profile.path),
                ("spec", profile.spec_path),
            ):
                if not rel_path:
                    continue
                file_path = module_path / rel_path
                if file_path.exists():
                    hashes[key] = compute_file_hash(file_path)
            if hashes:
                profile_dict["hashes"] = hashes
            profiles_with_hashes.append(profile_dict)

        queues_with_hashes = []
        for queue in manifest.queues:
            queue_dict = queue.to_dict()
            file_path = module_path / queue.path
            if file_path.exists():
                queue_dict["hashes"] = {"content": compute_file_hash(file_path)}
            queues_with_hashes.append(queue_dict)

        version_data = {
            "version": version,
            "source": {
                "repo": (
                    git_info._normalize_remote_url().split("/")[-1]
                    if git_info
                    else ""
                ),
                "commit": git_info.commit if git_info else "",
                "date": git_info.iso_date() if git_info else "",
                "path": (
                    git_info.get_path_from_repo_root(module_path)
                    if git_info
                    else str(module_path)
                ),
                "raw_url_base": raw_url_base,
            },
            "workflow": {
                "name": package_name,
                "description": meta.get(
                    "description", manifest.description or ""
                ),
                "homepage": meta.get("homepage", ""),
                "repository": meta.get("repository", ""),
                "icon": meta.get("icon", ""),
                "maintainer": meta.get("maintainer", ""),
                "tags": meta.get("tags", []),
            },
            "snippets": [s.to_dict() for s in manifest.snippets],
            "pipelines": [p.to_dict() for p in manifest.pipelines],
            "profiles": profiles_with_hashes,
            "queues": queues_with_hashes,
        }

        with open(version_file, "w") as f:
            yaml.dump(
                version_data, f, default_flow_style=False, sort_keys=False
            )

        return version_file

    def _find_package(self, package_name: str) -> Optional[dict]:
        """Find a package directory by name. Structure: {registry}/{category}/{package}/"""
        for category_dir in self.registry_path.iterdir():
            if not category_dir.is_dir() or category_dir.name.startswith("."):
                continue
            package_dir = category_dir / package_name
            if not package_dir.is_dir():
                continue
            manifest_file = package_dir / "manifest.yaml"
            if manifest_file.exists():
                with open(manifest_file) as f:
                    data = yaml.safe_load(f) or {}
            else:
                if not list(package_dir.glob(f"{package_name}-*.yaml")):
                    continue
                data = {}
            return {
                "name": package_name,
                "category": category_dir.name,
                "path": package_dir,
                "manifest": data,
            }
        return None

    def list_packages(self) -> list[dict]:
        """List all packages in the registry."""
        packages = []
        for category_dir in sorted(self.registry_path.iterdir()):
            if not category_dir.is_dir() or category_dir.name.startswith("."):
                continue
            for package_dir in sorted(category_dir.iterdir()):
                if not package_dir.is_dir():
                    continue
                manifest_file = package_dir / "manifest.yaml"
                if not manifest_file.exists():
                    continue
                with open(manifest_file) as f:
                    data = yaml.safe_load(f) or {}
                packages.append(
                    {
                        "name": data.get("name", package_dir.name),
                        "category": data.get("category", category_dir.name),
                        "description": data.get("description", ""),
                        "latest": data.get("latest", ""),
                        "versions": data.get("versions", []),
                        "tags": data.get("tags", []),
                    }
                )
        return packages

    def rebuild_manifest(
        self, package_name: str, package_dir: Path = None
    ) -> Path:
        """Rebuild manifest.yaml from version files on disk.

        Reads description/homepage/repository/icon/maintainer/tags from the latest version YAML
        so manifest.yaml stays in sync without separate input.

        Args:
            package_name: Package name
            package_dir: Package directory. If omitted, searches the registry.

        Returns:
            Path to updated manifest.yaml
        """
        if package_dir is not None:
            package_dir = Path(package_dir)
            try:
                rel = package_dir.relative_to(self.registry_path)
                category = str(rel.parent) if rel.parent != Path(".") else ""
            except ValueError:
                category = ""
        else:
            info = self._find_package(package_name)
            if not info:
                raise ValueError(
                    f"Package '{package_name}' not found in registry"
                )
            package_dir = info["path"]
            category = info["category"]

        # Collect and sort version files
        versions = []
        for vf in package_dir.glob(f"{package_name}-*.yaml"):
            stem = vf.stem
            if stem.startswith(f"{package_name}-"):
                versions.append(stem[len(package_name) + 1 :])

        versions.sort(
            reverse=True,
            key=lambda v: tuple(
                int(x) if x.isdigit() else x
                for part in v.split(".")
                for x in (part.split("-") if "-" in part else [part])
            ),
        )

        if not versions:
            logger.warning("No version files found for %s", package_name)
            return package_dir / "manifest.yaml"

        # Read metadata from the latest version YAML
        latest_file = package_dir / f"{package_name}-{versions[0]}.yaml"
        workflow_meta = {}
        with open(latest_file) as f:
            workflow_meta = (yaml.safe_load(f) or {}).get("workflow", {})

        manifest_data = {
            "name": package_name,
            "category": category,
            "description": workflow_meta.get("description", ""),
            "homepage": workflow_meta.get("homepage", ""),
            "repository": workflow_meta.get("repository", ""),
            "icon": workflow_meta.get("icon", ""),
            "maintainer": workflow_meta.get("maintainer", ""),
            "tags": workflow_meta.get("tags", []),
            "versions": versions,
            "latest": versions[0],
        }

        manifest_file = package_dir / "manifest.yaml"
        with open(manifest_file, "w") as f:
            yaml.dump(
                manifest_data, f, default_flow_style=False, sort_keys=False
            )

        logger.info(
            "Updated manifest for %s: %d version(s), latest: %s",
            package_name,
            len(versions),
            versions[0],
        )

        return manifest_file

    def _find_all_package_dirs(self) -> list[Path]:
        """Find all package directories by scanning for version YAML files."""
        package_dirs = []
        for category_dir in sorted(self.registry_path.iterdir()):
            if not category_dir.is_dir() or category_dir.name.startswith("."):
                continue
            for package_dir in sorted(category_dir.iterdir()):
                if not package_dir.is_dir():
                    continue
                pkg_name = package_dir.name
                if list(package_dir.glob(f"{pkg_name}-*.yaml")):
                    package_dirs.append(package_dir)
        return package_dirs

    def rebuild_all_manifests(self) -> int:
        """Rebuild manifests for all packages in the registry."""
        count = 0
        for pkg_dir in self._find_all_package_dirs():
            try:
                self.rebuild_manifest(pkg_dir.name, package_dir=pkg_dir)
                count += 1
            except Exception as e:
                logger.error("Failed to rebuild %s: %s", pkg_dir.name, e)
        return count
