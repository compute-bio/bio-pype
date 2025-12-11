"""LSP message handlers for bio_pype validation.

Includes handlers for diagnostics, hover, completion, and go-to-definition.
"""

from .diagnostics import DiagnosticsHandler

__all__ = ["DiagnosticsHandler"]