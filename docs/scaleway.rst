.. _scaleway:

Running on Scaleway
===================

.. image:: /_static/scaleway-logo.svg
   :alt: Scaleway
   :target: https://www.scaleway.com
   :class: provider-logo

`Scaleway <https://www.scaleway.com>`_ is a European cloud provider.
``--queue scaleway`` runs each job on its own ephemeral Scaleway instance and
moves data between jobs as block volume snapshots. This page is the practical
walkthrough: what to set up once, how to warm a workflow up, and what to expect
while a run is in flight.

Three pieces do the work, and they reuse the same code in different roles:

**The warm-up**
    An initial step that uses ``pype profiles build`` with the Scaleway
    :ref:`storage backend <storage_backends>` to build the necessary
    environments and to fetch and store the profile files, such as reference
    genomes, indexes and annotations, specified in the selected profile
    ``.spec`` file. See :ref:`building_profiles` for more detail.

**The coordinator**
    A long lived instance where you run ``pype profiles build`` and
    ``pype pipelines --queue scaleway`` (or ``pype run --queue scaleway``).
    It owns the run directory, the snapshot registry, the SSH keys and the
    poll loop. It never runs snippet payloads itself.

**The workers**
    One instance per job, running ``pype snippets``, created at submit and
    terminated as soon as the job reaches a terminal state. A worker mounts
    what it needs from snapshots, runs one snippet, snapshots its outputs,
    and dies.

The storage half of this is described in :ref:`storage_backends`. This page
covers the operational side.

Everything you have to do by hand lives under one command::

    pype queues scaleway {spawn,save-image,terminate}

``pype queues`` on its own lists the queues that ship such helpers.


Before you start
----------------

**Credentials.** The queue reads the standard Scaleway CLI variables, which you
create in the Scaleway console under Identity and Access Management. Export
them in the shell you work from::

    export SCW_SECRET_KEY=...
    export SCW_DEFAULT_PROJECT_ID=...
    export SCW_DEFAULT_ZONE=fr-par-1

``SCW_SECRET_KEY`` and ``SCW_DEFAULT_ZONE`` are mandatory and every command
fails immediately, naming the missing variable, without them.
``SCW_DEFAULT_PROJECT_ID`` is needed on accounts with more than one project.

**An SSH public key** at ``~/.ssh/id_ed25519.pub`` or ``~/.ssh/id_rsa.pub``.
It is injected into instances you create yourself, so that you can log into
them. The coordinator generates its own throwaway keypair for each run and
uses that for the workers, so your key never reaches them.

**Quota headroom.** A run holds one instance per concurrent job, plus one block
volume per mounted snapshot. The default scratch volume is 100 GB per running
job, against a typical 500 GB block storage quota, so five concurrent jobs is
the practical ceiling before you raise the quota or lower
``SCW_SCRATCH_SIZE_GB``. ``PYPE_MAX_JOBS_IN_QUEUE`` (default 10) caps the
instance count. A quota rejection from the API is not fatal: the job stays
pending and is retried on the next poll.


Step 1: the coordinator instance
--------------------------------

The coordinator has to *be* a Scaleway instance, not your laptop. During the
warm-up the storage backend resolves its own server id from the instance
metadata service and attaches block volumes to itself, and neither works from
outside the platform.

With the credentials exported::

    pype queues scaleway spawn --type DEV1-S --name pype-coordinator

The command boots the instance, waits for SSH, and reports the address to
connect to. If a pre-built worker image exists it boots from that, which is
also what the queue does for workers, so what you get is what a worker gets.
Otherwise it provisions from the base OS and waits for provisioning to finish,
which takes about ten minutes.

Then, on the instance::

    export PATH=/opt/pype-venv/bin:$PATH
    export PYPE_OVERLAY_MODE=scaleway
    export PYPE_DOCKER=singularity
    export PYPE_SINGULARITY_CACHE=/opt/sif
    export PYPE_SNAPSHOT_REGISTRY=/var/lib/pype/snapshot_registry.json
    export PYPE_MODULES=/home/ubuntu/pype_modules/<workflow>

plus the same ``SCW_*`` credentials as above.

``PYPE_MODULES`` matters for more than module discovery. Its basename becomes
the workflow slug in every snapshot name, and the whole directory is rsynced to
each worker, so the workers run the workflow you have on the coordinator rather
than a published copy of it.

Pick the coordinator size for the poll loop, not for the payload. It runs
rsync, SSH polls and API calls, so a small type is enough. It is also the
machine that builds the profile, though, so leave it enough disk and CPU for
container pulls and reference indexing.


Step 2: the worker image
------------------------

A fresh instance needs about ten minutes of provisioning: SingularityCE, a
Python environment and Bio_pype. Paying that on every job is unusable, so
provision once and snapshot the result::

    pype queues scaleway save-image <server-id>

The image is named ``pype-worker-<version>-<image-label>``, for example
``pype-worker-1.0.0-ubuntu_noble``. From then on both ``spawn`` and the queue
find it by name and boot from it in about 30 seconds, skipping provisioning
entirely.

If no matching image exists the queue does not fail. It logs a warning naming
the image it looked for, and falls back to provisioning each worker from the
base OS.

The version in that name comes from ``PYPE_SCW_WORKER_VERSION`` in the queue
module. **Bump it whenever the provisioning script changes**, because the
lookup is by name only, so an image built from an older script would otherwise
keep being used indefinitely.

Saving an image stops the instance when its root volume is on block storage,
and creates the image live when it is on local storage. Either way the
instance is left running afterwards, so remember to terminate it if you only
created it to build the image.


Step 3: warm up the workflow
----------------------------

The warm-up is ``pype profiles build``, run on the coordinator with
``PYPE_OVERLAY_MODE=scaleway``. It turns a profile spec into two things workers
can consume, program snapshots and reference file snapshots, both recorded in
the snapshot registry::

    pype profiles build <profile_spec> --log /var/log/pype/build

What happens, in order:

1. A scratch volume is provisioned and any program snapshots already in the
   registry are restored read only, stacked over the container cache. Already
   staged images therefore appear at their real paths and are not pulled again.
2. Each container pull or conda environment creation is copied to its own
   volume, snapshotted, and registered under the profile and program name.
3. Reference build snippets run in process on the coordinator, in dependency
   order. Each one's outputs are harvested into a snapshot and registered by
   output path.
4. The resulting ``.yaml`` profile is written next to the spec.

The warm-up is resumable and idempotent. Both the skip check and the check
after each step look inside the snapshots rather than at the local filesystem,
where the files do not exist in cloud mode, so re-running the build picks up
where it stopped and logs a ``SKIP`` line per entry that is already built.

Watch the scratch size here. The build writes to a single volume for its whole
duration, so a genome plus its indexes has to fit within
``SCW_SCRATCH_SIZE_GB``.


Step 4: run the pipeline
------------------------

::

    pype pipelines --queue scaleway <pipeline> --log /var/log/pype/run1 \
        --sample-name ... --input ...

Resuming is unchanged, ``pype resume <run_dir>/pipeline_runtime.yaml``. The
working registry is persisted next to ``pipeline_runtime.yaml`` as
``snapshot_registry.json``, so a resumed run still sees the snapshots produced
by the steps that already finished.

.. note::

   The registry built by the warm-up is not carried into a pipeline run
   automatically: a run reads only the registry in its own run directory. Until
   that is wired up, copy the warm-up registry into the run directory as
   ``snapshot_registry.json`` before starting. See `Known limitations`_.


What one job actually does
--------------------------

1. **The instance type is chosen from the snippet's requirements.** The
   cheapest type satisfying the requested cpus, memory and gpus is picked from
   the live catalogue of instance types. There is no partitions config file to
   maintain, unlike SLURM and LSF; ``SCW_SERVER_TYPE`` is only a fallback for
   when the catalogue cannot be read or nothing fits.
2. **Availability is checked before requesting.** A type in shortage leaves the
   job pending for the next cycle instead of failing it. Quota errors behave
   the same way.
3. **Cloud-init carries the job.** The working registry and the environment are
   written to the instance, and the job waits for two markers: provisioning
   finished, and the coordinator finished seeding.
4. **The coordinator seeds the instance over SSH**, rsyncing ``PYPE_HOME``
   (without its logs) and ``PYPE_MODULES``, then signalling that the job may
   start. It signals even if the rsync failed, so a job never hangs forever on
   a seeding problem; it fails on its own terms instead.
5. **Standard output and error are tailed** over SSH into memory, which is what
   the progress display and the compute.bio API read, with no SSH round trip
   per query.
6. **Status is polled over SSH.** Every successful connection also refreshes a
   last seen timestamp, and an instance silent for longer than
   ``SCW_UNRESPONSIVE_TIMEOUT_MINUTES`` (default 30) is failed. The Scaleway
   API state is consulted only as a fallback, during early boot and on
   transient SSH failures.
7. **On a terminal state**, in this order: the log directory is rsynced back,
   the worker's registry is merged into the working registry, any volumes the
   worker left behind are deleted, the instance is terminated and the slot is
   released.

The volume cleanup in step 7 is the safety net that matters for the bill. A
worker records every volume it creates and removes the record when it deletes
it, so whatever remains recorded after the job is a volume the worker failed to
clean up, and the coordinator deletes it. A worker that crashes hard still has
its volumes reclaimed, as long as its logs made it back.


Carbon accounting on cloud workers
----------------------------------

Workers never call the carbon intensity API themselves. Their cache is local to
the instance, so a per instance fetch lock would shed nothing and every
instance would make its own API call. Instead they run as followers and read
what the coordinator gives them: the coordinator seeds its cache when the job
starts, and pushes it again during the status poll whenever its own cache has
actually gained a new value, which happens at most a few times an hour. Without
that second push, a job outliving the hour it started in would price its whole
runtime on one stale value.

For this the coordinator needs ``PYPE_CARBON_COUNTRY`` set to the region it
runs in, otherwise a follower cannot find its region in the cache. See
:ref:`carbon_tracking`.


Knobs
-----

.. list-table::
   :header-rows: 1
   :widths: 34 66

   * - Variable
     - Meaning
   * - ``SCW_SECRET_KEY``
     - Required. API secret key.
   * - ``SCW_DEFAULT_ZONE``
     - Required. For example ``fr-par-1``.
   * - ``SCW_DEFAULT_PROJECT_ID``
     - Optional, but needed on accounts with more than one project.
   * - ``SCW_SERVER_TYPE``
     - Fallback instance type when automatic selection cannot decide, and the
       default for ``spawn``. Default ``DEV1-S``.
   * - ``SCW_IMAGE_LABEL``
     - Base OS label, and part of the worker image name. Default
       ``ubuntu_noble``. The queue and the helpers read the same value, so a
       change applies to both.
   * - ``SCW_SCRATCH_SIZE_GB``
     - Scratch volume per job. Default 100.
   * - ``SCW_UNRESPONSIVE_TIMEOUT_MINUTES``
     - Fail a job whose instance has been unreachable this long. Default 30.
   * - ``PYPE_MAX_JOBS_IN_QUEUE``
     - Maximum concurrent instances. Default 10.
   * - ``PYPE_QUEUE_POLL_INTERVAL``
     - Seconds between poll cycles. Default 15.
   * - ``PYPE_OVERLAY_MODE``
     - Must be ``scaleway`` on the coordinator. Workers get it automatically.
   * - ``PYPE_SNAPSHOT_REGISTRY``
     - Registry path, used by the warm-up on the coordinator and by every
       worker.


Troubleshooting
---------------

**"Pre-built worker image not found".** Expected the first time. Let one
instance provision, then save it with ``pype queues scaleway save-image``. If
you still see it after saving one, the worker version or the image label does
not match the name the queue looks for.

**A job sits pending forever.** It is waiting for one of the two markers of
step 3 above. Log into the instance and check ``/var/log/pype-init.log`` for
provisioning and ``/var/lib/pype/job.log`` for the job itself. If the
coordinator could not reach the instance to seed it, the warning is in the
coordinator's log.

**An instance is unreachable.** Connect from the coordinator rather than from
your own machine: only the coordinator holds the run's throwaway key, and that
key is deleted when the run ends.

**Orphans after a hard kill.** A clean shutdown terminates every instance the
run created, and volumes are reclaimed as described above. A ``kill -9`` on the
coordinator leaves both behind: look in the Scaleway console for instances
named ``pype-wkr-*`` and volumes named ``pype-tmp-*``.

Terminate an instance you created yourself with::

    pype queues scaleway terminate <server-id>

Snapshots outlive the instances that made them, and keep costing. Reference and
program snapshots are meant to persist between runs; result snapshots are not,
so prune the ones you no longer need.


Known limitations
-----------------

- **The warm-up registry is not carried into a pipeline run automatically.** A
  run loads only the registry in its own run directory, so the reference and
  program snapshots from ``pype profiles build`` have to be copied there by
  hand for the workers to see them.
- **Result snapshots are not pruned at the end of a run.** Deleting result
  snapshots while keeping reference ones is intended but not implemented, so
  that cleanup is manual.
- **The scratch volume has a fixed size per job**, rather than one derived from
  the snippet's declared outputs. A step producing more than
  ``SCW_SCRATCH_SIZE_GB`` fills its volume instead of growing it.
