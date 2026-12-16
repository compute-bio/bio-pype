"""Git integration utilities for registry versioning.

Extracted from snippet_registry.py for better modularity.
"""

import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


# Known git hosts. For each web host: the other hosts its ssh remotes use, and
# the URL of a file at a ref, to view it in a browser and to download it.
# When a provider changes its hosts or URLs, update this table.
GIT_PROVIDERS = {
    "bitbucket.org": {
        "ssh_hosts": ("ssh.bitbucket.org",),
        "view": "https://bitbucket.org/{repo}/src/{ref}/{path}",
        "raw": "https://bitbucket.org/{repo}/raw/{ref}/{path}",
    },
    "github.com": {
        "ssh_hosts": ("ssh.github.com",),
        "view": "https://github.com/{repo}/blob/{ref}/{path}",
        "raw": "https://raw.githubusercontent.com/{repo}/{ref}/{path}",
    },
    "gitlab.com": {
        "ssh_hosts": ("altssh.gitlab.com",),
        "view": "https://gitlab.com/{repo}/-/blob/{ref}/{path}",
        "raw": "https://gitlab.com/{repo}/-/raw/{ref}/{path}",
    },
    "codeberg.org": {
        "ssh_hosts": (),
        "view": "https://codeberg.org/{repo}/src/commit/{ref}/{path}",
        "raw": "https://codeberg.org/{repo}/raw/commit/{ref}/{path}",
    },
}

# any host of a remote (web or ssh) -> its web host in GIT_PROVIDERS
_GIT_HOSTS = {
    host: web
    for web, provider in GIT_PROVIDERS.items()
    for host in (web, *provider["ssh_hosts"])
}


def split_remote(url: str) -> tuple[str, str]:
    """Host and repo path of a git remote, ("", url) for a local path.

    Handles scheme://[user@]host[:port]/repo and the scp-style
    [user@]host:repo; a trailing .git is dropped.
    """
    url = url.strip().removesuffix(".git")
    if "://" in url:
        host, _, repo = url.split("://", 1)[1].partition("/")
        return host.rsplit("@", 1)[-1].split(":")[0], repo
    head, sep, repo = url.partition(":")
    if sep and "/" not in head:
        return head.rsplit("@", 1)[-1], repo
    return "", url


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

    @property
    def known_host(self) -> bool:
        """True when the remote is on a host of GIT_PROVIDERS."""
        return split_remote(self.remote_url)[0] in _GIT_HOSTS

    def _normalize_remote_url(self) -> str:
        """Web (https) URL of the repository, from any remote form.

        Every URL a registry publishes is fetched over HTTP by the installer,
        so an ssh remote has to be rewritten. Known hosts map to their web
        host through GIT_PROVIDERS; any other ssh host is assumed to serve
        https under the same name, and an http(s) remote is kept as it is.
        """
        if not self.remote_url:
            return ""
        host, repo = split_remote(self.remote_url)
        if host in _GIT_HOSTS:
            return f"https://{_GIT_HOSTS[host]}/{repo}"
        url = self.remote_url.strip().removesuffix(".git")
        if host and not url.startswith(("http://", "https://")):
            return f"https://{host}/{repo}"
        return url

    def _file_url(self, kind: str, relative_path: str, use_commit: bool) -> str:
        """URL of a file at the commit (or branch): kind is view or raw."""
        if not self.remote_url or not self.commit:
            return ""
        ref = self.commit if use_commit else self.branch
        host, repo = split_remote(self.remote_url)
        if host in _GIT_HOSTS:
            template = GIT_PROVIDERS[_GIT_HOSTS[host]][kind]
            return template.format(repo=repo, ref=ref, path=relative_path)
        return f"{self._normalize_remote_url()}/{relative_path}"

    def canonical_url(self, relative_path: str, use_commit: bool = True) -> str:
        """Generate URL to view file in git host (browser).

        Args:
            relative_path: Path relative to the git repo root
            use_commit: If True, use commit hash for reproducibility.
                       If False, use branch name for latest.

        Returns:
            URL to view file in browser
        """
        return self._file_url("view", relative_path, use_commit)

    def raw_url(self, relative_path: str, use_commit: bool = True) -> str:
        """Generate URL to download raw file content.

        Args:
            relative_path: Path relative to the git repo root
            use_commit: If True, use commit hash for reproducibility.
                       If False, use branch name for latest.

        Returns:
            URL to download raw file content
        """
        return self._file_url("raw", relative_path, use_commit)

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
