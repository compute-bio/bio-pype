"""Snippet metadata extraction for bio-pype registry.

This module extracts metadata from bio-pype snippets using existing parsing classes.
Supports both markdown (.md) and Python (.py) snippet formats, reusing SnippetMd
and ArgumentList from pype.utils.snippets for consistency with core library.

Classes:
    SnippetMetadataExtractor: Main extractor class for parsing snippets
"""

import hashlib
import inspect
import re
import sys
from io import StringIO
from pathlib import Path
from typing import Dict, List, Optional

import yaml

from pype.argparse import ArgumentParser
from pype.misc import import_module
from pype.registry.git_utils import GitInfo
from pype.registry.hashing import NAMESPACE_PATTERN, PROFILE_VAR_PATTERN
from pype.registry.metadata import Interface, SnippetMetadata
from pype.utils.snippets import ArgumentList, SnippetMd


class SnippetMetadataExtractor:
    """Extract metadata from bio_pype snippets using existing parsing classes.

    Supports both markdown (.md) and Python (.py) snippet formats.
    Reuses SnippetMd and ArgumentList from pype.utils.snippets for consistency.
    """

    def __init__(self, git_info: Optional[GitInfo] = None):
        """Initialize extractor with optional git info.

        Args:
            git_info: Git repository information for URL generation
        """
        self.git_info = git_info

    def extract(self, path: Path) -> SnippetMetadata:
        """Extract metadata from a snippet file.

        Args:
            path: Path to snippet file (.md or .py)

        Returns:
            SnippetMetadata object with extracted information

        Raises:
            ValueError: If file format is unsupported
        """
        if path.suffix == ".md":
            return self._extract_markdown(path)
        elif path.suffix == ".py":
            return self._extract_python(path)
        else:
            raise ValueError(f"Unsupported snippet format: {path.suffix}")

    def _extract_markdown(self, path: Path) -> SnippetMetadata:
        """Extract metadata from markdown snippet using SnippetMd."""
        content = path.read_text()

        # Try to use existing SnippetMd class
        try:
            # Create a minimal parent object for SnippetMd
            class MinimalParent:
                pass

            snippet = SnippetMd(MinimalParent(), path.stem, str(path))

            # Extract from parsed sections
            description = self._clean_description(snippet.mod.get("description", ""))
            requirements = snippet.requirements() or {}
            arguments = self._extract_arguments_from_snippet(snippet)
            results = self._extract_results_keys(snippet.mod.get("results", ""))

        except ImportError:
            # Fallback to direct parsing if pype not available
            snippet = None
            sections = self._split_sections(content)
            description = self._clean_description(sections.get("description", ""))
            requirements = self._extract_requirements(sections.get("requirements", ""))
            arguments = self._extract_arguments_direct(sections.get("arguments", ""))
            results = self._extract_results_keys(sections.get("results", ""))

        # Extract additional metadata
        title = self._extract_title(content)
        snippet_section = self._get_snippet_section(content)
        namespaces = self._extract_namespaces(snippet_section)
        inputs, outputs = self._extract_io_declarations(snippet_section)
        profile_vars = self._extract_profile_vars(content)
        tools = self._extract_tools(content, namespaces)

        interface = Interface(
            arguments=arguments,
            results=results,
            profile_vars=profile_vars,
            namespaces=namespaces,
            inputs=inputs,
            outputs=outputs,
        )

        content_hash = hashlib.sha256(content.encode()).hexdigest()[:16]
        semantic_hash = self._compute_semantic_hash(content, is_python=False)
        keywords = self._extract_keywords(path, title, tools, namespaces)

        # Build URLs if git info available
        canonical_url = ""
        raw_url = ""
        if self.git_info:
            repo_rel_path = self.git_info.get_path_from_repo_root(path)
            canonical_url = self.git_info.canonical_url(repo_rel_path)
            raw_url = self.git_info.raw_url(repo_rel_path)

        return SnippetMetadata(
            path=str(path),
            title=title[:200],
            description=description[:500],
            snippet_type="markdown",
            requirements=requirements,
            content_hash=content_hash,
            semantic_hash=semantic_hash,
            interface_hash=interface.hash(),
            interface=interface,
            tools=tools,
            keywords_auto=keywords,
            git_info=self.git_info,
            canonical_url=canonical_url,
            raw_url=raw_url,
        )

    def _extract_python(self, path: Path) -> SnippetMetadata:
        """Extract metadata from Python snippet."""
        content = path.read_text()

        # Try to import and inspect the module
        requirements = {}
        arguments = []
        results = []
        description = ""

        try:
            module = import_module(path.stem, str(path))

            # Extract requirements if available
            if hasattr(module, "requirements"):
                try:
                    requirements = module.requirements() or {}
                except Exception:
                    requirements = self._extract_requirements_from_python(content)

            # Extract description using snippet_module_description pattern
            description = self._get_python_snippet_description(module, path.stem)

            # Extract arguments first (needed for results extraction)
            if hasattr(module, "add_parser"):
                arguments = self._extract_arguments_from_add_parser(module, path.stem)

            # Extract results keys using arguments for dummy args
            if hasattr(module, "results"):
                results = self._extract_results_from_function(module, arguments)

        except Exception:
            # Fallback: parse from source
            requirements = self._extract_requirements_from_python(content)
            description = self._extract_docstring(content)

        # Extract additional metadata from source
        profile_vars = self._extract_profile_vars(content)
        namespaces = self._extract_namespaces_from_python(content)
        tools = self._extract_tools(content, namespaces)

        interface = Interface(
            arguments=arguments,
            results=results,
            profile_vars=profile_vars,
            namespaces=namespaces,
        )

        content_hash = hashlib.sha256(content.encode()).hexdigest()[:16]
        semantic_hash = self._compute_semantic_hash(content, is_python=True)
        keywords = self._extract_keywords(path, path.stem, tools, namespaces)

        canonical_url = ""
        raw_url = ""
        if self.git_info:
            repo_rel_path = self.git_info.get_path_from_repo_root(path)
            canonical_url = self.git_info.canonical_url(repo_rel_path)
            raw_url = self.git_info.raw_url(repo_rel_path)

        return SnippetMetadata(
            path=str(path),
            title=path.stem,
            description=description[:500],
            snippet_type="python",
            requirements=requirements,
            content_hash=content_hash,
            semantic_hash=semantic_hash,
            interface_hash=interface.hash(),
            interface=interface,
            tools=tools,
            keywords_auto=keywords,
            git_info=self.git_info,
            canonical_url=canonical_url,
            raw_url=raw_url,
        )

    def _extract_arguments_from_snippet(self, snippet) -> List[dict]:
        """Extract arguments using existing ArgumentList parsing."""
        try:
            arg_list = ArgumentList(
                snippet.module_name, snippet.mod.get("arguments", "")
            )
            return [
                {
                    "name": arg["argument"].split("/")[0],
                    "alias": arg["argument"].split("/")[1]
                    if "/" in arg["argument"]
                    else None,
                    "type": arg["options"].get("type", "str"),
                    "required": arg["options"].get("required", "") == "true",
                    "help": arg["options"].get("help", ""),
                    "default": arg["options"].get("default"),
                }
                for arg in arg_list.arguments
            ]
        except Exception:
            return []

    def _get_python_snippet_description(self, module, snippet_name: str) -> str:
        """Extract description from Python snippet using add_parser.

        Mirrors the logic from pype.utils.queues.snippet_module_description.
        """
        try:
            temp_parser = ArgumentParser(add_help=False)
            temp_subparsers = temp_parser.add_subparsers()

            if hasattr(module, "add_parser"):
                module.add_parser(temp_subparsers, snippet_name)

                # Help is stored in _choices_actions
                for choice_action in temp_subparsers._choices_actions:
                    if choice_action.dest == snippet_name:
                        return choice_action.help or ""
        except Exception:
            pass

        # Fallback to module docstring
        if module.__doc__:
            return module.__doc__.split("\n")[0].strip()
        return ""

    def _extract_arguments_from_add_parser(
        self, module, snippet_name: str
    ) -> List[dict]:
        """Extract argument names from Python snippet.

        Python snippets have a pattern where:
        - add_parser() creates the subparser with help text
        - {snippet_name}_args(parser, argv) adds the actual arguments

        We find and call the *_args function to populate the parser.
        """
        try:
            temp_parser = ArgumentParser(add_help=False)
            temp_subparsers = temp_parser.add_subparsers()

            snippet_parser = module.add_parser(temp_subparsers, snippet_name)

            # Find the *_args function that adds arguments to the parser
            # Convention varies: {snippet_name}_args, {short_name}_args, or any *_args
            args_func = None
            args_func_name = f"{snippet_name}_args"
            if hasattr(module, args_func_name):
                args_func = getattr(module, args_func_name)
            elif hasattr(module, "args"):
                args_func = module.args
            else:
                # Search for any function ending in _args
                for name in dir(module):
                    if name.endswith("_args") and callable(getattr(module, name, None)):
                        args_func = getattr(module, name)
                        break

            # Call the args function to populate the parser
            if args_func and snippet_parser:
                try:
                    # Suppress stderr during parse (shows usage for missing args)

                    old_stderr = sys.stderr
                    sys.stderr = StringIO()
                    try:
                        args_func(snippet_parser, [])
                    except SystemExit:
                        # Expected - required args missing, but parser is now populated
                        pass
                    finally:
                        sys.stderr = old_stderr
                except Exception:
                    pass

            # Extract arguments from the populated parser
            arguments = []
            if snippet_parser and hasattr(snippet_parser, "_actions"):
                for action in snippet_parser._actions:
                    if hasattr(action, "option_strings") and action.option_strings:
                        # Get the long option name (--xxx) or short (-x)
                        name = None
                        alias = None
                        for opt in action.option_strings:
                            if opt.startswith("--"):
                                name = opt[2:]
                            elif opt.startswith("-") and len(opt) == 2:
                                alias = opt[1:]

                        if name or alias:
                            arguments.append(
                                {
                                    "name": name or alias,
                                    "alias": alias if name else None,
                                    "help": getattr(action, "help", "") or "",
                                    "required": getattr(action, "required", False),
                                }
                            )

            return arguments
        except Exception:
            return []

    def _extract_results_from_function(
        self, module, arguments: List[dict] = None
    ) -> List[str]:
        """Extract result keys from results() function using dummy args.

        Uses the same type-aware approach as snippet_validator.py:
        - Creates dummy values with correct types based on argument definitions
        - Calls results(dummy_args) to get the dictionary keys

        Args:
            module: The snippet module
            arguments: Pre-extracted argument definitions with types

        Returns:
            List of result keys (e.g., ['bam', 'md5'])
        """
        try:
            # Create dummy args with correct types
            dummy_args = {}
            if arguments:
                for arg in arguments:
                    arg_name = arg.get("name", "")
                    if arg_name:
                        # Use both --name and -alias formats that results() might use
                        arg_type = arg.get("type", "str")
                        if arg_type == "int":
                            value = 1
                        elif arg_type == "float":
                            value = 1.0
                        else:
                            value = arg_name.upper()
                        dummy_args[f"--{arg_name}"] = value
                        dummy_args[f"-{arg.get('alias', arg_name[0])}"] = value

            # Try calling results with dummy args
            result = module.results(dummy_args)
            if isinstance(result, dict):
                return list(result.keys())
        except KeyError:
            # Missing argument key - try with minimal args
            pass
        except Exception:
            pass

        # Fallback: Try to parse from source code
        try:
            source = inspect.getsource(module.results)
            # Look for return({...}) or return {...} patterns
            keys = re.findall(r"['\"](\w+)['\"]:\s*", source)
            return list(dict.fromkeys(keys))  # Remove duplicates, preserve order
        except Exception:
            pass

        return []

    # Fallback parsing methods (used when pype not available)
    def _split_sections(self, content: str) -> Dict[str, str]:
        """Parse markdown sections."""
        sections = {}
        current_section = None
        current_content = []

        for line in content.split("\n"):
            match = re.match(r"^##\s+(\w+)", line)
            if match:
                if current_section:
                    sections[current_section] = "\n".join(current_content)
                current_section = match.group(1).lower()
                current_content = []
            elif current_section:
                current_content.append(line)

        if current_section:
            sections[current_section] = "\n".join(current_content)
        return sections

    def _extract_title(self, content: str) -> str:
        """Extract title from markdown."""
        match = re.search(r"^#\s+(.+)$", content, re.MULTILINE)
        return match.group(1).strip() if match else "Untitled"

    def _clean_description(self, section: str) -> str:
        """Clean description by removing code blocks."""
        text = re.sub(r"```.*?```", "", section, flags=re.DOTALL)
        return " ".join(text.split()).strip()

    def _get_snippet_section(self, content: str) -> str:
        """Get snippet section from markdown."""
        sections = self._split_sections(content)
        return sections.get("snippet", "")

    def _extract_requirements(self, section: str) -> dict:
        """Extract requirements from YAML/JSON code block."""
        match = re.search(r"```(?:yaml|json)\s*\n(.*?)```", section, re.DOTALL)
        if match:
            try:
                return yaml.safe_load(match.group(1)) or {}
            except yaml.YAMLError:
                return {}
        return {}

    def _extract_requirements_from_python(self, content: str) -> dict:
        """Extract requirements dict from Python source."""
        # Match both return {...} and return({...})
        match = re.search(
            r"def requirements\(\).*?return\s*\(?\s*(\{[^}]+\})\s*\)?",
            content,
            re.DOTALL,
        )
        if match:
            try:
                # Simple eval for dict literals (safe for known code)
                return eval(match.group(1))
            except Exception:
                pass
        return {}

    def _extract_docstring(self, content: str) -> str:
        """Extract module docstring."""
        match = re.search(r'^"""(.+?)"""', content, re.DOTALL)
        if match:
            return match.group(1).split("\n")[0].strip()
        return ""

    def _extract_arguments_direct(self, section: str) -> List[dict]:
        """Direct parsing of arguments section (fallback)."""
        arguments = []
        blocks = re.split(r"\n(?=\d+\.)", section)

        for block in blocks:
            if not block.strip():
                continue
            name_match = re.match(r"\d+\.\s+(\w+)(?:/(\w))?", block)
            if not name_match:
                continue

            arg = {
                "name": name_match.group(1),
                "alias": name_match.group(2),
                "type": "str",
                "required": False,
                "help": "",
            }

            for prop in ["help", "type", "required", "default"]:
                match = re.search(rf"-\s*{prop}:\s*(.+)", block, re.IGNORECASE)
                if match:
                    value = match.group(1).strip()
                    if prop == "required":
                        arg[prop] = value.lower() == "true"
                    else:
                        arg[prop] = value

            arguments.append(arg)
        return arguments

    def _extract_results_keys(self, section: str) -> List[str]:
        """Extract result keys from Python code block."""
        match = re.search(r"```python.*?\n(.*?)```", section, re.DOTALL)
        if not match:
            return []
        code = match.group(1)
        key_pattern = re.compile(r"['\"](\w+)['\"]:")
        return list(set(key_pattern.findall(code)))

    def _extract_namespaces(self, section: str) -> List[str]:
        """Extract namespace names from snippet section.

        Returns the full namespace name (e.g., 'juicer_tools')
        to match against profile program names.
        """
        matches = NAMESPACE_PATTERN.findall(section)
        return list(set(matches))

    def _extract_namespaces_from_python(self, content: str) -> List[str]:
        """Extract namespaces from Python snippet source.

        Python snippets use patterns like:
        - profile.programs['gatk4']
        - profile.programs["gatk4"]
        - add_namespace(profile.programs['xxx'])
        """
        namespaces = set()
        # Look for profile.programs['xxx'] or profile.programs["xxx"]
        matches = re.findall(r'profile\.programs\[[\'"](\w+)[\'"]\]', content)
        namespaces.update(matches)
        # Also look for namespace= patterns in Command calls (less common)
        matches = re.findall(r'namespace\s*=\s*["\'](\w+)["\']', content)
        namespaces.update(matches)
        return list(namespaces)

    def _extract_io_declarations(self, section: str) -> tuple:
        """Extract input/output declarations."""
        inputs, outputs = [], []
        input_match = re.search(r">\s*_input_:\s*(.+)", section)
        if input_match:
            inputs = input_match.group(1).split()
        output_match = re.search(r">\s*_output_:\s*(.+)", section)
        if output_match:
            outputs = output_match.group(1).split()
        return inputs, outputs

    def _extract_profile_vars(self, content: str) -> List[str]:
        """Extract profile variable references."""
        matches = PROFILE_VAR_PATTERN.findall(content)
        return list(set(f"profile_{m}" for m in matches))

    def _extract_tools(self, content: str, namespaces: List[str]) -> List[str]:
        """Extract tool names from content."""
        tools = set(namespaces)
        known_tools = [
            "samtools",
            "minimap2",
            "bwa",
            "gatk",
            "bcftools",
            "bedtools",
            "picard",
            "fastqc",
            "star",
            "hisat2",
            "bowtie2",
            "salmon",
            "kallisto",
            "mutect2",
            "strelka",
            "manta",
            "delly",
            "snpeff",
            "freebayes",
            "varscan",
            "cnvkit",
            "lumpy",
            "svaba",
            "gridss",
        ]
        content_lower = content.lower()
        for tool in known_tools:
            if tool in content_lower:
                tools.add(tool)
        return list(tools)

    def _compute_semantic_hash(self, content: str, is_python: bool = False) -> str:
        """Compute hash of semantic content (code, ignoring comments/whitespace).

        For markdown files: extracts code from fenced blocks (```code```)
        For Python files: uses the entire content as code
        """
        code_blocks = []

        if is_python:
            # For Python files, the entire content is code
            # Remove comments and normalize whitespace
            lines = []
            for line in content.split("\n"):
                stripped = line.strip()
                # Skip empty lines, comments, and docstrings markers
                if not stripped:
                    continue
                if stripped.startswith("#"):
                    continue
                if stripped in ('"""', "'''"):
                    continue
                # Remove inline comments
                if (
                    "#" in stripped
                    and not stripped.startswith('"')
                    and not stripped.startswith("'")
                ):
                    stripped = stripped.split("#")[0].strip()
                if stripped:
                    lines.append(stripped)
            code_blocks.append("\n".join(lines))
        else:
            # For markdown files, extract fenced code blocks
            for match in re.finditer(r"```\w+.*?\n(.*?)```", content, re.DOTALL):
                code = match.group(1)
                lines = [
                    l.strip()
                    for l in code.split("\n")
                    if l.strip()
                    and not l.strip().startswith("#")
                    and not l.strip().startswith("echo")
                ]
                code_blocks.append("\n".join(lines))

        combined = "\n---\n".join(code_blocks)
        return hashlib.sha256(combined.encode()).hexdigest()[:16]

    def _extract_keywords(
        self, path: Path, title: str, tools: List[str], namespaces: List[str]
    ) -> List[str]:
        """Extract searchable keywords."""
        keywords = set()
        keywords.add(path.stem.lower())
        for word in re.split(r"[\s_\-]+", title.lower()):
            if len(word) > 2:
                keywords.add(word)
        keywords.update(t.lower() for t in tools)
        keywords.update(ns.lower() for ns in namespaces)
        stopwords = {
            "the",
            "and",
            "for",
            "with",
            "using",
            "from",
            "this",
            "def",
            "return",
        }
        return sorted(k for k in keywords if k not in stopwords)
