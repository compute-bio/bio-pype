"""Profile management system for bio_pype.

Profiles define the execution environment and resource configuration:
- Software installation paths and versions
- Reference data locations
- Environment module configurations
- System resources (memory, CPU, etc)

Key functions:
    check_profile_files: Validate all file paths
    get_profiles: Load available profile configurations
"""

import os
import subprocess
import tempfile
from dataclasses import dataclass, is_dataclass
from dataclasses import fields as dc_fields
from pathlib import Path
from typing import Any, Optional, Union

import yaml

from pype.__config__ import (
    PYPE_CONDA,
    PYPE_PROFILES,
    PYPE_PULL_TIMEOUT,
    PYPE_SINGULARITY_CACHE,
)
from pype.exceptions import ProfileError
from pype.misc import package_files
from pype.process import Command, DockerConfig, Namespace
from pype.utils.containers import (
    get_docker_uri,
    get_singularity_image_path,
    parse_container_reference,
)
from pype.utils.templates import template_variables


@dataclass
class ProfileInfo:
    """Profile metadata."""

    description: str
    date: str
    version: str = "1.0.0"


@dataclass
class ProfileProgram:
    """Software program configuration for profile execution.

    Represents a program entry in a profile YAML with all necessary configuration
    for namespace setup and execution via the Command class.

    Attributes:
        namespace: Namespace format string 'type@item' where type is one of:
            - 'docker': Docker/Singularity image (format: docker@image_name)
            - 'env_module': HPC environment module (format: env_module@module_name)
            - 'conda': Conda environment (format: conda@env_name)
            - 'path': Direct filesystem path (format: path@/absolute/path)
        version: Program version tag or identifier
        path: Alternative path to executable or conda environment location
            - For conda: custom environment location (uses conda run -p)
            - For others: rarely used with namespace
        modulepath: Custom module search path for env_module type
        dependencies: List of dependent program names that must be loaded first
        extra_args: Extra command-line arguments for container runtimes
            (e.g., '--nv' for Singularity GPU support, '--gpus all' for Docker)
        environment: Conda environment specification dict (conda namespaces only)
            Format matches conda environment.yaml structure:
            {
                'channels': ['conda-forge', 'bioconda', ...],
                'dependencies': ['python>=3.8', 'samtools', ...]
            }
            Note: 'name' field is automatically added from namespace.str
    """

    namespace: str
    program_name: str = (
        ""  # profile dict key — unique identifier across programs in a profile
    )
    version: Optional[str] = None
    path: Optional[str] = None
    modulepath: Optional[str] = None
    dependencies: Optional[list] = None
    extra_args: Optional[str] = None
    environment: Optional[dict] = None


def check_profile_files(
    profile: "Profile", log: Any = None
) -> dict[str, dict[str, Any]]:
    """Validate all file paths in profile.

    Existence is asked of the storage backend, not of the filesystem: under a
    cloud backend a reference file built during `pype profiles build` lives in
    a snapshot and never lands on local disk, so an `os.path` check reports it
    missing however well the build went.  `DirectStorageBackend` answers with
    the same semantics this used to implement inline, so nothing changes for
    the default mode.

    Args:
        profile: Profile to validate
        log: Logger used to construct the storage backend.  Without one the
            check falls back to the filesystem, which is correct only in
            direct mode.

    Returns:
        Dict mapping file keys to validation result dicts with keys:
        - success: bool indicating if file exists
        - message: str with file path or error message
    """
    resources = {key: profile.files[key] for key in profile.files}
    if log is None:
        found = {
            path: os.path.isfile(path) or os.path.isdir(path)
            for path in resources.values()
        }
    else:
        from pype.utils.overlay import _resolve_backend

        sizes = _resolve_backend(log).check_outputs(list(resources.values()))
        found = {path: size is not None for path, size in sizes.items()}
    return {
        key: {"success": found.get(path, False), "message": path}
        for key, path in resources.items()
    }


def program_artifact_dirs(profile: "Profile") -> list[str]:
    """Directories a profile build writes program artifacts into.

    The singularity image cache plus the parent directory of every conda
    environment the profile declares.  A cloud backend puts these under its
    build overlay so the artifacts are captured into snapshots rather than
    left on the instance's own disk; direct and overlay modes ignore them.

    Listing only the singularity cache is what left conda environments on the
    root filesystem: their snapshots matched no build path, so they were never
    restored and micromamba rebuilt every environment on each build.
    """
    dirs: list[str] = []
    if PYPE_SINGULARITY_CACHE:
        dirs.append(PYPE_SINGULARITY_CACHE)
    for program in profile.programs.values():
        namespace = getattr(program, "namespace", "") or ""
        path = getattr(program, "path", None)
        if namespace.split("@", 1)[0] == "conda" and path:
            dirs.append(path)
    seen: set = set()
    return [d for d in dirs if not (d in seen or seen.add(d))]


def validate_program(
    program: ProfileProgram, profile: "Profile", log: Any = None
) -> tuple[bool, str]:
    """Validate a program by executing it with the 'echo' command.

    Uses Command class which handles all namespace setup and validation:
    - env_module: loads the modules and their dependencies
    - docker: sets up container access
    - path: validates executable location and availability

    This is a real validation that catches actual runtime issues, not just
    YAML structure validation.

    Args:
        program: ProfileProgram to validate
        profile: Profile context
        log: Optional logger instance for validation

    Returns:
        Tuple of (success: bool, message: str)
    """
    namespace_str = f"{program.namespace}/{program.version}"
    with tempfile.NamedTemporaryFile(mode="w+", delete=False) as stderr_file:
        stderr_path = stderr_file.name

    original_stderr = os.dup(2)
    stderr_output = None
    error_status = True
    with open(stderr_path, "wt") as fd:
        os.dup2(fd.fileno(), 2)

    cmd = None
    try:
        # Create command with minimal 'echo' script
        # The namespace setup/validation happens when run() is called
        cmd = Command(
            cmd="echo validation", name="validate", log=log, profile=profile
        )
        cmd.add_namespace(program)
        cmd.run(capture_stderr=True)
        cmd.proc.wait()
        return_code = cmd.proc.returncode

        with open(stderr_path, "rt") as f:
            stderr_output = f.read()

        if return_code != 0 and log:
            log.log.error(f"[validate_program exited with] {return_code}")
            return (
                False,
                f"{namespace_str} failed with return code {return_code}",
            )
        if stderr_output:
            error_lines = []
            for line in stderr_output.split("\n"):
                line = line.strip()
                if line and (
                    "ERROR" in line
                    or "Unable to locate" in line
                    or "command not found" in line
                    or "No such file" in line
                ):
                    if log:
                        log.log.error(line)
                    error_lines.append(line)

            if error_lines:
                error_msg = "\n".join(error_lines)
                return (False, f"{namespace_str}: {error_msg}")

        error_status = False
        return (True, f"{namespace_str}: Program validated successfully")

    except Exception as e:
        error_msg = str(e)
        if log:
            log.log.error(f"Exception during validation: {error_msg}")
        return (False, f"{namespace_str}: {error_msg}")
    finally:
        if cmd is not None:
            try:
                cmd.backend.cleanup()
            except Exception as e:
                if log:
                    log.log.warning(f"validate_program cleanup failed: {e}")
        os.dup2(original_stderr, 2)
        os.close(original_stderr)
        os.unlink(stderr_path)
        if error_status:
            log.log.error(f"{namespace_str} failed with error: {stderr_output}")


def validate_all_programs(
    profile: "Profile", log: Any = None
) -> dict[str, dict[str, Any]]:
    """Validate all programs in profile.

    Uses Command class to validate each program's namespace setup and availability:
    - env_module: Validates by attempting to load the module
    - docker: Validates container image availability
    - path: Validates if executable exists

    Args:
        profile: Profile to validate
        log: Optional logger instance for validation

    Returns:
        Dict mapping program keys to validation result dicts with keys:
        - success: bool indicating if program is valid
        - message: str with error message if validation failed
    """
    check_dict = {}
    for program_name, program in profile.programs.items():
        success, message = validate_program(program, profile, log)
        check_dict[program_name] = {"success": success, "message": message}

    return check_dict


def print_checks(check: dict[str, Any], profile_dict: dict[str, Any]) -> None:
    """Print the results of profile checks.

    Args:
        check: Dict of check results with {success: bool, message: str}
        profile_dict: Profile data
    """
    greencol = "\033[92m"
    redcol = "\033[91m"
    endcol = "\033[0m"

    for key, value in check.items():
        item = profile_dict[key]
        # Determine if it's a program (ProfileProgram object) or file (string)
        if isinstance(item, ProfileProgram):
            type_check = "Program"
            type_str = "namespace"
        else:
            # It's a file path (string or dict)
            type_check = "File"
            type_str = "path"

        # Get status and message from value dict
        is_success = (
            value.get("success", value) if isinstance(value, dict) else value
        )
        message = (
            value.get("message", "") if isinstance(value, dict) else str(value)
        )

        if is_success is True:
            print(
                f"{greencol}{type_check} OK{endcol} - {key} {type_str}: {message}"
            )
        else:
            print(
                f"{redcol}{type_check} ERROR{endcol} - {key} {type_str}: {message}"
            )


def _arg_template_variables(value: Any) -> set:
    """Collect %(key)s refs from a build arg, walking into composite_arg values.

    Handles plain strings, lists of values and the extended dict form
    ({type: composite_arg, value: {snippet_name, result_key, result_arguments}}),
    recursing into result_arguments so nested composites are covered too.
    """
    refs: set = set()
    if isinstance(value, str):
        refs.update(template_variables(value))
    elif isinstance(value, list):
        for v in value:
            refs |= _arg_template_variables(v)
    elif isinstance(value, dict):
        inner = value.get("value", value)
        if isinstance(inner, dict) and "result_arguments" in inner:
            for v in inner["result_arguments"].values():
                refs |= _arg_template_variables(v)
        elif not isinstance(inner, dict):
            refs |= _arg_template_variables(inner)
    return refs


def get_profiles_specs(
    profs_specs: dict[str, "ProfileSpec"],
) -> dict[str, "ProfileSpec"]:
    """Load available profile specifications.

    Args:
        profs_specs: Dict to store loaded profiles

    Returns:
        Dict of loaded profiles specs
    """
    profiles_specs = package_files(PYPE_PROFILES, ".yaml.spec")
    for profile_spec in sorted(profiles_specs):
        try:
            basename = os.path.basename(profile_spec)
            prof_name = (
                basename[: -len(".yaml.spec")]
                if basename.endswith(".yaml.spec")
                else os.path.splitext(basename)[0]
            )
            profs_specs[prof_name] = ProfileSpec(profile_spec, prof_name)
        except AttributeError:
            pass
    return profs_specs


def get_profiles(profs: dict[str, "Profile"]) -> dict[str, "Profile"]:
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
        self.files: dict[str, str] = {}
        self.variables: dict[str, str] = {}
        self.programs: dict[str, ProfileProgram] = {}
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
                            self.programs[prog_name] = ProfileProgram(
                                program_name=prog_name,
                                **{
                                    k: v
                                    for k, v in prog_data.items()
                                    if k not in ("name", "program_name")
                                },
                            )

                # 'name' is reserved — it is injected automatically as profile_name
                for section, label in (
                    (self.files, "files"),
                    (self.variables, "variables"),
                ):
                    if "name" in section:
                        raise ProfileError(
                            f"Profile '{name}' uses reserved key 'name' in {label}. "
                            f"'profile_name' is automatically set to the profile name; "
                            f"remove or rename the '{label}.name' entry.",
                            profile_name=name,
                        )

                # files and variables must not share keys — both map to profile_<key>
                duplicates = self.files.keys() & self.variables.keys()
                if duplicates:
                    raise ProfileError(
                        f"Profile '{name}' has keys defined in both files and variables: "
                        f"{sorted(duplicates)}. Each key must appear in only one section.",
                        profile_name=name,
                    )
        except Exception as e:
            raise ProfileError(
                f"Failed to load profile {name}", profile_name=name
            ) from e

    def to_dict(self) -> dict[str, str]:
        """Return a flat dict of all profile values for use in snippet templates.

        Keys follow the profile_<key> convention used in SnippetMd templates.
        Both files and variables use the same prefix; the distinction is in the
        YAML structure, not in the template namespace.
        """
        d: dict[str, str] = {"profile_name": self.__name__}
        d.update({"profile_%s" % k: v for k, v in self.files.items()})
        d.update({"profile_%s" % k: v for k, v in self.variables.items()})
        try:
            d["profile_genome_build"] = self.genome_build
        except AttributeError:
            pass
        return d

    def describe(self) -> None:
        """Print human readable profile description."""
        print("Name       : %s" % self.__name__)
        print("Description: %s" % self.info["description"])
        print("Date       : %s" % self.info["date"])
        print("Files      :")
        for profile_file in self.files:
            print("\tID: %s" % profile_file)
            print("\t\tpath: %s" % self.files[profile_file])
        print("Variables  :")
        for profile_variable in self.variables:
            print("\tID: %s" % profile_variable)
            print("\t\tvalue: %s" % self.variables[profile_variable])
        print("Programs   :")
        for program in self.programs:
            prog_obj = self.programs[program]
            print("\tID: %s" % program)
            print("\t\tnamespace: %s" % prog_obj.namespace)
            print("\t\tversion: %s" % prog_obj.version)
        print("File Path  : %s" % self.__path__)


class ProfileSpec(Profile):
    """Profile specifications container.

    Parses .yaml.spec files and drives the `pype profile build` workflow:
    1. Pull containers/conda envs (programs section, same as Profile)
    2. Build reference files by executing snippets in topological dependency order

    Every entry in the files section is a build spec dict (snippet, depends_on,
    source, target fields). Plain path strings do not belong in spec files.
    After building, write_profile() produces the equivalent .yaml profile.

    Attributes:
        spec_files: Raw files dict from YAML (all values are build spec dicts)
        files: Always empty during build (populated by write_profile from built_files)
        programs: Dict of program configurations (same as Profile)
        info: Profile metadata; info.arguments provides optional CLI arg descriptions
    """

    def __init__(self, path: Union[str, Path], name: str):
        super().__init__(path, name)
        # All files entries in a spec are build specs (dicts), never plain paths
        self.spec_files: dict[str, Any] = self.files
        self.files = {}

    def _build_entries(self) -> dict[str, Any]:
        """Return all spec file entries (every entry is a build spec)."""
        return self.spec_files

    def user_arguments(self) -> list[str]:
        """Discover user-provided CLI argument names by scanning %(key)s refs.

        Scans build.args values and variables values for %(key)s patterns, then
        subtracts auto-populated keys (source_urls, target.results_key values,
        variables keys) to find what the user must supply on the CLI.

        info.arguments is optional and only provides descriptions — it does NOT
        define what arguments exist (analogous to pipeline info.arguments).
        """
        all_refs: set = set()
        auto_keys: set = {"source_urls"}
        for file_key, entry in self.spec_files.items():
            if not isinstance(entry, dict):
                continue
            auto_keys.add(file_key)
            for val in entry.get("build", {}).get("args", {}).values():
                all_refs.update(_arg_template_variables(val))

        # Variable values may also reference user args (e.g. %(ref_dir)s/annotation)
        for val in getattr(self, "variables", {}).values():
            if isinstance(val, str):
                all_refs.update(template_variables(val))

        # info.template_paths template strings may reference user args (same as run.py)
        info_template_paths = {}
        if isinstance(getattr(self, "info", None), dict):
            info_template_paths = self.info.get("template_paths", {}) or {}
        for path_spec in info_template_paths.values():
            template_str = (
                path_spec.get("template", "")
                if isinstance(path_spec, dict)
                else ""
            )
            if isinstance(template_str, str):
                all_refs.update(template_variables(template_str))

        # Programs path/modulepath may also reference user args (e.g. %(modulepath)s)
        for prog in getattr(self, "programs", {}).values():
            for val in (
                getattr(prog, "path", None),
                getattr(prog, "modulepath", None),
            ):
                if isinstance(val, str):
                    all_refs.update(template_variables(val))

        # A variable that references itself only forwards a CLI arg: still an input
        defined_vars = {
            k
            for k, v in getattr(self, "variables", {}).items()
            if not (isinstance(v, str) and k in template_variables(v))
        }
        spec_defined = (
            auto_keys
            | defined_vars
            | set(info_template_paths.keys())
        )
        return sorted(all_refs - spec_defined)

    def build_order(self) -> list[str]:
        """Return build entry keys sorted in topological dependency order."""
        # lazy import: pipeline.py → modules/snippets → modules/profiles → utils/profiles (circular)
        from pype.utils.pipeline import topological_sort

        return topological_sort(self._build_entries())

    def output_profile_path(self) -> str:
        """Return co-located .yaml path (strips .spec suffix from .yaml.spec)."""
        return str(self.__path__)[:-5]

    def write_profile(
        self,
        built_files: dict[str, str],
        template_vars: Optional[dict[str, str]] = None,
    ) -> str:
        """Write the output .yaml profile combining static and built file paths.

        Applies %(key)s substitution (using template_vars) to all string-valued
        fields before writing: static file paths, variables, and programs path /
        modulepath fields. Built file paths are already resolved and are written
        as-is. Strips info.arguments (build-phase only). Converts ProfileProgram
        dataclasses back to plain dicts, omitting None fields.

        Args:
            built_files: Mapping of file key → resolved absolute path from build steps.
            template_vars: Template variables for %(key)s substitution (CLI args +
                           spec variables + accumulated built paths).

        Returns:
            Path to the written .yaml file.
        """
        tv = template_vars or {}

        def _sub(value: Any) -> Any:
            if isinstance(value, str):
                try:
                    return value % tv
                except (KeyError, TypeError):
                    return value
            return value

        info = (
            dict(self.info)
            if isinstance(getattr(self, "info", None), dict)
            else {}
        )
        info.pop("arguments", None)

        profile_data: dict[str, Any] = {"info": info}
        if hasattr(self, "genome_build"):
            profile_data["genome_build"] = self.genome_build

        profile_data["files"] = built_files
        if getattr(self, "variables", {}):
            profile_data["variables"] = {
                k: _sub(v) for k, v in self.variables.items()
            }

        if getattr(self, "programs", {}):
            progs: dict[str, Any] = {}
            for k, v in self.programs.items():
                if is_dataclass(v):
                    prog_dict = {
                        f.name: getattr(v, f.name)
                        for f in dc_fields(v)
                        if getattr(v, f.name) is not None
                        and f.name != "program_name"
                    }
                    # path and modulepath may contain %(var)s placeholders
                    for field in ("path", "modulepath"):
                        if field in prog_dict:
                            prog_dict[field] = _sub(prog_dict[field])
                    progs[k] = prog_dict
                else:
                    progs[k] = v
            profile_data["programs"] = progs

        out_path = self.output_profile_path()
        with open(out_path, "w") as fh:
            yaml.dump(
                profile_data, fh, default_flow_style=False, sort_keys=False
            )
        return out_path


def pull_singularity_image(
    namespace: Namespace,
    docker: DockerConfig,
    tmp: str = "/tmp",
    log: Any = None,
) -> dict[str, Any]:
    """Pull a Singularity image for a docker-namespace program.

    Converts Docker namespace format to proper singularity pull command using
    the docker:// URI scheme. Only processes docker-type namespaces; other types
    return success with no action.

    Uses shared container utilities to ensure path construction is consistent
    with Namespace class behavior.

    Args:
        namespace: Namespace object containing parsed program configuration
            - namespace.type: Must be 'docker' to trigger pull
            - namespace.str: Docker image name (e.g., 'biocontainers/samtools')
            - namespace.version: Image version tag
        docker: DockerConfig object containing:
            - exec_path: Path to singularity executable
            - runtime: Runtime type (should be 'singularity')
            - cache_dir: Path to PYPE_SINGULARITY_CACHE
        log: Optional logger instance for info/error messages

    Returns:
        Dict with keys:
            - success: bool indicating if pull succeeded or was skipped
            - sif_path: str path to SIF file, or None if not a docker namespace
            - message: str status/error message

    Examples:
        >>> # Create namespace from program dict
        >>> ns = Namespace(
        ...     {"namespace": "docker@biocontainers/samtools", "version": "1.15"},
        ...     logger,
        ...     profile
        ... )
        >>> docker_config = DockerConfig(
        ...     exec_path=Path("singularity"),
        ...     runtime="singularity",
        ...     cache_dir=Path("/singularity/cache")
        ... )
        >>> result = pull_singularity_image(ns, docker_config, logger)
        >>> result["success"]  # True if pull succeeded
    """

    try:
        # Extract namespace and version
        if namespace.type != "docker":
            return {
                "success": False,
                "sif_path": None,
                "message": f"Not a docker namespace: {namespace.namespace}",
            }

        namespace_item = namespace.str
        version = namespace.version

        if not version:
            return {
                "success": False,
                "sif_path": None,
                "message": "No version specified for program",
            }

        # Use shared function to get target path
        sif_path = get_singularity_image_path(
            namespace_item, version, docker.cache_dir
        )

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
        cmd = [docker.exec_path, "pull", str(sif_path), docker_uri]
        if not os.environ.get("SINGULARITY_TMPDIR"):
            os.environ["SINGULARITY_TMPDIR"] = tmp

        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=PYPE_PULL_TIMEOUT
        )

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
            "message": f"Pull timed out ({PYPE_PULL_TIMEOUT}s)",
        }
    except Exception as e:
        return {
            "success": False,
            "sif_path": None,
            "message": f"Error: {str(e)[:200]}",
        }


def pull_docker_image(
    namespace: Namespace, docker: DockerConfig, log: Any = None
) -> dict[str, Any]:
    """Pull a Docker image for a docker-namespace program.

    Pulls Docker images directly using the docker or podman runtime. Only processes
    docker-type namespaces; other types return success with no action.

    Args:
        namespace: Namespace object containing parsed program configuration
            - namespace.type: Must be 'docker' to trigger pull
            - namespace.str: Docker image name (e.g., 'biocontainers/samtools')
            - namespace.version: Image version tag
        docker: DockerConfig object containing:
            - exec_path: Path to docker/podman executable
            - runtime: Runtime type (should be 'docker' or 'podman')
            - cache_dir: Not used for docker pull (included for API consistency)
        log: Optional logger instance for info/error messages

    Returns:
        Dict with keys:
            - success: bool indicating if pull succeeded or was skipped
            - image_name: str full image name with tag, or None if not a docker namespace
            - message: str status message or error details

    Examples:
        >>> # Create namespace from program dict
        >>> ns = Namespace(
        ...     {"namespace": "docker@biocontainers/samtools", "version": "1.15"},
        ...     logger,
        ...     profile
        ... )
        >>> docker_config = DockerConfig(
        ...     exec_path=Path("docker"),
        ...     runtime="docker",
        ...     cache_dir=None
        ... )
        >>> result = pull_docker_image(ns, docker_config, logger)
        >>> result["success"]  # True if pull succeeded
    """
    try:
        # Extract namespace and version
        if namespace.type != "docker":
            return {
                "success": False,
                "image_name": None,
                "message": f"Not a docker namespace: {namespace.namespace}",
            }

        namespace_item = namespace.str
        version = namespace.version

        if not version:
            return {
                "success": False,
                "image_name": None,
                "message": "No version specified for program",
            }

        # Construct image name with registry
        registry, image_path = parse_container_reference(namespace_item)
        image_name = f"{registry}/{image_path}:{version}"

        if log:
            log.log.info(f"Pulling Docker image {image_name}")

        # Run docker pull
        cmd = [str(docker.exec_path), "pull", image_name]

        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=PYPE_PULL_TIMEOUT
        )

        if result.returncode == 0:
            if log:
                log.log.info(f"Successfully pulled image {image_name}")
            return {
                "success": True,
                "image_name": image_name,
                "message": "Pull successful",
            }
        else:
            error_msg = result.stderr or result.stdout
            if log:
                log.log.error(f"Pull failed: {error_msg}")
            return {
                "success": False,
                "image_name": image_name,
                "message": f"Pull failed: {error_msg[:200]}",
            }

    except FileNotFoundError:
        return {
            "success": False,
            "image_name": None,
            "message": f"{docker.exec_path} command not found in PATH",
        }
    except subprocess.TimeoutExpired:
        return {
            "success": False,
            "image_name": (
                f"{registry}/{image_path}:{version}"
                if "registry" in locals()
                else None
            ),
            "message": f"Pull timed out ({PYPE_PULL_TIMEOUT}s)",
        }
    except Exception as e:
        return {
            "success": False,
            "image_name": None,
            "message": f"Error: {str(e)[:200]}",
        }


def check_conda_environment(
    namespace: Namespace,
    program: ProfileProgram,
    conda_exec: str,
    log: Any = None,
) -> dict[str, Any]:
    """Check if conda environment exists.

    Args:
        namespace: Namespace object (must be conda type)
        program: ProfileProgram object (for accessing environment spec and path)
        conda_exec: Path to conda executable
        log: Logger instance

    Returns:
        Dict with keys:
            - success: bool - True if environment exists
            - env_name: str - Name of conda environment
            - env_path: str - Full path if path-based, None if name-based
            - message: str - Status message
            - has_spec: bool - Whether environment spec is provided in profile
    """

    # Skip non-conda namespaces
    if namespace.type != "conda":
        return {
            "success": True,
            "env_name": None,
            "env_path": None,
            "message": "Skipped (not conda namespace)",
            "has_spec": False,
        }

    # Get environment name and optional custom path
    conda_env = namespace.str
    env_path = getattr(program, "path", None)
    has_spec = program.environment is not None

    # Build full path if path-based
    if env_path:
        full_env_path = os.path.join(env_path, conda_env)
    else:
        full_env_path = None

    if log:
        if full_env_path:
            log.log.info(f"Checking conda environment at path: {full_env_path}")
        else:
            log.log.info(f"Checking conda environment: {conda_env}")

    try:
        # For path-based envs, check if directory exists
        if full_env_path:
            # Path-based environment - check directory exists
            if os.path.isdir(full_env_path):
                # Verify it's a valid conda env by checking for conda-meta
                conda_meta = os.path.join(full_env_path, "conda-meta")
                if os.path.isdir(conda_meta):
                    return {
                        "success": True,
                        "env_name": conda_env,
                        "env_path": full_env_path,
                        "message": f"Environment exists at {full_env_path}",
                        "has_spec": has_spec,
                    }
                else:
                    return {
                        "success": False,
                        "env_name": conda_env,
                        "env_path": full_env_path,
                        "message": "Directory exists but is not a valid conda environment",
                        "has_spec": has_spec,
                    }
            else:
                # Path doesn't exist
                if has_spec:
                    message = f"Environment not found at {full_env_path} (can be created from spec)"
                else:
                    message = f"Environment not found at {full_env_path} (no spec provided)"

                return {
                    "success": False,
                    "env_name": conda_env,
                    "env_path": full_env_path,
                    "message": message,
                    "has_spec": has_spec,
                }

        else:
            # Name-based environment - use conda env list
            cmd = [conda_exec, "env", "list"]
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=30
            )

            if result.returncode != 0:
                return {
                    "success": False,
                    "env_name": conda_env,
                    "env_path": None,
                    "message": f"Failed to list conda environments: {result.stderr.strip()}",
                    "has_spec": has_spec,
                }

            # Parse output to find environment
            # Lines look like:
            # base                     /path/to/conda
            # myenv                 *  /path/to/conda/envs/myenv
            for line in result.stdout.splitlines():
                # Skip comments and empty lines
                if not line or line.startswith("#"):
                    continue

                parts = line.split()
                if not parts:
                    continue

                # First part is environment name
                env_name_in_line = parts[0]
                if env_name_in_line == conda_env:
                    return {
                        "success": True,
                        "env_name": conda_env,
                        "env_path": None,
                        "message": "Environment exists",
                        "has_spec": has_spec,
                    }

            # Environment not found
            if has_spec:
                message = f"Environment '{conda_env}' not found (can be created from spec)"
            else:
                message = (
                    f"Environment '{conda_env}' not found (no spec provided)"
                )

            return {
                "success": False,
                "env_name": conda_env,
                "env_path": None,
                "message": message,
                "has_spec": has_spec,
            }

    except subprocess.TimeoutExpired:
        return {
            "success": False,
            "env_name": conda_env,
            "env_path": full_env_path,
            "message": "Timeout checking conda environments",
            "has_spec": has_spec,
        }
    except Exception as e:
        return {
            "success": False,
            "env_name": conda_env,
            "env_path": full_env_path,
            "message": f"Error: {str(e)}",
            "has_spec": has_spec,
        }


def create_conda_environment(
    namespace: Namespace,
    program: ProfileProgram,
    conda_exec: str,
    tmp: str = "/tmp",
    log: Any = None,
) -> dict[str, Any]:
    """Create conda environment from embedded specification.

    Args:
        namespace: Namespace object with environment name
        program: ProfileProgram with environment spec and optional path
        conda_exec: Path to conda executable
        tmp: Temporary folder
        log: Logger instance

    Returns:
        Dict with keys:
            - success: bool
            - env_name: str
            - env_path: str or None
            - message: str
    """

    conda_env = namespace.str
    env_path = getattr(program, "path", None)

    if not program.environment:
        return {
            "success": False,
            "env_name": conda_env,
            "env_path": env_path,
            "message": "No environment specification provided",
        }

    # Build full path if path-based
    if env_path:
        full_env_path = os.path.join(env_path, conda_env)
        # Ensure parent directory exists
        os.makedirs(env_path, exist_ok=True)
    else:
        full_env_path = None

    if log:
        if full_env_path:
            log.log.info(f"Creating conda environment at: {full_env_path}")
        else:
            log.log.info(f"Creating conda environment: {conda_env}")

    # Build complete environment spec with name
    env_spec = dict(program.environment)
    env_spec["name"] = conda_env  # Inject name from namespace

    # Write spec to temporary YAML file
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".yaml", delete=False
        ) as tmp_file:
            yaml.dump(env_spec, tmp_file, default_flow_style=False)
            tmp_path = tmp_file.name

        # Build conda env create command
        if full_env_path:
            # Path-based: conda env create -p <path> -f environment.yaml
            cmd = [
                conda_exec,
                "env",
                "create",
                "-y",
                "-p",
                full_env_path,
                "-f",
                tmp_path,
            ]
        else:
            # Name-based: conda env create -f environment.yaml
            # (name comes from the YAML file)
            cmd = [conda_exec, "env", "create", "-y", "-f", tmp_path]

        if log:
            log.log.info(f"Running: {' '.join(cmd)}")

        if not os.environ.get("TMPDIR"):
            os.environ["TMPDIR"] = tmp

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=PYPE_PULL_TIMEOUT,
        )

        # Clean up temp file
        os.unlink(tmp_path)

        if result.returncode != 0:
            return {
                "success": False,
                "env_name": conda_env,
                "env_path": full_env_path,
                "message": f"Failed to create environment: {result.stderr.strip()}",
            }

        if full_env_path:
            message = f"Environment created successfully at {full_env_path}"
        else:
            message = "Environment created successfully"

        return {
            "success": True,
            "env_name": conda_env,
            "env_path": full_env_path,
            "message": message,
        }

    except subprocess.TimeoutExpired:
        return {
            "success": False,
            "env_name": conda_env,
            "env_path": full_env_path,
            "message": f"Timeout creating environment (>{PYPE_PULL_TIMEOUT}s)",
        }
    except Exception as e:
        return {
            "success": False,
            "env_name": conda_env,
            "env_path": full_env_path,
            "message": f"Error creating environment: {str(e)}",
        }


def pull_profile_images(
    profile: Profile,
    cache_dir: str,
    docker_exec: str,
    tmp: str,
    log: Any = None,
    force: bool = False,
    conda_exec: str = None,
    create_conda_envs: bool = False,
    storage_backend: Any = None,
) -> dict[str, dict[str, Any]]:
    """Pull container images and check/create conda environments for a profile.

    Iterates through all programs in the profile and:
    - Pulls docker-namespace images to Singularity cache or Docker
    - Checks conda-namespace environments and optionally creates them
    - Skips path and env_module namespaces

    Uses Namespace class for consistent namespace parsing and DockerConfig
    for container runtime configuration.

    Args:
        profile: Profile object containing programs dict with ProfileProgram objects
        cache_dir: PYPE_SINGULARITY_CACHE path for storing .sif files
        docker_exec: Path to container runtime executable (docker/singularity)
        tmp: Temporary folder used by singularity and conda
        log: Optional logger instance for info/error messages
        force: Re-pull images even if they already exist (currently ignored)
        conda_exec: Path to conda executable (default: PYPE_CONDA from config)
        create_conda_envs: If True, create missing conda environments from specs

    Returns:
        Dict mapping program names to result dicts, each containing:
            - success: bool indicating operation succeeded or was skipped
            - message: str status message or error details
            - Additional keys depend on namespace type (sif_path, env_name, etc.)

    Examples:
        >>> from pype.utils.profiles import Profile
        >>> profile = Profile("/path/to/profile.yaml", "hg38")
        >>> results = pull_profile_images(
        ...     profile,
        ...     "/singularity/cache",
        ...     "singularity",
        ...     log=logger,
        ...     conda_exec="conda",
        ...     create_conda_envs=True
        ... )
        >>> for program, result in results.items():
        ...     status = "OK" if result['success'] else "ERROR"
        ...     print(f"{program}: {status} - {result['message']}")
    """

    if conda_exec is None:
        conda_exec = PYPE_CONDA

    results = {}

    docker = DockerConfig(
        exec_path=Path(docker_exec),
        runtime=Path(docker_exec).name,
        cache_dir=(
            Path(cache_dir) if Path(docker_exec).name == "singularity" else None
        ),
    )

    for program_name, program_obj in profile.programs.items():
        # program_obj is now a ProfileProgram object
        namespace = Namespace(program_obj, log.log, profile)

        # Route based on namespace type
        if namespace.type == "docker":
            if log:
                log.log.info(f"Pulling image for {program_name}...")
            if docker.is_singularity:
                result = pull_singularity_image(namespace, docker, tmp, log)
                if (
                    result["success"]
                    and result.get("sif_path")
                    and storage_backend
                ):
                    storage_backend.stage_program(
                        profile.__name__, program_name, Path(result["sif_path"])
                    )
            else:
                result = pull_docker_image(namespace, docker, log)

        elif namespace.type == "conda":
            # Check if environment exists
            check_result = check_conda_environment(
                namespace, program_obj, conda_exec, log
            )

            if (
                not check_result["success"]
                and create_conda_envs
                and check_result["has_spec"]
            ):
                # Environment missing but we have spec and --create flag
                if log:
                    log.log.info(
                        f"Creating conda environment for {program_name}..."
                    )
                create_result = create_conda_environment(
                    namespace, program_obj, conda_exec, tmp, log
                )
                result = create_result
                if (
                    result["success"]
                    and result.get("env_path")
                    and storage_backend
                ):
                    storage_backend.stage_program(
                        profile.__name__, program_name, Path(result["env_path"])
                    )
            else:
                # Just report check result
                result = check_result

        else:
            # path or env_module - skip
            result = {
                "success": True,
                "message": f"Skipped ({namespace.type} namespace)",
            }

        results[program_name] = result

    return results
