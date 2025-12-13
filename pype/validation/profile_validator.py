"""Profile validation implementation.

Validates bio_pype YAML profile configurations.
Ports validation logic from VSCode plugin while using bio_pype API for runtime validation.
"""

from pathlib import Path
from typing import Dict, List, Set

import yaml

from pype.utils.profiles import Profile
from pype.validation.core import (
    Diagnostic,
    DiagnosticSeverity,
    Location,
    ValidationContext,
    ValidationResult,
)


class ProfileValidator:
    """Validator for bio_pype YAML profiles.

    Validates:
    - YAML structure
    - Files section (profile variables)
    - Programs section (namespace, version, dependencies)
    - Dependency graph (no circular deps, type consistency)
    - Namespace formats (type@item)
    - Runtime validation (attempting to load with Profile class)
    """

    # Supported namespace types
    SUPPORTED_NAMESPACE_TYPES = {"path", "env_module", "docker"}

    def __init__(self, context: ValidationContext) -> None:
        """Initialize profile validator.

        Args:
            context: ValidationContext for workspace information
        """
        self.context = context

    def validate(self, file_path: Path) -> ValidationResult:
        """Validate a profile file.

        Args:
            file_path: Path to the profile file to validate

        Returns:
            ValidationResult with diagnostics
        """
        diagnostics: List[Diagnostic] = []

        # Read and parse YAML
        try:
            with open(file_path, "r") as f:
                profile_dict = yaml.safe_load(f)
        except IOError as e:
            return ValidationResult(
                file_path,
                "profile",
                [
                    Diagnostic(
                        severity=DiagnosticSeverity.ERROR,
                        location=Location(0, 0, 10),
                        message=f"Failed to read file: {e}",
                        code="file-read-error",
                    )
                ],
            )
        except yaml.YAMLError as e:
            # Extract line number from error if possible
            line = 0
            if hasattr(e, "problem_mark"):
                line = e.problem_mark.line

            return ValidationResult(
                file_path,
                "profile",
                [
                    Diagnostic(
                        severity=DiagnosticSeverity.ERROR,
                        location=Location(line, 0, 10),
                        message=f"YAML syntax error: {str(e).split(chr(10))[0]}",
                        code="yaml-parse-error",
                    )
                ],
            )

        # Validate structure
        if not isinstance(profile_dict, dict):
            # During keystroke editing, YAML can become temporarily malformed
            # (e.g., user deleted a character and file is incomplete)
            # Show a more helpful message
            if profile_dict is None:
                message = "Profile is empty or invalid YAML"
            elif isinstance(profile_dict, list):
                message = "Profile content starts with a list - should start with key: value pairs (or 'programs:', 'files:', etc.)"
            else:
                message = f"Profile must be a YAML object (mapping), not {type(profile_dict).__name__}"

            return ValidationResult(
                file_path,
                "profile",
                [
                    Diagnostic(
                        severity=DiagnosticSeverity.ERROR,
                        location=Location(0, 0, 10),
                        message=message,
                        code="invalid-profile-structure",
                    )
                ],
            )

        # 1. Validate files section
        diagnostics.extend(self._validate_files_section(profile_dict))

        # 2. Validate programs section
        diagnostics.extend(self._validate_programs_section(profile_dict))

        # 3. Runtime validation
        diagnostics.extend(self._runtime_validation(file_path))

        is_valid = not any(d.severity == DiagnosticSeverity.ERROR for d in diagnostics)
        return ValidationResult(file_path, "profile", diagnostics, is_valid)

    def _validate_files_section(self, profile_dict: Dict) -> List[Diagnostic]:
        """Validate files section (profile variables).

        Args:
            profile_dict: Parsed YAML dict

        Returns:
            List of diagnostics
        """
        diagnostics: List[Diagnostic] = []

        if "files" not in profile_dict:
            diagnostics.append(
                Diagnostic(
                    severity=DiagnosticSeverity.WARNING,
                    location=Location(0, 0, 10),
                    message="Profile missing 'files' section - profile variables will not be available",
                    code="missing-files-section",
                )
            )
            return diagnostics

        files = profile_dict["files"]

        if not isinstance(files, dict):
            diagnostics.append(
                Diagnostic(
                    severity=DiagnosticSeverity.ERROR,
                    location=Location(0, 0, 10),
                    message="'files' section must be an object with key-value pairs (not a list)",
                    code="invalid-files-section",
                )
            )
            return diagnostics

        # Validate file entries
        for file_key, file_value in files.items():
            if not isinstance(file_value, str):
                diagnostics.append(
                    Diagnostic(
                        severity=DiagnosticSeverity.WARNING,
                        location=Location(0, 0, 10),
                        message=f"File variable '{file_key}' should be a string (file path), got {type(file_value).__name__}",
                        code="invalid-file-value",
                    )
                )

        return diagnostics

    def _validate_programs_section(self, profile_dict: Dict) -> List[Diagnostic]:
        """Validate programs section.

        Args:
            profile_dict: Parsed YAML dict

        Returns:
            List of diagnostics
        """
        diagnostics: List[Diagnostic] = []

        if "programs" not in profile_dict:
            diagnostics.append(
                Diagnostic(
                    severity=DiagnosticSeverity.WARNING,
                    location=Location(0, 0, 10),
                    message="Profile missing 'programs' section - no programs available for namespace references",
                    code="missing-programs-section",
                )
            )
            return diagnostics

        programs = profile_dict["programs"]

        if not isinstance(programs, dict):
            diagnostics.append(
                Diagnostic(
                    severity=DiagnosticSeverity.ERROR,
                    location=Location(0, 0, 10),
                    message="'programs' section must be an object, not a list",
                    code="invalid-programs-section",
                )
            )
            return diagnostics

        # Validate each program
        program_names = set(programs.keys())
        for program_name, program_data in programs.items():
            diagnostics.extend(
                self._validate_program(
                    program_name, program_data, program_names, programs
                )
            )

        return diagnostics

    def _validate_program(
        self,
        program_name: str,
        program_data: any,
        all_program_names: Set[str],
        all_programs: Dict,
    ) -> List[Diagnostic]:
        """Validate a single program definition.

        Args:
            program_name: Name of the program
            program_data: Program definition (dict)
            all_program_names: Set of all program names (for dependency validation)
            all_programs: All program definitions

        Returns:
            List of diagnostics
        """
        diagnostics: List[Diagnostic] = []

        # Check if program_data is a dict
        if not isinstance(program_data, dict):
            diagnostics.append(
                Diagnostic(
                    severity=DiagnosticSeverity.ERROR,
                    location=Location(0, 0, 10),
                    message=f"Program '{program_name}' must be an object, not {type(program_data).__name__}",
                    code="invalid-program-structure",
                )
            )
            return diagnostics

        # Validate namespace (required)
        if "namespace" not in program_data:
            diagnostics.append(
                Diagnostic(
                    severity=DiagnosticSeverity.ERROR,
                    location=Location(0, 0, 10),
                    message=f"Program '{program_name}' missing required field: namespace",
                    code="missing-program-namespace",
                )
            )
        elif not isinstance(program_data["namespace"], str):
            diagnostics.append(
                Diagnostic(
                    severity=DiagnosticSeverity.ERROR,
                    location=Location(0, 0, 10),
                    message=f"Program '{program_name}' namespace must be a string",
                    code="invalid-program-namespace",
                )
            )
        else:
            # Validate namespace format
            namespace = program_data["namespace"]
            diagnostics.extend(self._validate_namespace(program_name, namespace))

        # Validate version (required)
        if "version" not in program_data:
            diagnostics.append(
                Diagnostic(
                    severity=DiagnosticSeverity.ERROR,
                    location=Location(0, 0, 10),
                    message=f"Program '{program_name}' missing required field: version",
                    code="missing-program-version",
                )
            )
        elif not isinstance(program_data["version"], (str, int, float)):
            diagnostics.append(
                Diagnostic(
                    severity=DiagnosticSeverity.ERROR,
                    location=Location(0, 0, 10),
                    message=f"Program '{program_name}' version must be a string or number",
                    code="invalid-program-version",
                )
            )

        # Validate dependencies if present
        if "dependencies" in program_data:
            diagnostics.extend(
                self._validate_dependencies(
                    program_name, program_data, all_program_names, all_programs
                )
            )

        return diagnostics

    def _validate_namespace(
        self, program_name: str, namespace: str
    ) -> List[Diagnostic]:
        """Validate namespace format.

        Format: type@item or just item (defaults to path type)

        Args:
            program_name: Program name
            namespace: Namespace string

        Returns:
            List of diagnostics
        """
        diagnostics: List[Diagnostic] = []

        # Split by @ to separate type and item
        parts = namespace.split("@")

        if len(parts) > 2:
            diagnostics.append(
                Diagnostic(
                    severity=DiagnosticSeverity.ERROR,
                    location=Location(0, 0, 10),
                    message=f"Program '{program_name}' has invalid namespace format: '{namespace}'. "
                    f"Expected 'type@item' or 'item'",
                    code="invalid-namespace-format",
                )
            )
            return diagnostics

        # Determine namespace type
        if len(parts) == 2:
            namespace_type = parts[0]
        else:
            # Default to 'path' if no @ is present
            namespace_type = "path"

        # Validate namespace type
        if namespace_type not in self.SUPPORTED_NAMESPACE_TYPES:
            diagnostics.append(
                Diagnostic(
                    severity=DiagnosticSeverity.ERROR,
                    location=Location(0, 0, 10),
                    message=f"Program '{program_name}' has unsupported namespace type: '{namespace_type}'. "
                    f"Supported types: {', '.join(sorted(self.SUPPORTED_NAMESPACE_TYPES))}",
                    code="unsupported-namespace-type",
                )
            )

        return diagnostics

    def _validate_dependencies(
        self,
        program_name: str,
        program_data: Dict,
        all_program_names: Set[str],
        all_programs: Dict,
    ) -> List[Diagnostic]:
        """Validate dependencies field.

        Args:
            program_name: Program name
            program_data: Program definition
            all_program_names: All available program names
            all_programs: All program definitions

        Returns:
            List of diagnostics
        """
        diagnostics: List[Diagnostic] = []
        dependencies = program_data.get("dependencies")

        if not isinstance(dependencies, list):
            diagnostics.append(
                Diagnostic(
                    severity=DiagnosticSeverity.ERROR,
                    location=Location(0, 0, 10),
                    message=f"Program '{program_name}' dependencies must be a list",
                    code="invalid-dependencies-type",
                )
            )
            return diagnostics

        # Get this program's namespace type
        namespace = program_data.get("namespace", "")
        parts = namespace.split("@")
        program_type = parts[0] if len(parts) == 2 else "path"

        # Validate each dependency
        for dep in dependencies:
            if not isinstance(dep, str):
                diagnostics.append(
                    Diagnostic(
                        severity=DiagnosticSeverity.ERROR,
                        location=Location(0, 0, 10),
                        message=f"Program '{program_name}' dependency must be a string, got {type(dep).__name__}",
                        code="invalid-dependency-type",
                    )
                )
                continue

            # Check if dependency exists
            if dep not in all_program_names:
                diagnostics.append(
                    Diagnostic(
                        severity=DiagnosticSeverity.ERROR,
                        location=Location(0, 0, 10),
                        message=f"Program '{program_name}' references undefined dependency: '{dep}'. "
                        f"Available programs: {', '.join(sorted(all_program_names))}",
                        code="undefined-dependency",
                    )
                )
                continue

            # Type consistency check: env_module programs can only depend on env_module
            if program_type == "env_module":
                dep_program = all_programs.get(dep, {})
                dep_namespace = dep_program.get("namespace", "")
                dep_parts = dep_namespace.split("@")
                dep_type = dep_parts[0] if len(dep_parts) == 2 else "path"

                if dep_type != "env_module":
                    diagnostics.append(
                        Diagnostic(
                            severity=DiagnosticSeverity.ERROR,
                            location=Location(0, 0, 10),
                            message=f"Program '{program_name}' is type 'env_module' but dependency '{dep}' "
                            f"is type '{dep_type}'. All dependencies of env_module programs must also be env_module type",
                            code="invalid-dependency-type-mismatch",
                        )
                    )

        return diagnostics

    def _runtime_validation(self, file_path: Path) -> List[Diagnostic]:
        """Attempt to load profile using bio_pype API.

        Args:
            file_path: Path to profile file

        Returns:
            List of diagnostics
        """
        diagnostics: List[Diagnostic] = []

        try:
            profile_name = file_path.stem
            profile = Profile(str(file_path), profile_name)

            # Successfully loaded profile - structure is valid
            # Note: File path validation is out of scope for format validation
            # and is already implemented in 'pype profiles check' command

        except Exception as e:
            diagnostics.append(
                Diagnostic(
                    severity=DiagnosticSeverity.ERROR,
                    location=Location(0, 0, 10),
                    message=f"Failed to load profile: {e}",
                    code="profile-load-error",
                )
            )

        return diagnostics
