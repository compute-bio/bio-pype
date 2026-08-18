"""What a Scaleway instance carries before anyone logs into it.

The init script builds both roles from one image: a worker, which is driven
entirely by the job script the queue writes, and a coordinator, which is driven
by a person at a shell. The second one is why anything here matters, since the
job script exports its own environment and depends on none of it.

Rebuilding the image after changing the script is a manual step, like every
other step of preparing one; `PYPE_SCW_WORKER_VERSION` is just part of the name.
So these tests check what the script puts on an instance, not that anyone
remembered to bump a number.
"""

import unittest

from pype.pype_modules.queues.scaleway import (
    PYPE_SCW_WORKER_VERSION,
    WORKER_INIT_SCRIPT,
    bootstrap_cloud_init,
    worker_image_name,
)


class TestTheImageName(unittest.TestCase):
    def test_the_version_is_part_of_it(self):
        self.assertIn(
            PYPE_SCW_WORKER_VERSION, worker_image_name("ubuntu_noble")
        )

    def test_the_base_image_label_is_too(self):
        """Two OS bases must not resolve to one name."""
        self.assertNotEqual(
            worker_image_name("ubuntu_noble"), worker_image_name("ubuntu_jammy")
        )


class TestPypeIsUsableOnAnInstance(unittest.TestCase):
    """A coordinator is driven by hand, so `pype` has to just work there."""

    def test_pype_is_on_path_without_any_profile_being_read(self):
        """`ssh host pype ...` is a non-login shell and reads no profile, so a
        PATH entry in profile.d would not be enough."""
        self.assertIn(
            "ln -sf /opt/pype-venv/bin/pype /usr/local/bin/pype",
            WORKER_INIT_SCRIPT,
        )

    def test_the_activate_helper_is_linked_too_but_never_fatally(self):
        """It is a script-file, so an older pype in the venv may not have it."""
        self.assertIn("pype-activate /usr/local/bin/pype-activate", WORKER_INIT_SCRIPT)
        self.assertIn(
            "ln -sf /opt/pype-venv/bin/pype-activate "
            "/usr/local/bin/pype-activate || true",
            WORKER_INIT_SCRIPT,
        )

    def test_the_cloud_backend_is_the_default_for_a_login_shell(self):
        """Without it `pype profiles check` stats the local filesystem, finds
        none of the files (they live in snapshots) and calls a healthy restored
        profile broken."""
        self.assertIn("/etc/profile.d/pype.sh", WORKER_INIT_SCRIPT)
        self.assertIn("export PYPE_OVERLAY_MODE=scaleway", WORKER_INIT_SCRIPT)

    def test_the_image_declares_what_it_installed(self):
        """Installing micromamba and singularity already decides PYPE_CONDA and
        PYPE_DOCKER; leaving them to the operator only invites a mismatch."""
        for setting in (
            "export PYPE_CONDA=micromamba",
            "export PYPE_DOCKER=singularity",
        ):
            self.assertIn(setting, WORKER_INIT_SCRIPT)

    def test_the_sif_cache_is_set_because_its_default_is_the_cwd(self):
        """Unset, `pype profiles build` records whichever directory it ran from
        as the registry's bind_path, and a default value is filtered out of a
        job's command prefix, so nothing would tell a worker about it."""
        self.assertIn("export PYPE_SINGULARITY_CACHE=/opt/sif", WORKER_INIT_SCRIPT)
        self.assertIn("mkdir -p /opt/sif", WORKER_INIT_SCRIPT)

    def test_no_credentials_are_baked_into_the_image(self):
        """The image is generic; keys and zone come from the operator."""
        for secret in ("SCW_SECRET_KEY", "SCW_ACCESS_KEY", "SCW_DEFAULT_ZONE"):
            self.assertNotIn(secret, WORKER_INIT_SCRIPT)


class TestBootstrapCloudInit(unittest.TestCase):
    """`spawn` builds an instance from either the base OS or a prepared image."""

    def test_a_base_os_instance_runs_the_init_script(self):
        config = bootstrap_cloud_init("ssh-ed25519 AAAA test", include_init=True)
        self.assertIn("runcmd:", config)
        self.assertIn("/etc/profile.d/pype.sh", config)

    def test_a_prepared_image_only_needs_the_key(self):
        """Everything else is already baked in, including the two above."""
        config = bootstrap_cloud_init("ssh-ed25519 AAAA test", include_init=False)
        self.assertIn("ssh-ed25519 AAAA test", config)
        self.assertNotIn("runcmd:", config)


if __name__ == "__main__":
    unittest.main()
