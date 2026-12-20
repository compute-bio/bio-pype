##
# cSpell:word pype

"""Tests for the workflow registry.

Covers what publishing writes into a version YAML, how profiles and their
``.yaml.spec`` files are paired, and the command-layer contracts (atom parsing,
cache resolution, install outcomes) that had no coverage at all.
"""

import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from unittest import mock
from argparse import Namespace
from pathlib import Path

import yaml

from pype.registry.commands import _cache_dir, _parse_atom
from pype.registry.database import PackageDatabase
from pype.registry.extractors import SnippetMetadataExtractor
from pype.registry.git_utils import GitInfo
from pype.registry.installer import InstallResult, PackageInstaller
from pype.registry.snippet_registry import SnippetRegistry

PROFILE_YAML = """\
info:
   description: Test profile
   date: 01/01/2026
genome_build: hg38
files:
   genome_fa: /abs/path/to/fasta.fa
   dbsnp_vcf: /abs/path/to/dbsnp.vcf
programs:
   samtools:
      namespace: docker@biocontainers/samtools
      version: v1.7.0_cv4
"""

PROFILE_SPEC = """\
info:
   description: Test profile
   date: 01/01/2026
   arguments:
      ref_dir: Where reference files go
files:
   genome_fa:
      depends_on: []
      build:
         snippet: _download_files
         args:
            --urls: https://example.org/fasta.fa
            --output: "%(ref_dir)s"
            --tmp: "%(tmp)s"
      target:
         results_key: file_0
programs:
   samtools:
      namespace: docker@biocontainers/samtools
      version: v1.7.0_cv4
"""


def git(work_dir, *args):
    """Run git in work_dir, raising with stderr if it fails."""
    result = subprocess.run(
        ["git", "-C", str(work_dir), *args],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        raise AssertionError(f"git {args} failed: {result.stderr}")
    return result.stdout


class WorkflowRepoTestCase(unittest.TestCase):
    """Builds a throwaway workflow module inside a real git repository.

    A real repo is needed rather than a stub: publishing skips untracked files
    and derives every URL and the version string from git.
    """

    profiles: dict = {}

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="pype_registry_test_"))
        cls.repo = cls.tmp / "repo"
        (cls.repo / "wf" / "profiles").mkdir(parents=True)
        git(cls.tmp, "init", "-q", str(cls.repo))
        git(cls.repo, "config", "user.email", "test@pype")
        git(cls.repo, "config", "user.name", "pype test")
        git(cls.repo, "remote", "add", "origin", cls.remote_url())

        for name, content in cls.profiles.items():
            (cls.repo / "wf" / "profiles" / name).write_text(content)

        git(cls.repo, "add", "-A")
        git(cls.repo, "commit", "-qm", "initial")

        cls.registry = SnippetRegistry(str(cls.repo / "wf"))
        cls.manifest = cls.registry.generate_manifest(name="wf")

    @classmethod
    def remote_url(cls):
        return "ssh://git@codeberg.org/org/repo.git"

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def profile(self, name):
        found = [p for p in self.manifest.profiles if p.name == name]
        self.assertEqual(len(found), 1, f"expected one entry named {name}")
        return found[0]


class TestProfileAndSpecArePaired(WorkflowRepoTestCase):
    """A profile and its co-located spec are one entry, not two."""

    profiles = {
        "both.yaml": PROFILE_YAML,
        "both.yaml.spec": PROFILE_SPEC,
        "plain.yaml": PROFILE_YAML,
        "speconly.yaml.spec": PROFILE_SPEC,
    }

    def test_each_profile_appears_once(self):
        names = sorted(p.name for p in self.manifest.profiles)
        self.assertEqual(names, ["both", "plain", "speconly"])

    def test_spec_is_published_alongside_the_profile(self):
        entry = self.profile("both")
        self.assertEqual(entry.path, "profiles/both.yaml")
        self.assertEqual(entry.spec_path, "profiles/both.yaml.spec")
        self.assertTrue(entry.raw_url)
        self.assertTrue(entry.spec_raw_url)

    def test_profile_is_the_metadata_source_when_shipped(self):
        # The spec has no genome_build and its files are build rules, so these
        # values can only have come from the .yaml.
        entry = self.profile("both")
        self.assertEqual(entry.genome_build, "hg38")
        self.assertEqual(
            sorted(entry.provides_vars), ["dbsnp_vcf", "genome_fa"]
        )

    def test_spec_only_package_falls_back_to_the_spec(self):
        entry = self.profile("speconly")
        self.assertEqual(entry.path, "")
        self.assertEqual(entry.spec_path, "profiles/speconly.yaml.spec")
        self.assertFalse(entry.raw_url)
        self.assertTrue(entry.spec_raw_url)
        # ProfileSpec empties .files during build, so this can only come from
        # the spec's own files section.
        self.assertEqual(entry.provides_vars, ["genome_fa"])

    def test_a_plain_profile_carries_no_spec_fields(self):
        entry = self.profile("plain")
        self.assertEqual(entry.spec_path, "")
        self.assertEqual(entry.spec_raw_url, "")
        self.assertEqual(entry.build_arguments, [])

    def test_build_arguments_come_from_the_spec(self):
        # ref_dir and tmp are referenced by the spec but defined nowhere in it,
        # so `pype profiles build` must ask the user for them.
        self.assertEqual(
            self.profile("both").build_arguments, ["ref_dir", "tmp"]
        )
        self.assertEqual(self.profile("plain").build_arguments, [])

    def test_published_dict_omits_empty_spec_fields(self):
        self.assertNotIn("spec_path", self.profile("plain").to_dict())
        self.assertIn("spec_path", self.profile("both").to_dict())

    def test_references_are_gone(self):
        # Replaced by provides_vars, which is declared rather than guessed from
        # a hardcoded keyword list.
        published = self.profile("both").to_dict()
        self.assertNotIn("references", published)
        self.assertIn("provides_vars", published)


class TestUntrackedFilesAreSkipped(WorkflowRepoTestCase):
    """An untracked file would publish a URL that 404s, so it is skipped."""

    profiles = {"tracked.yaml": PROFILE_YAML, "tracked.yaml.spec": PROFILE_SPEC}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Written after the commit, so it is on disk but not in git.
        (cls.repo / "wf" / "profiles" / "untracked.yaml").write_text(
            PROFILE_YAML
        )
        cls.manifest = cls.registry.generate_manifest(name="wf")

    def test_untracked_profile_is_not_published(self):
        names = [p.name for p in self.manifest.profiles]
        self.assertEqual(names, ["tracked"])


class TestSpecOnlyWorkflowStillShipsAProfile(WorkflowRepoTestCase):
    """The case the docs describe: only the spec is committed.

    Before specs were published this produced a package with zero profiles,
    silently, so nothing could be built after install.
    """

    profiles = {"hg38.yaml.spec": PROFILE_SPEC}

    def test_the_spec_is_published(self):
        self.assertEqual(len(self.manifest.profiles), 1)
        entry = self.manifest.profiles[0]
        self.assertEqual(entry.name, "hg38")
        self.assertTrue(entry.spec_raw_url.endswith("hg38.yaml.spec"))


class TestToolsAreNamespaces(unittest.TestCase):
    """Tools are namespaces, not names scanned out of the snippet body."""

    def setUp(self):
        self.extractor = SnippetMetadataExtractor()

    def test_namespaces_are_the_tools(self):
        self.assertEqual(
            self.extractor._extract_tools(["samtools_conda", "bwa"]),
            ["bwa", "samtools_conda"],
        )

    def test_output_is_sorted_and_deduplicated(self):
        # Unordered output made every republish a spurious diff.
        self.assertEqual(
            self.extractor._extract_tools(["b", "a", "b"]), ["a", "b"]
        )

    def test_no_tools_are_invented_from_the_body(self):
        # "star" used to match any snippet whose body contained "start".
        self.assertEqual(self.extractor._extract_tools([]), [])


class TestRemoteUrlNormalization(unittest.TestCase):
    """Every published URL is fetched over HTTP, so ssh remotes must convert."""

    CODEBERG = "https://codeberg.org/org/repo/raw/commit/abc123"
    GITHUB = "https://raw.githubusercontent.com/org/repo/abc123"
    FILE = "wf/profiles/x.yaml"

    def raw(self, remote):
        info = GitInfo(remote_url=remote, commit="abc123", branch="main")
        return info.raw_url(self.FILE)

    def test_ssh_url_form(self):
        self.assertEqual(
            self.raw("ssh://git@codeberg.org/org/repo.git"),
            f"{self.CODEBERG}/{self.FILE}",
        )

    def test_ssh_url_with_explicit_port(self):
        self.assertEqual(
            self.raw("ssh://git@codeberg.org:22/org/repo.git"),
            f"{self.CODEBERG}/{self.FILE}",
        )

    def test_scp_style_form(self):
        self.assertEqual(
            self.raw("git@codeberg.org:org/repo.git"),
            f"{self.CODEBERG}/{self.FILE}",
        )

    def test_https_form_is_unchanged(self):
        self.assertEqual(
            self.raw("https://codeberg.org/org/repo.git"),
            f"{self.CODEBERG}/{self.FILE}",
        )

    def test_github_uses_the_raw_domain(self):
        self.assertEqual(
            self.raw("git@github.com:org/repo.git"),
            f"{self.GITHUB}/{self.FILE}",
        )

    def test_no_remote_yields_no_url(self):
        self.assertEqual(self.raw(""), "")

    def test_ssh_hosts_of_known_providers_map_to_the_web_host(self):
        # ssh.bitbucket.org serves ssh only: https on it never answers
        bitbucket = f"https://bitbucket.org/org/repo/raw/abc123/{self.FILE}"
        for remote in (
            "git@ssh.bitbucket.org:org/repo.git",
            "git@bitbucket.org:org/repo.git",
        ):
            self.assertEqual(self.raw(remote), bitbucket)
        self.assertEqual(
            self.raw("ssh://git@ssh.github.com:443/org/repo.git"),
            f"{self.GITHUB}/{self.FILE}",
        )
        self.assertEqual(
            self.raw("ssh://git@altssh.gitlab.com:443/org/repo.git"),
            f"https://gitlab.com/org/repo/-/raw/abc123/{self.FILE}",
        )

    def test_view_urls_follow_the_provider(self):
        expected = {
            "git@ssh.bitbucket.org:org/repo.git": "https://bitbucket.org/org/repo/src/abc123/",
            "git@github.com:org/repo.git": "https://github.com/org/repo/blob/abc123/",
            "git@gitlab.com:org/repo.git": "https://gitlab.com/org/repo/-/blob/abc123/",
            "git@codeberg.org:org/repo.git": "https://codeberg.org/org/repo/src/commit/abc123/",
        }
        for remote, prefix in expected.items():
            info = GitInfo(remote_url=remote, commit="abc123", branch="main")
            self.assertEqual(info.canonical_url(self.FILE), prefix + self.FILE)

    def test_https_remote_with_a_user_drops_it(self):
        self.assertEqual(
            self.raw("https://me@bitbucket.org/org/repo.git"),
            f"https://bitbucket.org/org/repo/raw/abc123/{self.FILE}",
        )

    def test_provider_is_the_host_not_a_word_in_the_path(self):
        self.assertEqual(
            self.raw("git@codeberg.org:org/github-mirror.git"),
            f"https://codeberg.org/org/github-mirror/raw/commit/abc123/{self.FILE}",
        )

    def test_unknown_hosts_keep_the_generic_url(self):
        for remote, base in (
            ("git@git.example.org:org/repo.git", "https://git.example.org/org/repo"),
            ("https://git.example.org/org/repo.git", "https://git.example.org/org/repo"),
            ("/srv/git/repo.git", "/srv/git/repo"),
        ):
            info = GitInfo(remote_url=remote, commit="abc123", branch="main")
            self.assertFalse(info.known_host)
            self.assertEqual(info.raw_url(self.FILE), f"{base}/{self.FILE}")


class TestAtomParsing(unittest.TestCase):
    """registry::category/name==version, with every part optional but name."""

    def test_bare_name(self):
        self.assertEqual(_parse_atom("qc"), ("", "", "qc", ""))

    def test_name_and_version(self):
        self.assertEqual(
            _parse_atom("qc==2026.01.01-1"), ("", "", "qc", "2026.01.01-1")
        )

    def test_category_qualified(self):
        self.assertEqual(
            _parse_atom("sci-genomics/qc==1"), ("", "sci-genomics", "qc", "1")
        )

    def test_fully_qualified(self):
        self.assertEqual(
            _parse_atom("myreg::sci-genomics/qc==1"),
            ("myreg", "sci-genomics", "qc", "1"),
        )


class TestCacheDirResolution(unittest.TestCase):
    """--cache used to parse and then be ignored by every handler."""

    def test_explicit_argument_wins(self):
        args = Namespace(cache="/from/flag")
        self.assertEqual(_cache_dir("/explicit", args), Path("/explicit"))

    def test_cache_flag_is_honoured(self):
        args = Namespace(cache="/from/flag")
        self.assertEqual(_cache_dir(None, args), Path("/from/flag"))

    def test_falls_back_without_a_flag(self):
        resolved = _cache_dir(None, Namespace(cache=None))
        self.assertEqual(resolved.name, "cache")


class TestInstallOutcomes(unittest.TestCase):
    """Already-installed is a success with nothing to do, never a failure."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pype_install_test_"))
        self.db = PackageDatabase(self.tmp / "db" / "installed.db")
        self.installer = PackageInstaller(self.tmp, self.db)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def metadata(self):
        return {"workflow": {"name": "wf"}, "source": {}}

    def test_reinstalling_the_same_version_is_not_a_failure(self):
        self.db.install_package(
            name="wf", category="cat", registry_name="reg", version="1.0"
        )
        result = self.installer.install(
            self.metadata(), "1.0", category="cat", registry_name="reg"
        )
        self.assertIs(result, InstallResult.ALREADY_INSTALLED)
        self.assertIsNot(result, InstallResult.FAILED)

    def test_missing_package_name_is_a_failure(self):
        self.assertIs(
            self.installer.install({"workflow": {}}, "1.0"),
            InstallResult.FAILED,
        )

    def test_a_package_with_no_files_installs(self):
        result = self.installer.install(
            self.metadata(), "1.0", category="cat", registry_name="reg"
        )
        self.assertIs(result, InstallResult.INSTALLED)
        self.assertEqual(self.db.get_package("wf")["version"], "1.0")


class TestPublishedVersionYaml(WorkflowRepoTestCase):
    """The version YAML a developer publishes and an installer consumes."""

    profiles = {"hg38.yaml": PROFILE_YAML, "hg38.yaml.spec": PROFILE_SPEC}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from pype.registry.builder import RegistryBuilder

        cls.registry_root = cls.tmp / "registry"
        builder = RegistryBuilder(cls.registry_root)
        builder.generate_repo_yaml(name="testreg")
        (cls.repo / "wf" / "metadata.yaml").write_text(
            "maintainer: A Maintainer <a@example.org>\n"
            "repository: https://example.org/org/repo\n"
            "icon: https://example.org/wf.svg\n"
        )
        with cls().assertLogs("pype.registry.builder", "WARNING") as logs:
            cls.package_dir = builder.publish(
                cls.repo / "wf", cls.registry_root / "sci-test" / "wf"
            )
        cls.warnings = "\n".join(logs.output)
        version_file = next(cls.package_dir.glob("wf-*.yaml"))
        cls.data = yaml.safe_load(version_file.read_text())

    def test_both_files_are_hashed(self):
        entry = self.data["profiles"][0]
        self.assertIn("content", entry["hashes"])
        self.assertIn("spec", entry["hashes"])

    def test_urls_are_fetchable_over_http(self):
        entry = self.data["profiles"][0]
        for key in ("raw_url", "spec_raw_url"):
            self.assertTrue(
                entry[key].startswith("https://"),
                f"{key} is not an http url: {entry[key]}",
            )

    def test_manifest_records_the_version(self):
        manifest = yaml.safe_load(
            (self.package_dir / "manifest.yaml").read_text()
        )
        self.assertEqual(manifest["name"], "wf")
        self.assertEqual(manifest["category"], "sci-test")
        self.assertEqual(len(manifest["versions"]), 1)
        self.assertEqual(manifest["latest"], manifest["versions"][0])

    def test_missing_metadata_is_reported(self):
        self.assertIn("description, homepage, tags not set", self.warnings)

    def test_metadata_is_published_as_given(self):
        manifest = yaml.safe_load(
            (self.package_dir / "manifest.yaml").read_text()
        )
        for doc in (self.data["workflow"], manifest):
            self.assertEqual(doc["repository"], "https://example.org/org/repo")
            self.assertEqual(doc["icon"], "https://example.org/wf.svg")
            self.assertEqual(doc["maintainer"], "A Maintainer <a@example.org>")


if __name__ == "__main__":
    unittest.main()


class TestUnderscoreAndQueuesArePublished(WorkflowRepoTestCase):
    """`_name` only hides from listings; queue modules ship like profiles."""

    profiles = {"_hidden.yaml": PROFILE_YAML}

    @classmethod
    def setUpClass(cls):
        # Files must exist before the base class commits them.
        super().setUpClass()
        queues = cls.repo / "wf" / "queues"
        (queues / "__pycache__").mkdir(parents=True)
        (queues / "mine.py").write_text("# queue\n")
        (queues / "__init__.py").write_text("")
        (queues / "__pycache__" / "mine.pyc").write_text("x")
        git(cls.repo, "add", "-Af")
        git(cls.repo, "commit", "-qm", "queues")
        cls.registry = SnippetRegistry(str(cls.repo / "wf"))
        cls.manifest = cls.registry.generate_manifest(name="wf")

    def test_underscore_profile_is_published(self):
        self.assertEqual([p.name for p in self.manifest.profiles], ["_hidden"])

    def test_queue_is_published_without_init_or_cache(self):
        self.assertEqual([q.name for q in self.manifest.queues], ["mine"])
        self.assertTrue(self.manifest.queues[0].raw_url.endswith("mine.py"))


class TestDownloadTimesOut(unittest.TestCase):
    def test_a_server_that_never_answers_fails_instead_of_hanging(self):
        # accepts the connection (listen backlog) but never replies
        server = socket.socket()
        self.addCleanup(server.close)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        url = f"http://127.0.0.1:{server.getsockname()[1]}/file.md"

        tmp = Path(tempfile.mkdtemp(prefix="pype_install_test_"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        installer = PackageInstaller(
            tmp, PackageDatabase(tmp / "db" / "installed.db")
        )
        start = time.monotonic()
        with mock.patch("pype.registry.installer.DOWNLOAD_TIMEOUT", 0.5):
            ok = installer._download_file(url, tmp / "file.md", retries=1)
        self.assertFalse(ok)
        self.assertLess(time.monotonic() - start, 10)
        self.assertFalse((tmp / "file.md").exists())


class TestInstallFetchesQueues(unittest.TestCase):
    def test_queue_lands_in_the_version_dir(self):
        tmp = Path(tempfile.mkdtemp(prefix="pype_install_test_"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        installer = PackageInstaller(
            tmp, PackageDatabase(tmp / "db" / "installed.db")
        )
        installer._download_file = lambda url, dest: dest.write_text("q") or True
        metadata = {
            "workflow": {"name": "wf"},
            "source": {},
            "queues": [
                {"name": "mine", "path": "queues/mine.py", "raw_url": "u"}
            ],
        }
        result = installer.install(
            metadata, "1.0", category="cat", registry_name="reg"
        )
        self.assertIs(result, InstallResult.INSTALLED)
        found = list(tmp.rglob("queues/mine.py"))
        self.assertEqual(len(found), 1)
