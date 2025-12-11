"""Diagnostics handler for LSP server.

Provides real-time validation diagnostics with debouncing for
text change events.
"""

import asyncio
import logging
from pathlib import Path
from typing import Optional, Dict

from lsprotocol import types

from pype.validation import (
    SnippetValidator,
    ProfileValidator,
    PipelineValidator,
)
from pype.validation.core import DiagnosticSeverity


logger = logging.getLogger("bio_pype_lsp.diagnostics")


class DiagnosticsHandler:
    """Manages diagnostic validation and publishing.

    Provides debouncing for text change events to avoid excessive
    validation while the user is typing.
    """

    def __init__(self, server, debounce_delay: float = 0.5):
        """Initialize diagnostics handler.

        Args:
            server: BioPypeLspServer instance
            debounce_delay: Delay in seconds before validating after change
        """
        self.server = server
        self.debounce_delay = debounce_delay
        self.pending_validations: Dict[str, asyncio.Task] = {}

    async def validate_document_debounced(self, uri: str) -> None:
        """Validate document with debouncing.

        Cancels any pending validation for this URI and schedules
        a new one after the debounce delay.

        Args:
            uri: Document URI (file:// format)
        """
        # Cancel existing pending validation for this document
        if uri in self.pending_validations:
            task = self.pending_validations[uri]
            if not task.done():
                task.cancel()
                logger.debug(f"Cancelled pending validation for {uri}")

        # Schedule new validation
        task = asyncio.create_task(self._validate_after_delay(uri))
        self.pending_validations[uri] = task

    async def _validate_after_delay(self, uri: str) -> None:
        """Validate document after delay.

        Args:
            uri: Document URI
        """
        try:
            await asyncio.sleep(self.debounce_delay)
            self.validate_document(uri)
        except asyncio.CancelledError:
            logger.debug(f"Validation cancelled for {uri}")
        except Exception as e:
            logger.error(f"Error in delayed validation for {uri}: {e}")

    def validate_document(self, uri: str) -> None:
        """Validate a document and publish diagnostics.

        Args:
            uri: Document URI (file:// format)
        """
        try:
            # Convert URI to path
            file_path = Path(uri.replace("file://", ""))

            # Skip if workspace not initialized
            if not self.server.validation_context:
                logger.debug("Workspace not initialized, skipping validation")
                return

            # Get appropriate validator based on file type
            validator = self._get_validator_for_file(file_path)
            if not validator:
                logger.debug(f"No validator for file type: {file_path.suffix}")
                return

            # Run validation
            result = validator.validate(file_path)

            # Convert to LSP diagnostics
            lsp_diagnostics = [
                self._convert_diagnostic(diag) for diag in result.diagnostics
            ]

            # Publish diagnostics
            self.server.publish_diagnostics(uri, lsp_diagnostics)

            if result.diagnostics:
                logger.debug(
                    f"Validated {file_path.name}: "
                    f"{len(result.diagnostics)} diagnostics"
                )

        except Exception as e:
            logger.error(f"Error validating document {uri}: {e}")

    def _get_validator_for_file(self, file_path: Path):
        """Get appropriate validator for file type.

        Args:
            file_path: Path to file being validated

        Returns:
            Validator instance or None if file type not supported
        """
        if file_path.suffix == ".md":
            # Markdown snippet
            return SnippetValidator(self.server.validation_context)
        elif file_path.suffix in [".yaml", ".yml"]:
            # YAML file - determine if profile or pipeline
            # For now, default to pipeline validator
            # In future, could detect based on directory structure
            return PipelineValidator(self.server.validation_context)
        return None

    def _convert_diagnostic(self, pype_diag) -> types.Diagnostic:
        """Convert bio_pype diagnostic to LSP diagnostic.

        Args:
            pype_diag: Diagnostic from pype.validation module

        Returns:
            LSP-compatible Diagnostic
        """
        # Map severity levels
        severity_map = {
            DiagnosticSeverity.ERROR: types.DiagnosticSeverity.Error,
            DiagnosticSeverity.WARNING: types.DiagnosticSeverity.Warning,
            DiagnosticSeverity.INFO: types.DiagnosticSeverity.Information,
        }

        # Create LSP Range from Location
        start_pos = types.Position(
            line=pype_diag.location.line,
            character=pype_diag.location.start_char,
        )
        end_pos = types.Position(
            line=pype_diag.location.line,
            character=pype_diag.location.end_char,
        )

        return types.Diagnostic(
            range=types.Range(start=start_pos, end=end_pos),
            severity=severity_map.get(pype_diag.severity, types.DiagnosticSeverity.Error),
            code=pype_diag.code,
            message=pype_diag.message,
            source="bio_pype",
        )
