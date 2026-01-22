"""Simple search index for local snippet search and discovery.

This module provides an inverted index for searching snippets by keywords,
tools, and interface compatibility. Useful for local development and testing
before publishing to a full-featured registry.

Classes:
    SnippetIndex: Inverted index for keyword and interface-based search
"""

from typing import Dict, List, Set, Tuple

from pype.registry.metadata import SnippetMetadata


class SnippetIndex:
    """Simple inverted index for local snippet search.

    Maintains indexes for:
    - Interface compatibility (by interface hash)
    - Keyword search (by keywords, tools, references)
    - Duplicate detection (by semantic hash)
    """

    def __init__(self):
        """Initialize empty index."""
        self.snippets: Dict[str, SnippetMetadata] = {}
        self.by_interface: Dict[str, List[str]] = {}
        self.by_keyword: Dict[str, Set[str]] = {}

    def add(self, snippet: SnippetMetadata):
        """Add a snippet to the index.

        Args:
            snippet: SnippetMetadata to index
        """
        self.snippets[snippet.content_hash] = snippet

        if snippet.interface_hash not in self.by_interface:
            self.by_interface[snippet.interface_hash] = []
        self.by_interface[snippet.interface_hash].append(snippet.content_hash)

        all_keywords = snippet.keywords_auto + snippet.tools + snippet.references
        for kw in all_keywords:
            kw = kw.lower()
            if kw not in self.by_keyword:
                self.by_keyword[kw] = set()
            self.by_keyword[kw].add(snippet.content_hash)

    def search(self, query: str, limit: int = 10) -> List[SnippetMetadata]:
        """Search for snippets by keyword query.

        Performs AND search across all query terms.

        Args:
            query: Space-separated search terms
            limit: Maximum number of results to return

        Returns:
            List of matching SnippetMetadata objects
        """
        terms = query.lower().split()
        if not terms:
            return []

        matching = None
        for term in terms:
            term_matches = set()
            for kw, hashes in self.by_keyword.items():
                if term in kw:
                    term_matches.update(hashes)
            matching = term_matches if matching is None else matching & term_matches

        return [self.snippets[h] for h in (matching or set())][:limit]

    def find_compatible(
        self, snippet: SnippetMetadata
    ) -> List[Tuple[SnippetMetadata, dict]]:
        """Find snippets with compatible interfaces.

        Args:
            snippet: Snippet to find compatible matches for

        Returns:
            List of tuples (snippet, compatibility_dict)
        """
        compatible = []
        if snippet.interface_hash in self.by_interface:
            for h in self.by_interface[snippet.interface_hash]:
                if h != snippet.content_hash:
                    other = self.snippets[h]
                    compat = snippet.interface.is_compatible_with(other.interface)
                    compatible.append((other, compat))
        return compatible

    def find_duplicates(self, snippet: SnippetMetadata) -> List[SnippetMetadata]:
        """Find potential duplicates by semantic hash.

        Args:
            snippet: Snippet to find duplicates of

        Returns:
            List of snippets with matching semantic hash (excluding self)
        """
        return [
            s
            for s in self.snippets.values()
            if s.semantic_hash == snippet.semantic_hash
            and s.content_hash != snippet.content_hash
        ]
