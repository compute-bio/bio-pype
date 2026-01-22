"""Package activation - configures bio-pype to use registry packages.

This module handles activating installed packages by updating the bio-pype
configuration to point PYPE_MODULES to the correct package directories.
"""

from pathlib import Path
from typing import Optional

from pype import __config__
from pype.registry.database import PackageDatabase
from pype.registry.hashing import ensure_dir, safe_symlink
from pype.registry.manager import RegistryManager


class PackageActivator:
    """Activates packages for use with bio-pype."""

    def __init__(
        self, cache_dir: Path = None, registry_manager: RegistryManager = None
    ):
        """Initialize activator.

        Args:
            cache_dir: Cache directory (defaults to PYPE_HOME/cache/.registry_cache)
            registry_manager: Registry manager instance
        """
        if cache_dir is None:
            cache_dir = Path(__config__.PYPE_HOME) / "cache" / ".registry_cache"
        self.cache_dir = Path(cache_dir)
        self.installed_dir = self.cache_dir / "installed"

        if registry_manager is None:
            # Create a default registry manager if not provided
            registry_url = __config__.PYPE_REGISTRY
            registry_manager = RegistryManager(registry_url, cache_dir)

        self.db = registry_manager.db
        self.registry = registry_manager

    def activate(self, package_name: Optional[str] = None) -> bool:
        """Activate package(s) for use.

        Updates ~/.bio_pype/config to point PYPE_MODULES to activated package.

        Args:
            package_name: Package to activate (all if None)

        Returns:
            True if successful
        """
        if package_name:
            # Activate specific package - point to version directory
            pkg = self.db.get_package(package_name)
            if not pkg:
                print(f"Error: Package not installed: {package_name}")
                return False

            category = pkg["category"]
            version = pkg["version"]
            # Point to the versioned directory that contains snippets/, pipelines/, etc.
            pkg_path = self.installed_dir / category / package_name / version

            if not pkg_path.exists():
                print(f"Error: Package path not found: {pkg_path}")
                return False

            return self._update_config(pkg_path, package_name)
        else:
            # Activate all installed packages - create a merged structure
            return self._activate_all_packages()

    def _activate_all_packages(self) -> bool:
        """Activate all installed packages by merging them.

        Creates a merged directory structure with symlinks to all packages.
        """
        merged_dir = self.cache_dir / "merged"
        merged_dir.mkdir(exist_ok=True)

        # Create directories for snippets, pipelines, profiles
        for subdir in ["snippets", "pipelines", "profiles"]:
            (merged_dir / subdir).mkdir(exist_ok=True)

        # Get all installed packages
        packages = self.db.get_installed_packages()
        if not packages:
            print("Error: No packages installed")
            return False

        # Symlink each package's files into merged structure
        total_linked = 0
        for pkg in packages:
            category = pkg["category"]
            pkg_name = pkg["name"]
            version = pkg["version"]

            pkg_path = self.installed_dir / category / pkg_name / version

            if not pkg_path.exists():
                print(f"Warning: Package path not found: {pkg_path}")
                continue

            # Link snippets
            snippets_dir = pkg_path / "snippets"
            if snippets_dir.exists():
                for snippet_file in snippets_dir.iterdir():
                    link_path = merged_dir / "snippets" / snippet_file.name
                    if not link_path.exists():
                        try:
                            link_path.symlink_to(snippet_file)
                            total_linked += 1
                        except Exception as e:
                            print(f"Warning: Failed to link {snippet_file.name}: {e}")

            # Link pipelines
            pipelines_dir = pkg_path / "pipelines"
            if pipelines_dir.exists():
                for pipeline_file in pipelines_dir.iterdir():
                    link_path = merged_dir / "pipelines" / pipeline_file.name
                    if not link_path.exists():
                        try:
                            link_path.symlink_to(pipeline_file)
                            total_linked += 1
                        except Exception as e:
                            print(f"Warning: Failed to link {pipeline_file.name}: {e}")

            # Link profiles
            profiles_dir = pkg_path / "profiles"
            if profiles_dir.exists():
                for profile_file in profiles_dir.iterdir():
                    link_path = merged_dir / "profiles" / profile_file.name
                    if not link_path.exists():
                        try:
                            link_path.symlink_to(profile_file)
                            total_linked += 1
                        except Exception as e:
                            print(f"Warning: Failed to link {profile_file.name}: {e}")

        print(f"\n✓ Created merged structure with {total_linked} symlinks")
        return self._update_config(merged_dir, f"all packages ({len(packages)} total)")

    def _update_config(self, modules_path: Path, description: str) -> bool:
        """Update bio-pype config to point to modules.

        Args:
            modules_path: Path to set as PYPE_MODULES
            description: Description for logging

        Returns:
            True if successful
        """
        config_file = Path(__config__.PYPE_HOME) / "config"

        try:
            # Ensure config directory exists
            config_file.parent.mkdir(parents=True, exist_ok=True)

            # Read existing config
            lines = []
            if config_file.exists():
                lines = config_file.read_text().splitlines()

            # Update or add PYPE_MODULES
            updated = False
            for i, line in enumerate(lines):
                if line.startswith("PYPE_MODULES="):
                    lines[i] = f"PYPE_MODULES={modules_path}"
                    updated = True
                    break

            if not updated:
                lines.append(f"PYPE_MODULES={modules_path}")

            # Write config
            config_file.write_text("\n".join(lines) + "\n")

            print(f"✓ Activated: {description}")
            print(f"✓ Updated: {config_file}")
            print(f"  PYPE_MODULES={modules_path}")
            print("\nYou can now use:")
            print("  pype profiles info -a")
            print("  pype pipelines <name> --help")
            print("  pype snippets <name> --help")

            return True

        except Exception as e:
            print(f"Error: Failed to update config: {e}")
            return False
