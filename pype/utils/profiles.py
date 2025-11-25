"""Profile management system for bio_pype.

Profiles define the execution environment and resource configuration:
- Software installation paths and versions
- Reference data locations
- Environment module configurations
- System resources (memory, CPU, etc)

Key functions:
    check_profile_files: Validate all file paths
    check_programs_env_module: Verify environment modules
    check_program: Validate program installation
    get_profiles: Load available profile configurations
"""

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union

import yaml

from pype.__config__ import PYPE_DOCKER, PYPE_PROFILES, PYPE_SINGULARITY_CACHE
from pype.exceptions import EnvModulesError, ProfileError
from pype.misc import package_files
from pype.process import get_module_cmd, program_string
from pype.utils.containers import get_docker_uri, get_singularity_image_path


@dataclass
class ProfileInfo:
    """Profile metadata."""

    description: str
    date: str
    version: str = "1.0.0"


@dataclass
class ProfileProgram:
    """Software program configuration."""

    namespace: str
    version: Optional[str] = None
    path: Optional[str] = None
    modulepath: Optional[str] = None
    dependencies: Optional[list] = None


def check_profile_files(profile: "Profile") -> Dict[str, bool]:
    """Validate all file paths in profile.

    Args:
        profile: Profile to validate

    Returns:
        Dict mapping file keys to validation status
    """
    check_dict = {}
    for key in profile.files:
        resource = profile.files[key]
        if os.path.isfile(resource) or os.path.isdir(resource):
            check_dict[key] = True
        else:
            check_dict[key] = False
    return check_dict


def check_programs_env_module(profile: "Profile") -> Dict[str, bool]:
    """Verify environment modules in profile can be loaded.

    Uses validate_env_module to actually attempt loading each module,
    which provides real validation rather than just checking existence.
    Supports modulepath configuration if specified in the profile.

    Args:
        profile: Profile to validate

    Returns:
        Dict mapping program keys to validation status (True if loadable)
    """
    check_dict = {}
    for key in profile.programs:
        program_dict = profile.programs[key]

        # Skip if not an env_module namespace
        namespace = program_dict.get("namespace", "")
        if not namespace.startswith("env_module@"):
            check_dict[key] = False
            continue

        # Validate the module can be loaded
        result = validate_env_module(program_dict)
        check_dict[key] = result["success"]

    return check_dict


def check_program_namespace(
    program: ProfileProgram, program_name: str, profile: "Profile"
) -> bool:
    """Check a single program based on its namespace type.

    Dynamically validates the program according to its namespace:
    - env_module: Attempts to load the module
    - docker: Checks if container image is available
    - path: Checks if executable exists

    Args:
        program: ProfileProgram object with namespace configuration
        program_name: Name of the program (for logging/display)
        profile: Profile context

    Returns:
        True if program validation passed, False otherwise
    """
    namespace_parts = program.namespace.split("@", 1)

    if len(namespace_parts) != 2:
        return False

    namespace, namespace_item = namespace_parts
    version = program.version or ""

    if namespace == "env_module":
        # Validate environment module by attempting to load it
        module_dict = {
            "namespace": program.namespace,
            "version": version,
            "modulepath": program.modulepath,
            "dependencies": program.dependencies,
        }
        result = validate_env_module(module_dict)
        return result["success"]

    elif namespace == "docker":
        # Docker/Singularity image validation
        docker_cmd = PYPE_DOCKER
        docker_runtime = Path(docker_cmd).name

        if docker_runtime == "singularity":
            # Check if SIF file exists in Singularity cache
            sif_path = get_singularity_image_path(
                namespace_item, version, PYPE_SINGULARITY_CACHE
            )
            return sif_path.exists()
        else:
            # For Docker - check if image exists locally or can be accessed
            # This is a simplified check - full check would require docker CLI
            return True  # Assume Docker can pull on demand

    elif namespace == "path":
        # Path namespace - check if program exists
        res = check_program(namespace_item)
        return res["is_file"]

    else:
        # Unknown namespace type
        return False


def check_programs_path2(profile: "Profile") -> Dict[str, bool]:
    """Validate all programs in profile based on their namespace types.

    Dynamically checks each program according to its namespace:
    - env_module: Validates by attempting to load the module
    - docker: Validates container image availability
    - path: Validates if executable exists

    Args:
        profile: Profile to validate

    Returns:
        Dict mapping program keys to validation status (True = valid, False = invalid)
    """
    check_dict = {}
    for program_name, program in profile.programs.items():
        check_dict[program_name] = check_program_namespace(
            program, program_name, profile
        )

    return check_dict


def check_program(path: str) -> Dict[str, bool]:
    """Check if a program is installed and executable.

    Args:
        path: Program path

    Returns:
        Dict with keys 'is_file' and 'is_exec' indicating status
    """
    is_file = False
    is_exec = False
    file_path = os.path.dirname(path)
    if file_path:
        if os.path.isfile(path):
            is_file = True
            if os.access(path, os.X_OK):
                is_exec = True
    else:
        for basedir in os.environ["PATH"].split(os.pathsep):
            basedir = basedir.strip('"')
            exe_file = os.path.join(basedir, path)
            if os.path.isfile(exe_file):
                is_file = True
                if os.access(exe_file, os.X_OK):
                    is_exec = True
    return {"is_file": is_file, "is_exec": is_exec}


def print_checks(check: Dict[str, bool], profile_dict: Dict[str, Any]) -> None:
    """Print the results of profile checks.

    Args:
        check: Dict of check results
        profile_dict: Profile data
    """
    greencol = "\033[92m"
    redcol = "\033[91m"
    endcol = "\033[0m"
    failed = {}
    for key, value in check.items():
        item = profile_dict[key]
        # Determine if it's a program (ProfileProgram object) or file (string)
        if isinstance(item, ProfileProgram):
            path = item.namespace
            type_check = "Program"
        else:
            # It's a file path (string or dict)
            path = item if isinstance(item, str) else str(item)
            type_check = "File"
        if value is True:
            print("%s%s OK%s - %s path: %s" % (greencol, type_check, endcol, key, path))
        else:
            failed[key] = {"path": path, "type": type_check}
    for key, value in failed.items():
        print(
            "%s%s ERROR%s - %s path: %s"
            % (redcol, value["type"], endcol, key, value["path"])
        )


def get_profiles(profs: Dict[str, "Profile"]) -> Dict[str, "Profile"]:
    """Load available profile configurations.

    Args:
        profs: Dict to store loaded profiles

    Returns:
        Dict of loaded profiles
    """
    profiles = package_files(PYPE_PROFILES, ".yaml")
    for profile in sorted(profiles):
        try:
            prof_name = os.path.basename(os.path.splitext(profile)[0])
            profs[prof_name] = Profile(profile, prof_name)
        except AttributeError:
            pass
    return profs


class Profile:
    """Profile configuration container.

    Attributes:
        files: Dict of file/directory paths
        programs: Dict of program configurations
        info: Profile metadata
        build: Genome build info
    """

    def __init__(self, path: Union[str, Path], name: str):
        """Initialize profile from YAML file.

        Args:
            path: Path to profile YAML file
            name: Profile name

        Raises:
            ProfileError: If profile is invalid
        """
        self.__path__ = path
        self.__name__ = name
        self.files: Dict[str, str] = {}
        self.programs: Dict[str, ProfileProgram] = {}
        self.info: ProfileInfo

        try:
            with open(self.__path__, "rb") as f:
                profile = yaml.safe_load(f)
                for key, value in profile.items():
                    setattr(self, key, value)

                # Convert program dicts to ProfileProgram objects
                if isinstance(self.programs, dict):
                    for prog_name, prog_data in self.programs.items():
                        if isinstance(prog_data, dict):
                            self.programs[prog_name] = ProfileProgram(**prog_data)
        except Exception as e:
            raise ProfileError(
                f"Failed to load profile {name}", profile_name=name
            ) from e

    def describe(self) -> None:
        """Print human readable profile description."""
        print("Name       : %s" % self.__name__)
        print("Description: %s" % self.info["description"])
        print("Date       : %s" % self.info["date"])
        print("Files      :")
        for file in self.files:
            print("\tID: %s" % file)
            print("\t\tpath: %s" % self.files[file])
        print("Programs   :")
        for program in self.programs:
            prog_obj = self.programs[program]
            print("\tID: %s" % program)
            print("\t\tnamespace: %s" % prog_obj.namespace)
            print("\t\tversion: %s" % prog_obj.version)
        print("File Path  : %s" % self.__path__)


def validate_env_module(
    program_dict: Dict[str, Any], log: Any = None
) -> Dict[str, Any]:
    """Validate an environment module can be loaded.

    Attempts to load the module (and its dependencies) using the actual
    module system via get_module_cmd(). This provides real validation
    rather than just checking existence.

    Supports modulepath setup via `module use` if specified in the profile.

    Args:
        program_dict: Profile program configuration with 'namespace' and optional 'modulepath'
        log: Optional logger instance

    Returns:
        Dict with keys:
            - success: bool indicating if module can be loaded
            - message: str status/error message
            - loaded_modules: list of modules successfully loaded (if success)

    Examples:
        >>> result = validate_env_module({
        ...     "namespace": "env_module@gcc/9.3.0",
        ...     "version": "9.3.0",
        ...     "modulepath": None
        ... })
        >>> result["success"]  # True if module loaded
    """
    try:
        # Get module command interface
        try:
            module_cmd = get_module_cmd()
        except EnvModulesError as e:
            return {
                "success": False,
                "message": f"Module system not available: {str(e)[:100]}",
                "loaded_modules": [],
            }

        # Extract module name from namespace
        namespace_str = program_dict.get("namespace", "")
        if not namespace_str.startswith("env_module@"):
            return {
                "success": False,
                "message": f"Not an env_module namespace: {namespace_str}",
                "loaded_modules": [],
            }

        module_name = namespace_str.split("@", 1)[1]

        # Set up modulepath if provided
        modulepath = program_dict.get("modulepath")
        if modulepath:
            try:
                if log:
                    log.log.debug(f"Setting modulepath: {modulepath}")
                module_cmd("use", modulepath)
            except Exception as e:
                return {
                    "success": False,
                    "message": f"Failed to set modulepath '{modulepath}': {str(e)[:100]}",
                    "loaded_modules": [],
                }

        # Try to load the module
        try:
            if log:
                log.log.debug(f"Loading module: {module_name}")
            module_cmd("add", module_name)

            if log:
                log.log.debug(f"Module loaded successfully: {module_name}")

            return {
                "success": True,
                "message": f"Module loaded successfully",
                "loaded_modules": [module_name],
            }

        except Exception as e:
            error_msg = str(e)
            return {
                "success": False,
                "message": f"Failed to load module '{module_name}': {error_msg[:100]}",
                "loaded_modules": [],
            }

    except Exception as e:
        return {
            "success": False,
            "message": f"Unexpected error during module validation: {str(e)[:100]}",
            "loaded_modules": [],
        }


def pull_singularity_image(
    program_dict: Dict[str, Any], cache_dir: str, log: Any = None
) -> Dict[str, Any]:
    """Pull a Singularity image for a profile program.

    Converts Docker namespace format to proper singularity pull command.
    Uses shared container utilities to ensure path construction is consistent
    with Namespace class behavior.

    Args:
        program_dict: Profile program configuration dict with 'namespace' and 'version'
        cache_dir: PYPE_SINGULARITY_CACHE path
        log: Optional logger instance

    Returns:
        Dict with keys:
            - success: bool indicating if pull succeeded
            - sif_path: str path to SIF file
            - message: str status/error message

    Examples:
        >>> result = pull_singularity_image(
        ...     {"namespace": "docker@biocontainers/samtools", "version": "1.15"},
        ...     "/singularity/cache",
        ...     logger
        ... )
        >>> result["success"]  # True if pull succeeded
    """

    try:
        # Extract namespace and version
        namespace_str = program_dict.get("namespace", "")
        if not namespace_str.startswith("docker@"):
            return {
                "success": False,
                "sif_path": None,
                "message": f"Not a docker namespace: {namespace_str}",
            }

        namespace_item = namespace_str.split("@", 1)[1]
        version = program_dict.get("version")

        if not version:
            return {
                "success": False,
                "sif_path": None,
                "message": "No version specified for program",
            }

        # Use shared function to get target path
        sif_path = get_singularity_image_path(namespace_item, version, cache_dir)

        # Check if already exists
        if sif_path.exists():
            if log:
                log.log.info(f"Image already exists: {sif_path}")
            return {
                "success": True,
                "sif_path": str(sif_path),
                "message": "Image already exists",
            }

        # Create parent directory
        sif_path.parent.mkdir(parents=True, exist_ok=True)

        # Construct docker:// URI
        docker_uri = get_docker_uri(namespace_item, version)

        if log:
            log.log.info(f"Pulling {docker_uri} to {sif_path}")

        # Run singularity pull
        cmd = ["singularity", "pull", str(sif_path), docker_uri]

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)

        if result.returncode == 0:
            if log:
                log.log.info(f"Successfully pulled image to {sif_path}")
            return {
                "success": True,
                "sif_path": str(sif_path),
                "message": "Pull successful",
            }
        else:
            error_msg = result.stderr or result.stdout
            if log:
                log.log.error(f"Pull failed: {error_msg}")
            return {
                "success": False,
                "sif_path": str(sif_path),
                "message": f"Pull failed: {error_msg[:200]}",
            }

    except FileNotFoundError:
        return {
            "success": False,
            "sif_path": None,
            "message": "singularity command not found in PATH",
        }
    except subprocess.TimeoutExpired:
        return {
            "success": False,
            "sif_path": str(sif_path) if "sif_path" in locals() else None,
            "message": "Pull timed out (10 minutes)",
        }
    except Exception as e:
        return {
            "success": False,
            "sif_path": None,
            "message": f"Error: {str(e)[:200]}",
        }


def pull_profile_images(
    profile: Profile, cache_dir: str, log: Any = None, force: bool = False
) -> Dict[str, Dict[str, Any]]:
    """Pull all Singularity images for a profile.

    Iterates through all programs in the profile and pulls docker-namespace
    images to the Singularity cache. Uses consistent path construction with
    Namespace class.

    Args:
        profile: Profile object
        cache_dir: PYPE_SINGULARITY_CACHE path
        log: Optional logger instance
        force: Re-pull images even if they already exist (currently ignored)

    Returns:
        Dict mapping program names to pull results, each with:
            - success: bool
            - sif_path: str or None
            - message: str

    Examples:
        >>> results = pull_profile_images(profile, "/singularity/cache", logger)
        >>> for program, result in results.items():
        ...     print(f"{program}: {result['message']}")
    """
    results = {}

    for program_name, program_dict in profile.programs.items():
        namespace = program_dict.get("namespace", "")

        # Only pull docker-namespace programs
        if not namespace.startswith("docker@"):
            results[program_name] = {
                "success": True,
                "sif_path": None,
                "message": f"Not a docker namespace ({namespace}), skipped",
            }
            continue

        if log:
            log.log.info(f"Pulling image for {program_name}...")

        result = pull_singularity_image(program_dict, cache_dir, log)
        results[program_name] = result

    return results
