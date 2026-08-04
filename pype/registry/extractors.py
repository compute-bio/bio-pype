"""Snippet metadata extraction for bio-pype registry.

Delegates interface extraction (arguments, results, requirements, namespaces,
profile_vars) to pype.utils.introspect.get_snippet_interface(), which is the
single canonical source for that information.

Registry-specific work retained here:
- Content and semantic hashing
- Git URL generation
- Markdown title extraction
- IO declaration extraction (_input_ / _output_ markers)
- Tool name detection
- Keyword extraction for search indexing
"""

import hashlib
import re
from pathlib import Path
from typing import List, Optional

from pype.registry.git_utils import GitInfo
from pype.registry.metadata import Interface, SnippetMetadata
from pype.utils.introspect import get_snippet_interface


class SnippetMetadataExtractor:
    """Extract metadata from bio_pype snippets.

    Uses pype.utils.introspect for interface metadata and handles
    registry-specific extractions (hashing, URLs, IO declarations, keywords).
    """

    def __init__(self, git_info: Optional[GitInfo] = None):
        self.git_info = git_info

    def extract(self, snippet, path: Path) -> SnippetMetadata:
        """Extract registry metadata for a pre-loaded snippet.

        Args:
            snippet: Loaded snippet object (SnippetMd, Snippet, or Python module)
            path: Path to snippet file (for hashing, URLs, and format-specific extraction)

        Returns:
            SnippetMetadata object

        Raises:
            ValueError: If file format is unsupported
        """
        if path.suffix not in (".md", ".py"):
            raise ValueError(f"Unsupported snippet format: {path.suffix}")

        content = path.read_text()
        is_python = path.suffix == ".py"
        name = path.stem

        iface = get_snippet_interface(snippet, name)
        iface_fields = self._unpack_iface(iface)

        # Markdown-only: title from H1 heading and IO declarations from snippet section
        if not is_python:
            title = self._extract_title(content)
            snippet_section = self._get_snippet_section(content)
            inputs, outputs = self._extract_io_declarations(snippet_section)
        else:
            title = name
            inputs, outputs = [], []

        tools = self._extract_tools(content, iface_fields["namespaces"])
        keywords = self._extract_keywords(
            path,
            title,
            tools,
            iface_fields["namespaces"],
            iface_fields["arguments"],
            iface_fields["results"],
        )

        interface = Interface(
            **{
                k: iface_fields[k]
                for k in ("arguments", "results", "profile_vars", "namespaces")
            },
            inputs=inputs,
            outputs=outputs,
        )

        return SnippetMetadata(
            path=str(path),
            title=title[:200],
            description=iface_fields["description"][:500],
            snippet_type="python" if is_python else "markdown",
            requirements=iface_fields["requirements"],
            content_hash=hashlib.sha256(content.encode()).hexdigest()[:16],
            semantic_hash=self._compute_semantic_hash(
                content, is_python=is_python
            ),
            interface_hash=interface.hash(),
            interface=interface,
            tools=tools,
            keywords_auto=keywords,
            git_info=self.git_info,
            **self._make_urls(path),
        )

    # ---------------------------------------------------------------------------
    # Registry-specific helpers (not covered by introspect)
    # ---------------------------------------------------------------------------

    def _unpack_iface(self, iface) -> dict:
        """Unpack a SnippetInterface (or None) into a plain dict with safe defaults."""
        return {
            "description": iface.description if iface else "",
            "arguments": iface.arguments if iface else [],
            "results": iface.results if iface else [],
            "requirements": iface.requirements if iface else {},
            "namespaces": iface.namespaces if iface else [],
            "profile_vars": iface.profile_vars if iface else [],
        }

    def _make_urls(self, path: Path) -> dict:
        """Return canonical_url and raw_url for a path using git_info."""
        if not self.git_info:
            return {"canonical_url": "", "raw_url": ""}
        repo_rel_path = self.git_info.get_path_from_repo_root(path)
        return {
            "canonical_url": self.git_info.canonical_url(repo_rel_path),
            "raw_url": self.git_info.raw_url(repo_rel_path),
        }

    def _extract_title(self, content: str) -> str:
        """Extract title from markdown H1 heading."""
        match = re.search(r"^#\s+(.+)$", content, re.MULTILINE)
        return match.group(1).strip() if match else "Untitled"

    def _get_snippet_section(self, content: str) -> str:
        """Extract the ## snippet section text from markdown."""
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

        return sections.get("snippet", "")

    def _extract_io_declarations(self, section: str) -> tuple:
        """Extract _input_ / _output_ declarations from snippet section."""
        inputs, outputs = [], []
        input_match = re.search(r">\s*_input_:\s*(.+)", section)
        if input_match:
            inputs = input_match.group(1).split()
        output_match = re.search(r">\s*_output_:\s*(.+)", section)
        if output_match:
            outputs = output_match.group(1).split()
        return inputs, outputs

    def _extract_tools(self, content: str, namespaces: List[str]) -> List[str]:
        """Detect tool names from content and namespaces."""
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

    def _compute_semantic_hash(
        self, content: str, is_python: bool = False
    ) -> str:
        """Compute hash of semantic content (code only, ignoring comments/whitespace)."""
        code_blocks = []

        if is_python:
            lines = []
            for line in content.split("\n"):
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.startswith("#"):
                    continue
                if stripped in ('"""', "'''"):
                    continue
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
            for match in re.finditer(
                r"```\w+.*?\n(.*?)```", content, re.DOTALL
            ):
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
        self,
        path: Path,
        title: str,
        tools: List[str],
        namespaces: List[str],
        arguments: list = None,
        results: List[str] = None,
    ) -> List[str]:
        """Extract searchable keywords from path, title, tools, namespaces, args and results."""
        stopwords = {
            # generic English
            "the",
            "and",
            "for",
            "with",
            "using",
            "from",
            "this",
            "def",
            "return",
            # pype-specific noise: common in every snippet/pipeline name but not searchable
            "pipeline",
            "snippet",
            "results",
            "result",
            "run",
            "wrap",
            "wrapper",
            "output",
            "outputs",
            "input",
            "inputs",
            "step",
            "job",
            "task",
        }

        keywords = set()
        # Full stem (e.g. "bam_to_cram_cleanup") — kept as-is for exact-name lookup
        keywords.add(path.stem.lower())
        # Individual words from title/stem after splitting on separators
        for word in re.split(r"[\s_\-]+", title.lower()):
            if len(word) > 2:
                keywords.add(word)
        # Tool and namespace names (already meaningful)
        keywords.update(t.lower() for t in tools)
        keywords.update(ns.lower() for ns in namespaces)
        # Argument names — e.g. "bam", "cram", "sample", "genome"
        if arguments:
            for arg in arguments:
                name = getattr(arg, "name", None) or ""
                if name and len(name) > 2:
                    keywords.add(name.lower())
        # Result keys — e.g. "bam", "cram", "vcf", "md5"
        if results:
            for key in results:
                if key and len(key) > 2:
                    keywords.add(key.lower())

        return sorted(k for k in keywords if k not in stopwords)
