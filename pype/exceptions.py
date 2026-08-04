"""Central exception handling for bio_pype.

Provides a hierarchy of custom exceptions for better error context and handling.
Each exception type includes contextual information specific to its domain.
"""

from typing import Optional


class PypeError(Exception):
    """Base exception for all pype errors."""

    def __init__(self, message: str, context: Optional[dict] = None):
        self.context = context or {}
        super().__init__(message)


class PipelineError(PypeError):
    """Base class for pipeline-related errors."""

    def __init__(
        self, message: str, pipeline_name: Optional[str] = None, **kwargs
    ):
        context = {"pipeline_name": pipeline_name, **kwargs}
        super().__init__(f"Pipeline error: {message}", context)


class PipelineVersionError(PipelineError):
    """Raised when pipeline version is incompatible."""

    def __init__(
        self,
        current_version: str,
        required_version: str,
        pipeline_name: Optional[str],
    ):
        super().__init__(
            f"Version mismatch: {current_version} != {required_version}",
            pipeline_name,
            current_version=current_version,
            required_version=required_version,
        )


class PipelineItemError(PipelineError):
    """Error in a specific pipeline item."""

    def __init__(
        self,
        message: str,
        item_name: str,
        item_type: str,
        pipeline_name: Optional[str] = None,
    ):
        super().__init__(
            f"Error in {item_type} '{item_name}': {message}",
            pipeline_name,
            item_name=item_name,
            item_type=item_type,
        )


class PipelineDependencyError(PipelineError):
    """Invalid depends_on reference.

    Raised for an unknown step, a dotted path into a non-pipeline step,
    a sub-step that does not exist in the referenced sub-pipeline, or a
    reference deeper than the currently allowed level.
    """

    def __init__(
        self,
        step_id: str,
        dep: str,
        reason: str,
        pipeline_name: Optional[str] = None,
    ):
        super().__init__(
            f"Invalid dependency '{dep}' in step '{step_id}': {reason}",
            pipeline_name,
            step_id=step_id,
            dep=dep,
            reason=reason,
        )


class PipelineRunLockError(PipelineError):
    """Another coordinator is already driving this pipeline run.

    Two coordinators on one pipeline_runtime.yaml do not interleave: each loads
    the file once and flushes its whole in-memory state every poll cycle, so the
    second one overwrites the first wholesale.
    """

    def __init__(
        self,
        holder: str,
        lock_file: str,
        override_flag: str,
        state: str = "unknown",
    ):
        super().__init__(
            f"This pipeline run is already being driven by {holder}. "
            f"Lock: {lock_file}. "
            f"If that coordinator is definitely gone, re-run with {override_flag}.",
            None,
            holder=holder,
            lock_file=lock_file,
        )
        # 'alive' when the holder was positively resolved as running, 'unknown'
        # when liveness could not be determined. Callers that can react
        # differently to the two (pype resume treats 'alive' as nothing to do)
        # branch on this rather than on the message.
        self.state = state
        self.holder = holder


class SnippetError(PypeError):
    """Base class for snippet-related errors."""

    def __init__(
        self, message: str, snippet_name: Optional[str] = None, **kwargs
    ):
        context = {"snippet_name": snippet_name, **kwargs}
        super().__init__(f"Snippet error: {message}", context)


class SnippetNotFoundError(SnippetError):
    """Raised when a snippet cannot be found."""

    def __init__(self, snippet_name: str):
        super().__init__(f"Snippet '{snippet_name}' not found", snippet_name)


class SnippetResultsTemplateSobstitutionError(SnippetError):
    """Raised when a snippet results template sobstritution reports an error."""

    def __init__(
        self,
        snippet_name: str,
        chunk_id: str,
        missing_key: str,
        template_vars: set[str],
        available_keys: set[str],
        missing_keys: set[str],
    ):
        super().__init__(
            f"Template substitution failed in snippet '{snippet_name}', chunk '{chunk_id}':\n"
            f"  Missing variable: '{missing_key}'\n"
            f"  Required variables: {sorted(template_vars)}\n"
            f"  Provided variables: {sorted(available_keys)}\n"
            f"  Missing variables: {sorted(missing_keys)}"
        )


class SnippetTemplateEscapeError(SnippetError):
    """Raised when a code chunk contains a '%' that is not valid templating.

    Snippet chunks are rendered with Python's % formatting, so a literal
    percent sign (``date +%Y``, ``printf '%.2f'``, ``${var%suffix}``) has to be
    written as ``%%``. Without that, formatting fails with a message about a
    format character, which does not point at the real problem.
    """

    def __init__(
        self,
        snippet_name: str,
        chunk_id: str,
        line_nr: int,
        line: str,
        column: int,
        detail: str,
    ):
        pointer = " " * column + "^"
        super().__init__(
            f"Unescaped '%' in snippet '{snippet_name}', chunk '{chunk_id}', "
            f"line {line_nr}:\n"
            f"  {line}\n"
            f"  {pointer}\n"
            f"  {detail}\n"
            f"  Chunk code is rendered with Python %-formatting, so a literal "
            f"percent must be written as '%%'.\n"
            f"  Use '%(name)s' for pype template variables and '%%' for "
            f"everything else."
        )
        self.context = {
            "snippet_name": snippet_name,
            "chunk_id": chunk_id,
            "line_nr": line_nr,
            "column": column,
        }


class SnippetResultsArgumentError(SnippetError):
    """Raised when a snippet results from non-md snippet gives an error."""

    def __init__(
        self,
        snippet_name: str,
        missing_key: str,
        available_keys: set[str],
    ):
        super().__init__(
            f"Error in executing the Results method for '{snippet_name}':\n"
            f"  Missing variable: '{missing_key}'\n"
            f"  Provided variables: {sorted(available_keys)}."
        )


class SnippetExecutionError(SnippetError):
    """Raised when snippet execution fails."""

    def __init__(
        self, message: str, snippet_name: str, exit_code: Optional[int] = None
    ):
        super().__init__(message, snippet_name, exit_code=exit_code)


class ArgumentError(PypeError):
    """Base class for argument-related errors."""

    def __init__(self, message: str, argument: Optional[str] = None, **kwargs):
        context = {"argument": argument, **kwargs}
        super().__init__(f"Argument error: {message}", context)


class InvalidTemplateVariableMixError(ArgumentError):
    """Raised when template variables are mixed with static text in pipeline arguments."""

    def __init__(
        self, message: str, argument_key: Optional[str] = None, **kwargs
    ):
        context = {"argument_key": argument_key, **kwargs}
        super().__init__(message, argument_key, **context)


class BatchArgumentError(ArgumentError):
    """Error in batch argument processing."""

    def __init__(self, message: str, batch_file: Optional[str]):
        super().__init__(message, batch_file=batch_file)


class ProfileError(PypeError):
    """Base class for profile-related errors."""

    def __init__(
        self, message: str, profile_name: Optional[str] = None, **kwargs
    ):
        context = {"profile_name": profile_name, **kwargs}
        super().__init__(f"Profile error: {message}", context)


class CommandError(PypeError):
    """Base class for command execution errors."""

    def __init__(
        self,
        message: str,
        command: Optional[str] = None,
        exit_code: Optional[int] = None,
    ):
        context = {"command": command, "exit_code": exit_code}
        super().__init__(f"Command error: {message}", context)


class CommandNamespaceError(CommandError):
    """Error in command namespace."""

    pass


class EnvModulesError(PypeError):
    """Error in environment modules."""

    def __init__(self, message: str, module_name: Optional[str] = None):
        super().__init__(
            f"Environment module error: {message}", {"module_name": module_name}
        )
