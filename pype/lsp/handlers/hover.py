"""Hover information handler for LSP server.

Provides contextual information when hovering over elements in code.
Handles snippet arguments, profile variables, pipeline steps, etc.
"""

import logging
from pathlib import Path
from typing import Optional

import yaml
from lsprotocol import types

from pype.lsp.utils import PipelineCommandBuilder
from pype.utils.snippets import SnippetMd
from pype.validation import ValidationContext

logger = logging.getLogger("bio_pype_lsp.hover")


class HoverHandler:
    """Manages hover information for different file types."""

    def __init__(self, server):
        """Initialize hover handler.

        Args:
            server: BioPypeLspServer instance
        """
        self.server = server

    def get_hover_info(
        self, uri: str, position: types.Position
    ) -> Optional[types.Hover]:
        """Get hover information at a specific position.

        Args:
            uri: Document URI (file:// format)
            position: Position in document (line, character)

        Returns:
            Hover information or None if not available
        """
        try:
            file_path = Path(uri.replace("file://", ""))

            if not self.server.validation_context:
                return None

            # Get document content from workspace
            try:
                text_document = self.server.workspace.get_text_document(uri)
                content = text_document.source
                logger.debug(f"Using workspace content for hover: {file_path.name}")
            except Exception as e:
                logger.debug(f"Could not get text document from workspace: {e}")
                # Fall back to disk
                if file_path.exists():
                    content = file_path.read_text()
                    logger.debug(f"Reading hover content from disk: {file_path.name}")
                else:
                    logger.debug(f"No content available for hover: {file_path.name}")
                    return None

            # Get appropriate handler based on file type
            if file_path.suffix == ".md":
                return self._get_snippet_hover(file_path, position, content)
            elif file_path.suffix in [".yaml", ".yml"]:
                return self._get_yaml_hover(file_path, position, content)

        except Exception as e:
            logger.error(f"Error getting hover info for {uri}: {e}", exc_info=True)

        return None

    def _get_snippet_hover(
        self, file_path: Path, position: types.Position, content: str
    ) -> Optional[types.Hover]:
        """Get hover information for snippet (.md) files.

        Args:
            file_path: Path to snippet file
            position: Position in document
            content: File content

        Returns:
            Hover information with argument help
        """
        try:
            # Get the line under cursor
            lines = content.split("\n")
            if position.line >= len(lines):
                return None

            line = lines[position.line]
            char_pos = position.character

            snippet = SnippetMd(file_path.parent, file_path.stem, str(file_path))

            # Get the hover content for snippet context
            hover_content = self._get_snippet_argument_hover(snippet, line, char_pos, content)
            if hover_content:
                return types.Hover(
                    contents=types.MarkupContent(
                        kind=types.MarkupKind.Markdown, value=hover_content
                    )
                )

        except Exception as e:
            logger.debug(f"Error getting snippet hover: {e}")

        return None

    def _get_snippet_argument_hover(
        self, snippet: SnippetMd, line: str, char_pos: int, content: str
    ) -> Optional[str]:
        """Get hover information for snippet arguments.

        Args:
            snippet: SnippetMd instance
            line: Current line text
            char_pos: Character position in line
            content: Full file content

        Returns:
            Markdown formatted hover text or None
        """
        try:
            # Return general snippet info
            if "description" in snippet.mod:
                description = snippet.mod["description"].strip()
                if description:
                    return f"**{snippet.module_name}**\n\n{description}"

        except Exception as e:
            logger.debug(f"Error getting snippet argument hover: {e}")

        return None

    def _get_yaml_hover(
        self, file_path: Path, position: types.Position, content: str
    ) -> Optional[types.Hover]:
        """Get hover information for YAML files (profiles/pipelines).

        Args:
            file_path: Path to YAML file
            position: Position in document
            content: File content

        Returns:
            Hover information with context
        """
        try:
            # Determine if profile or pipeline based on content or directory
            if "programs:" in content:
                # Likely a profile
                return self._get_profile_hover(file_path, position, content)
            else:
                # Likely a pipeline
                return self._get_pipeline_hover(file_path, position, content)

        except Exception as e:
            logger.debug(f"Error getting YAML hover: {e}")

        return None

    def _get_profile_hover(
        self, file_path: Path, position: types.Position, content: str
    ) -> Optional[types.Hover]:
        """Get hover information for profile YAML files.

        Args:
            file_path: Path to profile file
            position: Position in document
            content: File content

        Returns:
            Hover information with program/file details
        """
        try:
            # Parse the YAML to find what's at the cursor position
            lines = content.split("\n")
            line_num = position.line

            if line_num < len(lines):
                line = lines[line_num]

                # Check if hovering over a program or file key
                if ":" in line:
                    key = line.split(":")[0].strip()

                    # Look for program or file definitions
                    for i in range(max(0, line_num - 5), min(len(lines), line_num + 5)):
                        if i == line_num:
                            # Check if this is under 'programs:' section
                            for j in range(i - 1, -1, -1):
                                if "programs:" in lines[j]:
                                    # Extract version/namespace info
                                    namespace = None
                                    version = None
                                    for k in range(i + 1, min(len(lines), i + 5)):
                                        if "namespace:" in lines[k]:
                                            namespace = (
                                                lines[k].split(":", 1)[1].strip()
                                            )
                                        if "version:" in lines[k]:
                                            version = lines[k].split(":", 1)[1].strip()
                                    if namespace or version:
                                        hover_text = f"**{key}**\n\n"
                                        if namespace:
                                            hover_text += (
                                                f"- Namespace: `{namespace}`\n"
                                            )
                                        if version:
                                            hover_text += f"- Version: `{version}`\n"
                                        return types.Hover(
                                            contents=types.MarkupContent(
                                                kind=types.MarkupKind.Markdown,
                                                value=hover_text,
                                            )
                                        )
                                    break
                            break

        except Exception as e:
            logger.debug(f"Error getting profile hover: {e}")

        return None

    def _get_pipeline_hover(
        self, file_path: Path, position: types.Position, content: str
    ) -> Optional[types.Hover]:
        """Get hover information for pipeline YAML files.

        Special feature: Shows generated command line for pipeline steps.

        Args:
            file_path: Path to pipeline file
            position: Position in document
            content: File content

        Returns:
            Hover information with pipeline step info and command preview
        """
        try:
            data = yaml.safe_load(content)

            if not data or "items" not in data:
                return None

            # Find which item the cursor is over
            lines = content.split("\n")
            line_num = position.line
            line = lines[line_num]

            # Initialize command builder for generating commands
            cmd_builder = PipelineCommandBuilder(self.server.validation_context)

            # Look for 'name:' field to identify the snippet
            if "name:" in line:
                snippet_name = line.split(":", 1)[1].strip()

                # Find the snippet in validation context
                for snippet_path in self.server.validation_context.snippet_paths:
                    if snippet_path.stem == snippet_name:
                        try:
                            snippet = SnippetMd(
                                snippet_path.parent, snippet_name, str(snippet_path)
                            )
                            desc = snippet.mod.get("description", "").strip()
                            hover_text = f"**Snippet: {snippet_name}**\n\n{desc}"

                            # Try to get step preview with requirements
                            step_preview = cmd_builder.get_step_preview(
                                snippet_name, {}
                            )
                            if step_preview:
                                hover_text += f"\n\n{step_preview}"

                            # Try to build and show the command
                            # (Would need to parse step arguments from YAML for full command)
                            command_info = "\n\n**Command:** Use IDE hover/preview to see generated command"
                            hover_text += command_info

                            return types.Hover(
                                contents=types.MarkupContent(
                                    kind=types.MarkupKind.Markdown,
                                    value=hover_text,
                                )
                            )
                        except Exception as e:
                            logger.debug(f"Error processing snippet hover: {e}")
                            pass

        except Exception as e:
            logger.debug(f"Error getting pipeline hover: {e}")

        return None
