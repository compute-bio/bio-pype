"""Main LSP server implementation for bio_pype.

Uses pygls (Python Language Server Protocol) library to provide
real-time IDE support across multiple editors.
"""

import logging
from pathlib import Path
from typing import Optional

from pygls.server import LanguageServer
from lsprotocol import types

from pype.validation import (
    ValidationContext,
    discover_modules,
)
from pype.lsp.handlers import DiagnosticsHandler, HoverHandler, CompletionHandler


# Configure logging
logger = logging.getLogger("bio_pype_lsp")


class BioPypeLspServer(LanguageServer):
    """LSP server for bio_pype validation.

    Provides real-time validation diagnostics for snippet, profile,
    and pipeline files.
    """

    def __init__(self):
        """Initialize LSP server."""
        super().__init__("bio-pype-lsp", "v0.1.0")

        self.workspace_root: Optional[Path] = None
        self.validation_context: Optional[ValidationContext] = None
        self.document_cache: dict = {}  # Cache for document content

        # Initialize handlers
        self.diagnostics_handler = DiagnosticsHandler(self)
        self.hover_handler = HoverHandler(self)
        self.completion_handler = CompletionHandler(self)

        # Register LSP feature handlers
        self._register_handlers()

    def _register_handlers(self) -> None:
        """Register all LSP message handlers."""

        @self.feature(types.TEXT_DOCUMENT_DID_OPEN)
        def did_open(params) -> None:
            """Handle document open."""
            self.diagnostics_handler.validate_document(params.text_document.uri)

        @self.feature(types.TEXT_DOCUMENT_DID_CHANGE)
        def did_change(params) -> None:
            """Handle document change (with debouncing)."""
            uri = params.text_document.uri
            # Store content from params if available
            if hasattr(params.text_document, "text"):
                self.document_cache[uri] = params.text_document.text
            # TODO: Use async debouncing in future:
            # await self.diagnostics_handler.validate_document_debounced(uri)
            self.diagnostics_handler.validate_document(uri)

        @self.feature(types.TEXT_DOCUMENT_DID_SAVE)
        def did_save(params) -> None:
            """Handle document save."""
            self.diagnostics_handler.validate_document(params.text_document.uri)

        @self.feature(types.TEXT_DOCUMENT_HOVER)
        def hover(params: types.HoverParams) -> Optional[types.Hover]:
            """Handle hover request."""
            return self.hover_handler.get_hover_info(
                params.text_document.uri, params.position
            )

        @self.feature(types.TEXT_DOCUMENT_COMPLETION)
        def completion(
            params: types.CompletionParams,
        ) -> Optional[types.CompletionList]:
            """Handle completion request."""
            return self.completion_handler.get_completions(
                params.text_document.uri, params.position
            )

    def initialize_workspace(self, root_uri: str) -> None:
        """Initialize workspace with validation context.

        Args:
            root_uri: Workspace root URI (file:// format)
        """
        try:
            # Convert file:// URI to path
            root_path = Path(root_uri.replace("file://", ""))
            self.workspace_root = root_path

            # Discover modules using existing validation infrastructure
            self.validation_context = discover_modules(root_path)
            logger.info(f"Initialized workspace at {root_path}")
            logger.info(
                f"Found {len(self.validation_context.snippet_paths)} snippets, "
                f"{len(self.validation_context.profile_paths)} profiles, "
                f"{len(self.validation_context.pipeline_paths)} pipelines"
            )
        except Exception as e:
            logger.error(f"Failed to initialize workspace: {e}")
            raise



def start_server(
    use_stdio: bool = True,
    tcp_port: Optional[int] = None,
    log_file: Optional[str] = None,
) -> None:
    """Start the LSP server.

    Args:
        use_stdio: Use stdio for communication (default True)
        tcp_port: Optional TCP port for debugging
        log_file: Optional log file path
    """
    # Configure logging
    if log_file:
        logging.basicConfig(
            filename=log_file,
            level=logging.DEBUG,
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        )
    else:
        logging.basicConfig(
            level=logging.INFO,
            format="%(name)s - %(levelname)s - %(message)s",
        )

    logger.info("Starting bio_pype LSP server")

    # Create server instance
    server = BioPypeLspServer()

    # Register initialization handler
    @server.feature("initialize")
    def initialize(params: types.InitializeParams):
        """Initialize server with workspace information."""
        if params.root_uri:
            server.initialize_workspace(params.root_uri)

        # Return server capabilities
        return {
            "capabilities": {
                "textDocumentSync": types.TextDocumentSyncKind.Full,
                "diagnosticProvider": {},
                "hoverProvider": True,
                "completionProvider": {
                    "resolveProvider": False,
                    "triggerCharacters": ["%", "-"],
                },
            }
        }

    @server.feature("initialized")
    def on_initialized(params: types.InitializedParams) -> None:
        """Handle initialization complete."""
        logger.info("Initialization complete")

    # Start server
    if use_stdio:
        logger.info("Starting server on stdio")
        server.start_io()
    elif tcp_port:
        logger.info(f"Starting server on TCP port {tcp_port}")
        server.start_tcp("127.0.0.1", tcp_port)
    else:
        logger.error("Must specify either stdio or tcp_port")
        raise ValueError("Must specify either stdio or tcp_port")
