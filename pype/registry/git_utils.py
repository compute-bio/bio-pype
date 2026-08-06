"""Git integration utilities for registry versioning.

Extracted from snippet_registry.py for better modularity.
"""

import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


@dataclass
class GitInfo:
    """Git repository information for version tracking."""

    remote_url: str = ""
    branch: str = ""
    commit: str = ""
    commit_date: str = ""
    is_dirty: bool = False
    repo_root: str = ""  # Git toplevel directory

    def to_dict(self) -> dict:
        """Convert to dictionary for serialization."""
        return {
            "remote_url": self.remote_url,
            "branch": self.branch,
            "commit": self.commit,
            "commit_date": self.commit_date,
            "is_dirty": self.is_dirty,
        }

    def _normalize_remote_url(self) -> str:
        """Convert git remote URL to HTTPS format.

        Every URL a registry publishes is fetched over HTTP by the installer,
        so an ssh remote has to be rewritten. Both spellings git uses for ssh
        are handled: the scp-style git@host:path and the ssh://git@host/path
        URL form.
        """
        if not self.remote_url:
            return ""
        url = self.remote_url.strip()
        for scheme in ("ssh://", "git://"):
            if url.startswith(scheme):
                # ssh://git@codeberg.org:22/user/repo.git
                #   -> https://codeberg.org/user/repo.git
                host, _, tail = url[len(scheme) :].partition("/")
                host = host.split("@")[-1].split(":")[0]
                url = f"https://{host}/{tail}"
                break
        else:
            if url.startswith("git@"):
                # git@bitbucket.org:user/repo.git
                #   -> https://bitbucket.org/user/repo.git
                parts = url[4:].split(":", 1)
                if len(parts) == 2:
                    url = f"https://{parts[0]}/{parts[1]}"
        if url.endswith(".git"):
            url = url[:-4]
        return url

    def canonical_url(self, relative_path: str, use_commit: bool = True) -> str:
        """Generate URL to view file in git host (browser).

        Args:
            relative_path: Path relative to the git repo root
            use_commit: If True, use commit hash for reproducibility.
                       If False, use branch name for latest.

        Returns:
            URL to view file in browser
        """
        if not self.remote_url or not self.commit:
            return ""

        url = self._normalize_remote_url()
        ref = self.commit if use_commit else self.branch

        # View URLs by host
        if "bitbucket" in url:
            return f"{url}/src/{ref}/{relative_path}"
        elif "github" in url:
            return f"{url}/blob/{ref}/{relative_path}"
        elif "gitlab" in url:
            return f"{url}/-/blob/{ref}/{relative_path}"
        elif "codeberg" in url:
            return f"{url}/src/commit/{ref}/{relative_path}"
        return f"{url}/{relative_path}"

    def raw_url(self, relative_path: str, use_commit: bool = True) -> str:
        """Generate URL to download raw file content.

        Args:
            relative_path: Path relative to the git repo root
            use_commit: If True, use commit hash for reproducibility.
                       If False, use branch name for latest.

        Returns:
            URL to download raw file content
        """
        if not self.remote_url or not self.commit:
            return ""

        url = self._normalize_remote_url()
        ref = self.commit if use_commit else self.branch

        # Raw URLs by host
        if "bitbucket" in url:
            return f"{url}/raw/{ref}/{relative_path}"
        elif "github" in url:
            # GitHub raw uses a different domain
            # https://github.com/user/repo -> https://raw.githubusercontent.com/user/repo
            raw_url = url.replace(
                "https://github.com", "https://raw.githubusercontent.com"
            )
            return f"{raw_url}/{ref}/{relative_path}"
        elif "gitlab" in url:
            return f"{url}/-/raw/{ref}/{relative_path}"
        elif "codeberg" in url:
            return f"{url}/raw/commit/{ref}/{relative_path}"
        return f"{url}/{relative_path}"

    def version_string(self) -> str:
        """Generate YYYY.MM.DD version from git commit date.

        Returns:
            Version string like "2025.01.01"
        """
        if not self.commit_date:
            return ""
        # commit_date format: "2025-01-01 10:30:00 +0100"
        # Extract just the date part and convert to dotted format
        date_part = self.commit_date.split()[0]  # "2025-01-01"
        return date_part.replace("-", ".")  # "2025.01.01"

    def iso_date(self) -> str:
        """Get ISO 8601 formatted date from commit date.

        Returns:
            ISO date string like "2025-01-01T10:30:00Z"
        """
        if not self.commit_date:
            return ""
        # commit_date format: "2025-01-01 10:30:00 +0100"
        parts = self.commit_date.split()
        if len(parts) >= 2:
            return f"{parts[0]}T{parts[1]}Z"
        return self.commit_date

    def get_path_from_repo_root(self, file_path: Path) -> str:
        """Get path relative to git repo root.

        Args:
            file_path: Absolute file path

        Returns:
            Path relative to repository root
        """
        if not self.repo_root:
            return str(file_path)
        try:
            return str(file_path.resolve().relative_to(Path(self.repo_root)))
        except ValueError:
            # file_path is not under repo_root
            return str(file_path)


def run_git(
    work_dir: Path, args: list, input: str = None, timeout: int = 10
) -> subprocess.CompletedProcess:
    """Run a git command in work_dir and return the CompletedProcess result."""
    return subprocess.run(
        ["git", "-C", str(work_dir)] + args,
        input=input,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def get_git_info(repo_path: Path) -> Optional[GitInfo]:
    """Extract git information from repository.

    Gets the last commit that touched files in the module, not just HEAD.
    This ensures version dates reflect when the module was last changed.

    Args:
        repo_path: Path to repository or module within repository

    Returns:
        GitInfo object or None if not a git repository
    """
    def git_cmd(work_dir, args: list) -> str:
        result = run_git(work_dir, args, timeout=5)
        return result.stdout.strip() if result.returncode == 0 else ""

    try:
        # Check if it's a git repo
        if not git_cmd(repo_path, ["rev-parse", "--git-dir"]):
            return None

        # Get the actual git repository root (toplevel)
        repo_root = git_cmd(repo_path, ["rev-parse", "--show-toplevel"])

        # Get the last commit that touched files in this module
        # (not just HEAD, but the last commit affecting this specific path)
        rel_path = Path(repo_path).relative_to(Path(repo_root))
        # Run from repo_root so git log works correctly with the path filter
        module_commit_date = git_cmd(
            repo_root, ["log", "-1", "--format=%ci", "--", str(rel_path)]
        )

        # Get the last commit overall (for reference)
        head_commit_date = git_cmd(repo_root, ["log", "-1", "--format=%ci"])

        # Use the last commit that touched this module for versioning
        commit_date_to_use = (
            module_commit_date if module_commit_date else head_commit_date
        )

        return GitInfo(
            remote_url=git_cmd(repo_root, ["remote", "get-url", "origin"]),
            branch=git_cmd(repo_root, ["branch", "--show-current"])
            or git_cmd(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"]),
            commit=git_cmd(repo_root, ["rev-parse", "HEAD"]),
            commit_date=commit_date_to_use,
            is_dirty=bool(git_cmd(repo_root, ["status", "--porcelain"])),
            repo_root=repo_root,
        )
    except Exception as e:
        # Callers treat None as "not a git repository", which is a misleading
        # thing to report for a git that failed for any other reason (the
        # publish path turns it into "module is not in a git repository").
        logger.warning("Could not read git info for %s: %s", repo_path, e)
        return None
