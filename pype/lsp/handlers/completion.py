"""Autocomplete handler for LSP server.

Provides intelligent code completion for snippets, profiles, variables, and arguments.
"""

import logging
import re
from pathlib import Path
from typing import Optional, List, Dict, Any

from lsprotocol import types

from pype.utils.snippets import SnippetMd


logger = logging.getLogger("bio_pype_lsp.completion")


class CompletionHandler:
    """Manages code completion suggestions."""

    def __init__(self, server):
        """Initialize completion handler.

        Args:
            server: BioPypeLspServer instance
        """
        self.server = server

    def get_completions(
        self, uri: str, position: types.Position
    ) -> Optional[types.CompletionList]:
        """Get completion suggestions at a specific position.

        Args:
            uri: Document URI (file:// format)
            position: Position in document (line, character)

        Returns:
            CompletionList with suggestions or None
        """
        try:
            file_path = Path(uri.replace("file://", ""))

            if not self.server.validation_context:
                return None

            # Get file content - from cache if available, otherwise read from disk
            if uri in self.server.document_cache:
                content = self.server.document_cache[uri]
            else:
                # Try to read from disk
                if file_path.exists():
                    content = file_path.read_text()
                else:
                    return None

            lines = content.split("\n")

            # Get appropriate completions based on file type
            if file_path.suffix == ".md":
                return self._get_snippet_completions(lines, position)
            elif file_path.suffix in [".yaml", ".yml"]:
                return self._get_yaml_completions(lines, position)

        except Exception as e:
            logger.error(f"Error getting completions for {uri}: {e}")

        return None

    def _get_snippet_completions(
        self, lines: List[str], position: types.Position
    ) -> Optional[types.CompletionList]:
        """Get completions for snippet (.md) files.

        Args:
            lines: File lines
            position: Cursor position

        Returns:
            CompletionList with variable or profile suggestions
        """
        try:
            line_num = position.line
            if line_num >= len(lines):
                return None

            line = lines[line_num]
            char_pos = position.character

            # Check if we're inside a %(...)s pattern (variables)
            if "%" in line:
                # Find the variable pattern context - match %(word
                match = re.search(r"%\((\w*)$", line[:char_pos])
                if match:
                    # User is typing a variable name
                    prefix = match.group(1)
                    suggestions = self._get_variable_completions(prefix)
                    return types.CompletionList(
                        is_incomplete=False, items=suggestions
                    )

            # Check if we're inside a @profile pattern
            if "@" in line:
                # Find the profile pattern context - match @word
                match = re.search(r"@(\w*)$", line[:char_pos])
                if match:
                    # User is typing a profile name
                    prefix = match.group(1)
                    suggestions = self._get_profile_name_completions(line, char_pos)
                    return types.CompletionList(
                        is_incomplete=False, items=suggestions
                    )

        except Exception as e:
            logger.debug(f"Error getting snippet completions: {e}")

        return None

    def _get_yaml_completions(
        self, lines: List[str], position: types.Position
    ) -> Optional[types.CompletionList]:
        """Get completions for YAML files (profiles/pipelines).

        Args:
            lines: File lines
            position: Cursor position

        Returns:
            CompletionList with appropriate suggestions
        """
        try:
            line_num = position.line
            if line_num >= len(lines):
                return None

            line = lines[line_num]
            char_pos = position.character

            # Detect context from current line and surrounding context
            context = self._detect_yaml_context(lines, line_num)

            if context == "snippet_name":
                # Completing snippet names in pipeline
                suggestions = self._get_snippet_name_completions(line, char_pos)
                return types.CompletionList(
                    is_incomplete=False, items=suggestions
                )

            elif context == "profile_name":
                # Completing profile names
                suggestions = self._get_profile_name_completions(line, char_pos)
                return types.CompletionList(
                    is_incomplete=False, items=suggestions
                )

            elif context == "variable":
                # Completing variables in %(...)s patterns
                suggestions = self._get_variable_completions_for_yaml(
                    lines, line_num, char_pos
                )
                return types.CompletionList(
                    is_incomplete=False, items=suggestions
                )

            elif context == "argument_key":
                # Completing argument keys (prefixes like -i, -o, etc)
                # This would need snippet context parsing
                pass

        except Exception as e:
            logger.debug(f"Error getting YAML completions: {e}")

        return None

    def _detect_yaml_context(self, lines: List[str], line_num: int) -> Optional[str]:
        """Detect what kind of completion is needed based on context.

        Args:
            lines: File lines
            line_num: Current line number

        Returns:
            Context type: 'snippet_name', 'profile_name', 'variable', 'argument_key', etc
        """
        if line_num >= len(lines):
            return None

        line = lines[line_num]

        # Check if we're in a pipeline (looking for 'name:' field)
        if "name:" in line and "items:" in "".join(lines[:line_num]):
            return "snippet_name"

        # Check if we're completing variables
        if "%" in line and "(" in line:
            return "variable"

        # Check if in arguments section
        if "arguments:" in line or (
            line_num > 0 and "arguments:" in lines[line_num - 1]
        ):
            return "argument_key"

        # Check for profile section (simplified)
        content = "".join(lines)
        if "programs:" in content or "files:" in content:
            # Likely a profile file
            if "namespace:" in line or "version:" in line:
                return "profile_name"

        return None

    def _get_snippet_name_completions(
        self, line: str, char_pos: int
    ) -> List[types.CompletionItem]:
        """Get completion suggestions for snippet names.

        Args:
            line: Current line
            char_pos: Character position in line

        Returns:
            List of CompletionItem objects
        """
        suggestions = []

        # Extract what the user has typed so far
        prefix_match = re.search(r"name:\s*(\w*)$", line[:char_pos])
        if prefix_match:
            prefix = prefix_match.group(1).lower()

            # Get all available snippets
            for snippet_path in self.server.validation_context.snippet_paths:
                snippet_name = snippet_path.stem
                if snippet_name.lower().startswith(prefix):
                    # Try to get description
                    description = ""
                    try:
                        snippet = SnippetMd(
                            snippet_path.parent, snippet_name, str(snippet_path)
                        )
                        description = snippet.mod.get("description", "").strip()
                    except Exception:
                        pass

                    suggestions.append(
                        types.CompletionItem(
                            label=snippet_name,
                            kind=types.CompletionItemKind.Function,
                            detail=description,
                            documentation=description,
                        )
                    )

        return suggestions

    def _get_profile_name_completions(
        self, line: str, char_pos: int
    ) -> List[types.CompletionItem]:
        """Get completion suggestions for profile names.

        Args:
            line: Current line
            char_pos: Character position in line

        Returns:
            List of CompletionItem objects
        """
        suggestions = []

        # Extract what the user has typed
        prefix_match = re.search(r"@(\w*)$", line[:char_pos])
        if not prefix_match:
            # Try other patterns
            prefix_match = re.search(r"profile[_\s:]*(\w*)$", line[:char_pos])

        if prefix_match:
            prefix = prefix_match.group(1).lower()

            # Get all available profiles
            for profile_path in self.server.validation_context.profile_paths:
                profile_name = profile_path.stem
                if profile_name.lower().startswith(prefix):
                    suggestions.append(
                        types.CompletionItem(
                            label=profile_name,
                            kind=types.CompletionItemKind.Variable,
                            detail="Profile",
                        )
                    )

        return suggestions

    def _get_variable_completions(
        self, prefix: str
    ) -> List[types.CompletionItem]:
        """Get completion suggestions for variables in snippets.

        Args:
            prefix: Partial variable name being typed

        Returns:
            List of CompletionItem objects
        """
        suggestions = []

        # Common snippet variables
        common_vars = {
            "input": "Input file path",
            "output": "Output file path",
            "input_fa": "Input FASTA file",
            "output_fa": "Output FASTA file",
            "sample_id": "Sample identifier",
            "file": "File path",
        }

        for var_name, description in common_vars.items():
            if var_name.lower().startswith(prefix.lower()):
                suggestions.append(
                    types.CompletionItem(
                        label=var_name,
                        kind=types.CompletionItemKind.Variable,
                        detail=description,
                    )
                )

        return suggestions

    def _get_variable_completions_for_yaml(
        self, lines: List[str], line_num: int, char_pos: int
    ) -> List[types.CompletionItem]:
        """Get completion suggestions for variables in YAML files.

        Args:
            lines: File lines
            line_num: Current line number
            char_pos: Character position in line

        Returns:
            List of CompletionItem objects
        """
        suggestions = []

        # Parse the YAML to find defined variables
        # Look for variable definitions in pipeline arguments section
        in_arguments = False
        defined_vars = set()

        for i, line in enumerate(lines[:line_num]):
            if "arguments:" in line:
                in_arguments = True
            elif line.strip() and not line.startswith(" "):
                in_arguments = False

            if in_arguments and "pipeline_arg" in line:
                # Extract variable from %(var)s pattern
                match = re.search(r"%\((\w+)\)s", line)
                if match:
                    defined_vars.add(match.group(1))

        # Get the prefix being typed - match %( followed by word chars
        line = lines[line_num]
        # Match %(word without requiring end-of-string
        prefix_match = re.search(r"%\((\w*)", line[:char_pos])
        if prefix_match:
            prefix = prefix_match.group(1).lower()

            # Add suggestions from defined variables
            for var in sorted(defined_vars):
                if var.lower().startswith(prefix):
                    suggestions.append(
                        types.CompletionItem(
                            label=var,
                            kind=types.CompletionItemKind.Variable,
                            detail="Pipeline variable",
                        )
                    )

            # Add common pipeline variables
            common_pipeline_vars = {
                "input_fa": "Input FASTA file",
                "output_fa": "Output FASTA file",
                "lower_fa": "Lowercased FASTA",
                "complement_fa": "Complement FASTA",
                "sample_id": "Sample identifier",
                "input": "Input file",
                "output": "Output file",
            }

            for var_name, description in common_pipeline_vars.items():
                if var_name.lower().startswith(prefix) and var_name not in defined_vars:
                    suggestions.append(
                        types.CompletionItem(
                            label=var_name,
                            kind=types.CompletionItemKind.Variable,
                            detail=description,
                        )
                    )

        return suggestions
