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
walkthrough: what to set up once, how to warm a workflow up, what to expect
while a run is in flight, and how to get the results out afterwards.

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
    One instance per job, running ``pype snippets``. A worker mounts what it
    needs from snapshots, runs one snippet and snapshots its outputs. A failed
    job's instance is terminated at once; after a successful one it is kept for
    the next job while its first, always billed hour lasts (see
    :ref:`scaleway_reuse`), then terminated. The iterations of a batch step
    share a few instances that keep their inputs attached (see
    :ref:`scaleway_batches`).

The storage half of this is described in :ref:`storage_backends`. This page
covers the operational side.

Everything you have to do by hand lives under one command::

    pype queues scaleway {spawn,save-image,save-registry,restore-registry,
                          check-registry,compact,harvest-results,
                          instances,volumes,snapshots,
                          terminate,delete-volume,delete-snapshot}
                          Companion scripts for the Scaleway queue

                          positional arguments:

                          Setting up:
                            save-image       Snapshot a prepared instance as the pre-built worker image
                            spawn            Create an instance to use as coordinator or to prepare a worker image

                          Results and storage:
                            compact          Merge the registry's sub-floor snapshots, recovering the minimum-snapshot-size waste. Run on the
                                             coordinator.
                            harvest-results  Upload a run's declared final outputs to Object Storage. Safe to run on an unfinished run: it collects the
                                             finals of the steps that succeeded so far.

                          Profile registry:
                            check-registry   Report registry entries whose snapshot is gone. Exits non-zero if a program is missing.
                            restore-registry Find a saved profile registry by tag and write it to PYPE_SNAPSHOT_REGISTRY, with the workflow modules it
                                             carries, and point PYPE_MODULES at them in pype's config file. Run on a fresh coordinator.
                            save-registry    Snapshot the profile registry so a future coordinator can adopt this profile without rebuilding it. Run on
                                             the coordinator, after compact.

                          Inspecting (read-only):
                            instances        List pype worker instances (read-only)
                            snapshots        List pype snapshots (read-only)
                            volumes          List pype block volumes (read-only)

                          Reclaiming (destructive):
                            delete-snapshot  Delete snapshots by id
                            delete-volume    Delete volumes by id
                            terminate        Terminate instances by id. These may include workers of a running pipeline: list them first and pass only
                                             ids you know are idle.


``pype queues`` on its own lists the queues that ship such helpers, and
``pype queues scaleway <verb> --help`` documents each one.


Before you start
----------------

**Credentials.** The queue reads the standard Scaleway CLI variables, which you
create in the Scaleway console under Identity and Access Management. Export
them in the shell you work from::

    export SCW_SECRET_KEY=...
    export SCW_ACCESS_KEY=...
    export SCW_DEFAULT_PROJECT_ID=...
    export SCW_DEFAULT_ZONE=fr-par-1

``SCW_SECRET_KEY`` and ``SCW_DEFAULT_ZONE`` are mandatory and every command
fails immediately, naming the missing variable, without them.
``SCW_DEFAULT_PROJECT_ID`` is needed on accounts with more than one project.
``SCW_ACCESS_KEY`` is used only by ``harvest-results``, which uploads to Object
Storage; everything else needs the secret key alone.

.. note::

   Object Storage is *regional* where the compute queue is *zonal*. A queue in
   ``fr-par-1`` uploads to the ``fr-par`` region, and the queue reduces the zone
   to its region for you. ``SCW_DEFAULT_ORGANIZATION_ID`` is read by the
   Scaleway CLI but not by pype, so exporting it is harmless and not required.

**An SSH public key** at ``~/.ssh/id_ed25519.pub`` or ``~/.ssh/id_rsa.pub``.
It is injected into instances you create yourself, so that you can log into
them. The coordinator generates its own throwaway keypair for each run and
uses that for the workers, so your key never reaches them.

**Quota headroom.** Two project quotas bound a run, and the queue checks both
before it creates anything. ``PYPE_MAX_JOBS_IN_QUEUE`` (default 8) caps the
instance count. ``SCW_VOLUME_QUOTA_GB`` (default 3000) is the block storage
quota, in GB of provisioned volumes: tell the queue what your project's
actually is, because it is not read from the API. A job whose volumes would not
fit stays pending, with no instance created, until running jobs release
storage; see `The storage ledger`_. A surplus of ready jobs therefore waits on
the coordinator rather than on booted, billed workers.

What one job holds is larger than its scratch volume: every snapshot it reads
is restored to a volume of its own, on every instance that reads it. A step
scattered over eleven instances restores eleven copies of its input, which is
how a 99 GB BAM filled a 3 TB quota on the run that prompted this design.

**Size the scratch volume for the step, not for the site.** This is the
setting that most repays a moment's thought, because it is the one resource
multiplied by *both* concurrency and duration. A snippet states its own in its
requirements, beside ``ncpu`` and ``mem``::

    ## requirements

    ```yaml
    ncpu: 2
    time: '24:00:00'
    mem: 8gb
    scratch_gb: 50
    ```

``SCW_SCRATCH_SIZE_GB`` (default 100) is what a snippet without ``scratch_gb``
gets. It is read from the environment on each submission, so it belongs beside
the pipeline invocation rather than in a config file. A scatter step that
writes a few megabytes should say so: the default on each of its iterations is
what fills a quota.

Get it wrong in either direction and it costs you. Too large and you pay for
storage nobody writes to, and you may hit the block storage quota before the
job cap. Too small and the volume fills partway through, the writing tool dies
with ``No space left on device``, and the partial output is discarded; on a
step that has already run for hours that is far more expensive than the volume
would have been. A small workflow may be happy with 1 GB where an alignment
against a full reference needs 200 GB or more.

.. note::

   Scaleway bills each resource for `a minimum of 60 minutes
   <https://www.scaleway.com/en/docs/billing/faq/>`_, counting each
   uninterrupted start-to-stop period as one resource. Instances, volumes and
   snapshots are all covered. It is worth knowing rather than worth designing
   around: on small instance types a step that runs for two minutes still bills
   an hour, which is negligible, and on GPU types it is not. Note also that
   Scaleway's savings plans do not apply to H100, L40S, L4, RENDER or POP-WIN.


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
That takes under a minute. Otherwise it provisions from the base OS and waits
for provisioning to finish, which takes about nine minutes.

Then, on the instance, **only your own credentials are left to set**::

    export SCW_SECRET_KEY=...
    export SCW_ACCESS_KEY=...
    export SCW_DEFAULT_PROJECT_ID=...
    export SCW_DEFAULT_ZONE=fr-par-1

Everything else is a property of the image, which sets it in
``/etc/profile.d/pype.sh``:

.. list-table::
   :header-rows: 1
   :widths: 34 66

   * - Set by the image
     - Why it is not left to you
   * - ``PYPE_OVERLAY_MODE=scaleway``
     - Selects the snapshot-backed :ref:`storage backend <storage_backends>`.
   * - ``PYPE_SINGULARITY_CACHE=/opt/sif``
     - A directory the init script creates. Unset, it defaults to the current
       working directory, and a profile build would record whichever directory
       it happened to run from as the registry's bind path.
   * - ``PYPE_CONDA=micromamba``
     - micromamba is what the image installs.
   * - ``PYPE_DOCKER=singularity``
     - SingularityCE is what the image installs.

``pype`` itself is symlinked into ``/usr/local/bin``, so it is on ``PATH`` for
a login shell and for a non-login ``ssh host pype ...`` alike, with no
``PATH`` export and no virtualenv activation. ``PYPE_SNAPSHOT_REGISTRY``
defaults to ``/var/lib/pype/snapshot_registry.json`` and only needs setting if
you want it somewhere else.

.. warning::

   ``PYPE_OVERLAY_MODE`` matters for more than execution.
   ``pype profiles check`` asks the storage backend where the files are, so
   with it set the check resolves through the snapshot registry and a pass
   means the profile and the registry are the pair that was built. With it
   unset the same command stats the local filesystem, finds none of the files
   because they live inside snapshots, and reports a perfectly healthy profile
   as broken. If you need to
   run something unrelated on that box, override it for the one command:
   ``PYPE_OVERLAY_MODE=direct pype ...``.

Pick the coordinator size for the poll loop, not for the payload. It runs
rsync, SSH polls and API calls, so a small type is enough. It is also the
machine that builds the profile, though, so leave it enough disk and CPU for
container pulls and reference indexing.


Step 2: the worker image
------------------------

A fresh instance needs about nine minutes of provisioning: SingularityCE,
micromamba, rclone, a Python environment and Bio-Pype. Paying that on every job
is unusable, so provision once and snapshot the result::

    pype queues scaleway save-image <server-id>

The image is named ``pype-worker-<version>-<image-label>``, for example
``pype-worker-1.0.0-ubuntu_noble``. From then on both ``spawn`` and the queue
find it by name and boot from it in well under a minute, skipping provisioning
entirely.

If no matching image exists the queue does not fail. It logs a warning naming
the image it looked for, and falls back to provisioning each worker from the
base OS.

Saving an image stops the instance when its root volume is on block storage,
and creates the image live when it is on local storage. Either way the
instance is left running afterwards, so remember to terminate it if you only
created it to build the image.

Rebuilding an image
^^^^^^^^^^^^^^^^^^^

Three things to know, because each has caused a confusing run:

- The version in the image name comes from ``PYPE_SCW_WORKER_VERSION``, a
  constant in the queue module. It is a *name*, not a cache key: bump it by
  hand when there is a release worth naming, not on every edit of the
  provisioning script. Rebuilding after a script change is a manual step like
  every other step of preparing an image.
- The lookup takes the **first private image with that exact name**, so if you
  rebuild without bumping the version you must delete the old image or it keeps
  winning.
- The Bio-Pype virtualenv is installed at build time and never updated
  afterwards. An image left unrebuilt runs an older pype than its coordinator.
  The symptom is subtle rather than loud: a workflow that runs fine but records
  no output sizes, after which runtime compaction correctly declines to do
  anything and says so once per run.


Step 3: warm up the workflow
----------------------------

The warm-up is ``pype profiles build``, run on the coordinator. It turns a
profile spec into two things workers can consume, program snapshots and
reference file snapshots, both recorded in the snapshot registry.

Get the workflow onto the coordinator first. From the registry::

    pype registry sync <registry-url>
    pype registry install "${WORKFLOW}==${VERSION}"
    source pype-activate "${WORKFLOW}==${VERSION}"

or by pointing ``PYPE_MODULES`` at a checkout, which is the normal thing to do
while developing a workflow. Either way ``PYPE_MODULES`` matters for more than
module discovery: its basename becomes the workflow slug in every snapshot
name, and the whole directory is rsynced to each worker, so the workers run the
workflow you have on the coordinator rather than a published copy of it.

Then::

    pype profiles build ${PROFILE} \
        --models_dir /home/ubuntu/models \
        --conda_envs /home/ubuntu/conda_envs \
        --tmp /tmp

What happens, in order:

1. A scratch volume is provisioned and any program snapshots already in the
   registry are restored read only, stacked over the container cache. Already
   staged images therefore appear at their real paths and are not pulled again.
2. Each container pull or conda environment creation is copied to its own
   volume, snapshotted, and registered under the profile and program name.
3. Reference build snippets run in process on the coordinator, in dependency
   order. Each one's outputs are harvested into a snapshot and registered by
   output path.
4. The resulting ``.yaml`` profile is written next to the spec, and checked.

The warm-up is resumable and idempotent. Both the skip check and the check
after each step look inside the snapshots rather than at the local filesystem,
where the files do not exist in cloud mode, so re-running the build picks up
where it stopped and logs a ``SKIP`` line per entry that is already built.

Watch the scratch size here. The build writes to a single volume for its whole
duration, so a genome plus its indexes has to fit within
``SCW_SCRATCH_SIZE_GB``.

Then compact and save
^^^^^^^^^^^^^^^^^^^^^

A build leaves one snapshot per program and per reference output, and Scaleway
bills a **1 GB floor per snapshot** whatever it holds. Merging them is worth
doing once, at the end of the build::

    pype queues scaleway compact

It merges only the snapshots below the floor, since a larger one wastes
nothing, packs them into bins of ``--bin-size-gb`` (2 GB by default), rewrites
the registry to point at the merged snapshots, and only then deletes the
originals. ``--dry-run`` reports what it would do; ``--keep-originals``
rewrites the registry without deleting anything, so you can check first.

``compact --single`` goes further and merges the whole registry into one
snapshot, whatever the sizes. It trades storage for attachments: every job then
restores the entire profile, but attaches one volume for it instead of one per
program and reference file, and an instance takes only 16. Worth it when a step
reads several reference files, which on a genome profile is most of them. Run
it again if it reports a remainder, since one pass merges only as many
snapshots as the coordinator can attach at once.

Finally, save the registry itself, which is the subject of the next section::

    pype queues scaleway save-registry \
      --workflow ${WORKFLOW} --profile ${PROFILE} --version ${VERSION}


Step 4: moving a workflow between coordinators
----------------------------------------------

The snapshot registry is the only map from a path to the snapshot holding its
bytes. It lives on the coordinator's disk, so losing that instance leaves the
snapshots intact and unfindable: they still bill, nothing can name them, and
the only recovery is a full profile rebuild.

``save-registry`` puts the registry in a snapshot of its own, tagged so it can
be found again, together with the workflow modules it describes. It cannot live
inside a snapshot it describes, because a snapshot's id does not exist until
the snapshot does; a separate one only *references* the program snapshots, so
it stores the registry file verbatim. The workflow travels with it because a
coordinator holding only the registry reports the workflow as not installed.

On a fresh coordinator::

    pype queues scaleway restore-registry \
      --workflow ${WORKFLOW} --profile ${PROFILE} --version ${VERSION}

This writes the registry to ``PYPE_SNAPSHOT_REGISTRY``, restores the workflow
modules, and writes ``PYPE_MODULES`` **into pype's config file**
(``PYPE_HOME/config``) so that it holds for every shell, for a non-login
``ssh host pype ...``, and for a resume submitted as a job, where an export
would have to be repeated each time. ``--force`` replaces a non-empty modules
directory. The one thing it reports rather than does is an *exported*
``PYPE_MODULES`` that disagrees, since the environment beats the config file.

``--print-modules-path`` puts the restored path alone on stdout, with every log
line on stderr::

    PYPE_MODULES=$(pype queues scaleway restore-registry ... \
                     --print-modules-path)

Use a plain assignment, not ``export X=$(cmd)``: the latter returns
``export``'s exit status, so a failed restore would silently set an empty
value.

Checking a registry
^^^^^^^^^^^^^^^^^^^

::

    pype queues scaleway check-registry

reports registry entries whose snapshot is gone, and exits non-zero if a
program is missing. It is a cheap existence check. The stronger check is
``pype profiles check <profile> --programs``, which builds a real command and
runs it inside the namespace, so it catches an edited profile against an older
build rather than only a deleted snapshot. It depends entirely on
``PYPE_OVERLAY_MODE`` being set, which is why the image sets it.


Step 5: run the pipeline
------------------------

::

    pype --profile ${PROFILE} run --queue scaleway \
        --run-name "my run" --log /home/ubuntu/logs <pipeline> \
        --input ...

or the equivalent ``pype pipelines --queue scaleway``. Resuming is unchanged,
``pype resume <run_dir>/pipeline_runtime.yaml``.

Two registries are in play and the queue merges them for you. The durable one
at ``PYPE_SNAPSHOT_REGISTRY`` is what the warm-up produced; a run-local
``snapshot_registry.json`` next to ``pipeline_runtime.yaml`` accumulates this
run's own outputs and is per run, so concurrent pipelines cannot collide. The
run reads the merged view and the run-local file wins, being newer. A resumed
run therefore still sees both the profile's snapshots and those produced by the
steps that already finished.

A run never rewrites the durable registry, and its compaction is kept off the
snapshots that registry owns. See `Storage while a run is in flight`_.


What one job actually does
--------------------------

0. **Storage is checked first.** The job's volumes are estimated and it is
   submitted only if they fit under the project quota; otherwise it stays
   pending and nothing below happens yet. See `The storage ledger`_.
1. **The instance type is chosen from the snippet's requirements.** The
   cheapest type satisfying the requested cpus, memory and gpus is picked from
   the live catalogue of instance types. There is no partitions config file to
   maintain, unlike SLURM and LSF; ``SCW_SERVER_TYPE`` is only a fallback for
   when the catalogue cannot be read or nothing fits.
2. **Availability is checked before requesting.** A type in shortage leaves the
   job pending for the next cycle instead of failing it. Quota errors behave
   the same way.
3. **Cloud-init carries the job.** The merged registry and the environment are
   written to the instance, and the job waits for two markers: provisioning
   finished, and the coordinator finished seeding.
4. **The coordinator seeds the instance over SSH**, rsyncing ``PYPE_HOME``
   (without its logs) and the workflow modules, then signalling that the job may
   start. Both go to the **coordinator's own absolute paths**, not translated
   ones: coordinator and worker are the same image and the same ``ubuntu`` user,
   so a path is reproducible verbatim, and a translation is only a way for the
   two halves to disagree. The coordinator signals even if the rsync failed, so
   a job never hangs forever on a seeding problem; it fails on its own terms
   instead.
5. **Inputs are mounted, within a ceiling.** A Scaleway instance takes at most
   16 attached volumes, root included, and a snippet needs one per distinct
   input snapshot plus one for its program, one scratch and one more while it
   stages its outputs. A step fanning in from many producers would exceed that,
   so the queue keeps the largest input snapshots on volumes of their own and
   copies the rest into a single consolidated volume, one at a time, holding two
   slots at any moment however many there are. The largest keep their own volume
   because what gets copied should be the cheapest data to copy.
6. **Standard output and error are tailed** over SSH into memory, which is what
   the progress display and the compute.bio API read, with no SSH round trip
   per query. The same poll carries back the job's resource samples, so a cloud
   job has a live resource timeline like any other.
7. **Status is polled over SSH.** Connections are multiplexed over one control
   socket per instance, so a poll cycle is not one fresh handshake per instance
   against hosts that have just booted. Every successful connection refreshes a
   last seen timestamp, and an instance silent for longer than
   ``SCW_UNRESPONSIVE_TIMEOUT_MINUTES`` (default 30) is failed. Scaleway is
   asked first, so the failure message distinguishes an instance that is
   ``error`` or ``stopped`` from one still reporting ``running``, which means an
   sshd or network fault. Either way a job whose exit code can never be read is
   not a running job.
8. **On a terminal state**, in this order: the log directory is rsynced back,
   the worker's registry is merged into the working registry, any volumes the
   worker left behind are deleted, and the instance is either kept for reuse
   or terminated and its slot released.

A worker detaches and deletes every volume it created when its snippet ends,
whether it succeeded or not: a detached volume still counts against the quota,
and nothing else would know to remove it. The one exception is a batch lane,
which keeps its inputs for the next iteration (see :ref:`scaleway_batches`).

The volume cleanup in step 8 is the safety net that matters for the bill. A
worker records every volume it creates and removes the record when it deletes
it, so whatever remains recorded after the job is a volume the worker failed to
clean up, and the coordinator deletes it. A worker that crashes hard still has
its volumes reclaimed, as long as its logs made it back.

.. _scaleway_reuse:

Reusing instances
^^^^^^^^^^^^^^^^^

Scaleway bills an instance for its first hour whether or not it runs anything,
and per minute after that. When a job completes, its instance is therefore kept
idle rather than terminated, as long as at least three minutes of that hour
remain and the job left no volume attached. A failed, cancelled or rejected job
always terminates its instance, since its state cannot be trusted.

A ready job first looks for an idle instance that can run it: the smallest one
by price whose cores, memory and GPUs cover the request. A GPU job only takes a
GPU instance and a CPU job never takes one. If none fits, a new instance is
created as usual. An idle instance still holds one of the
``PYPE_MAX_JOBS_IN_QUEUE`` slots, so when the cap is full and nothing idle fits,
the idle instance closest to the end of its hour is terminated to make room.
Idle instances past their hour are terminated on the next poll cycle, and all
of them when the run ends.

Reuse hands the instance a fresh job script and the current snapshot registry.
Because the snapshot registry and carbon cache are refreshed, a reused job sees
everything a new instance would.

Every job, on a new or a reused instance, is given the cores and memory of the
instance it runs on: ``ncpu`` is raised to the instance's core count and
``mem`` to its RAM, in the job's ``PYPE_SNIPPET_REQUIREMENTS``. A
request is never lowered, ``gpu`` is left as asked, and the requirements stored
in the runtime are unchanged. A snippet that sizes threads or heap from its
requirements therefore uses the whole instance, which also means its thread
count depends on the instance type that happened to run it.

``SCW_INSTANCE_REUSE_TTL_S`` (default 3600) is the length of the window;
``0`` turns reuse off and restores one instance per job.

By default only a job that succeeded leaves its instance for reuse.
``SCW_REUSE_AFTER_FAILURE=1`` (also ``true`` or ``yes``) extends that to a job
whose own command exited nonzero, so rerunning after fixing a profile does not
pay for a new first hour. An instance that stopped answering or was rejected
after a clean exit is always terminated.

.. _scaleway_batches:

Batch steps: lanes
^^^^^^^^^^^^^^^^^^

.. note::

   Lanes, the batch merge and the storage ledger are new and have not been
   validated on a live run yet. Treat this section as the intended behaviour.

The iterations of a ``batch_snippet`` step usually read the same inputs, and a
volume attaches to one instance at a time. One instance per iteration therefore
means one restored copy of those inputs per iteration. Instead, a batch runs on
a few instances, its *lanes*. An instance that completes an iteration is kept
for the next one of the same batch and leaves the snapshots it restored
attached, so that iteration restores nothing. Only its own batch can claim a
lane, and it does so before taking any other idle instance.

**How many lanes is not a setting.** To first order it does not change the
cost: five lanes for one hour and one lane for five hours are the same
instance-minutes and the same GB-hours of restored inputs. What an extra lane
can waste is the rest of its first, always billed hour. So the first lane is
always opened, and each further one only when it would fill that hour, either
with its even share of the pending iterations or with a single iteration that
long. The duration used is what the run has observed: the mean of the
iterations that finished, or, before any has, how long the first has been
running. The requested walltime is never used, since it is a ceiling chosen to
avoid a scheduler's kill.

In practice a batch starts on one lane and ramps up within minutes if its
iterations are long: with 19 pending, a first iteration still running after
about seven minutes justifies a second lane. A batch of twenty two-minute
iterations stays on one lane, which is right, because it is forty minutes of
work. The instance cap and the storage quota bound the rest, and ready jobs
that are not part of a batch are submitted before iterations, since a batch
always has its lanes to progress on.

A lane is kept past its paid hour while its batch has iterations pending. An
idle one past that hour is terminated after two minutes if nothing claims it,
which is the case of iterations waiting on something else. When the batch has
nothing left, the lane's kept volumes are removed and it becomes an ordinary
idle instance, or is terminated if they cannot be removed cleanly.

Inputs that differ per iteration, one sample each for instance, are released
when the next iteration does not read them, so a lane does not accumulate a
volume per finished iteration. Such a batch still saves the reference and
program restores.

**When the batch finishes, its outputs become one snapshot.** Each iteration
harvests its own snapshot as usual. When the last one completes, and before the
step that gathers them is submitted, the coordinator merges them. The gather
step then attaches one volume, not one per iteration, so the 16 volume ceiling
no longer depends on the width of a scatter. The merge is skipped, leaving the
snapshots as they are, if an iteration failed, if a running job depends on the
batch, or if the quota has no room for the copy; a wide fan-in is then handled
on the worker as described in step 5 above.

Lanes follow instance reuse: ``SCW_INSTANCE_REUSE_TTL_S=0`` turns both off.

Why a failed log rsync fails the job
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

On this backend a registry entry **is** an output's address: the file lives
inside a snapshot and nothing can reach it by path. Those entries travel back to
the coordinator inside the job's rsynced logs. So a job that exited 0 but whose
logs did not come back has produced an output nothing can name, and a snapshot
that bills forever with nothing able to delete it.

The rsync is therefore retried, and if it still fails the job is **demoted to
failed** and its dependents are cancelled, so a resume re-runs it. Recording it
as a clean success would be unrecoverable, and would surface three steps later
as a ``FileNotFoundError`` a long way from its cause.

Emptiness is deliberately not treated as a symptom, because a step writing a
0-byte file is legitimate. The discriminator is evidence: no log directory at
all means the job is unknown and is failed; a log directory with no
``snapshot_registry.json`` means the snippet genuinely harvested nothing; a
registered snapshot that cannot be read means those entries are dropped and the
job is failed.


Storage while a run is in flight
--------------------------------

The storage ledger
^^^^^^^^^^^^^^^^^^

The block storage quota is on provisioned volume GB, and a worker that finds it
full has already booted and is billing. So the coordinator decides. Before a
job is submitted its volumes are estimated, deliberately on the high side:

- every snapshot holding a path named on the job's command line, resolved as
  the worker resolves inputs (the coordinator cannot tell an input from an
  output, so both count);
- the whole profile, since which reference files a snippet reads is known only
  to the snippet;
- the root disk;
- the scratch volume, twice, because outputs are copied to a staging volume
  while scratch still holds them.

The job is admitted if that fits beside everything already committed: every
volume in the zone, whoever created it, plus the part of each running job's
estimate its instance has not provisioned yet. ``SCW_VOLUME_QUOTA_RESERVE_GB``
(default 100) is held back for what the ledger does not plan, such as the
coordinator's own merges.

A job that does not fit is reported once::

    Holding <job>: it needs about 265 GB of volumes and 2810 of 2900 GB are
    committed; it starts when running jobs release storage

Smaller ready jobs are still considered, so one large job does not stall the
run. Three cases let a job through anyway, each on purpose. If the project
cannot be listed, the job is submitted and a worker's own wait is the backstop:
a volume create refused for quota is retried every 30 seconds for
``SCW_QUOTA_WAIT_S`` (default 1800). If no job of the run is running, nothing
would ever release storage, so the job is submitted with a warning rather than
held forever; that warning means the quota setting, the estimate or someone
else's volumes need looking at. And the estimate does not include a job's
*outputs* beyond its scratch volume, so a step can still fill its scratch.

Runtime compaction
^^^^^^^^^^^^^^^^^^

Every completed snippet snapshots its outputs, and Scaleway bills a 1 GB floor
per snapshot, so a wide DAG of small steps accumulates hundreds of nearly empty
gigabytes while it runs. The queue merges them for you, using the same machinery
as ``compact``.

**The moment is the whole safety argument.** Compaction runs when the queue has
drained, meaning no job of the run is executing and none can start while the
merge runs, so no snapshot can be read while it is being replaced. It blocks the
poll loop on purpose, and that costs wall time and nothing else, because a
drained queue has no instances billing.

Selection costs no API calls. It uses the sizes recorded in the registry when
the files were in hand, not the billed snapshot size, which is floored at 1 GB
and would report every small snapshot as wasting nothing. Two kinds of candidate
are chosen, in this order: *wasteful* snapshots below the floor, which is what
the trigger is measured on, and at most one *absorber* per pass, a snapshot
already at or above the floor with room to take the wasteful ones in. Without a
wasteful snapshot there is nothing to gain and nothing is selected.

One pass is bounded by how many volumes the instance can attach at once, which
the queue measures rather than guesses, so a large backlog takes several passes
and the drain runs up to five of them. Left over snapshots stay registered and
readable and merge at the next drain point.

The profile build's snapshots are excluded, by snapshot id rather than by key,
because reference data is keyed by its path exactly like a run's output. A run
never rewrites the durable registry, so merging one of its snapshots would leave
that registry naming something that no longer exists and break every future run
on the coordinator. The merge refuses those snapshots again on its own, both
before restoring and before deleting.

Turn it off with ``SCW_RUNTIME_COMPACT=0``. Thresholds are
``SCW_COMPACT_MIN_WASTE_GB`` (default 5, so a run does not stop to reclaim a
gigabyte) and ``SCW_COMPACT_BIN_SIZE_GB`` (default 2). A failed merge logs a
warning and never fails the run, and because the registry is rewritten before
anything is deleted, a failure leaves the originals registered and readable.


Harvesting results
------------------

Snapshots are working storage. The bucket is the archive::

    pype queues scaleway harvest-results \
        <run_dir>/pipeline_runtime.yaml --bucket my-bucket

This uploads the run's declared ``final_outputs`` to Object Storage. It is
deliberately a verb you launch, not something the end of a run does, so it can
be run against an unfinished run and collect the finals of the steps that
succeeded so far. Those come from ``pipeline_outputs.tsv`` in the run directory,
whose ``final`` column marks them.

A path with a working-registry entry is read out of its snapshot; a path without
one is read off the filesystem, which is every non-Scaleway queue, so an LSF or
slurm run harvests into the same bucket through the same verb with nothing to
mount. There is no queue check: you typed ``pype queues scaleway``, so you know.

**Object keys are the file's own absolute path**, under a
``<run-name>-<fingerprint>`` prefix, so one bucket holds many runs and mounts as
a familiar tree::

    rclone mount scw:my-bucket/my-run-df0fe1 /mnt/results

``--prefix`` overrides that. ``--dry-run`` reports what would be uploaded and to
which keys. ``--force`` harvests a run whose coordinator is still up, at the
bounded and loud risk that a concurrent compaction replaces a snapshot before
the harvest reaches it, in which case the harvest fails partway and re-running
it succeeds. Note that a local-only harvest takes no lock at all, since the lock
exists only because mounting a snapshot races compaction.

Deleting the snapshots afterwards
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

``--purge`` deletes this run's snapshots once the bucket demonstrably holds
every final output::

    pype queues scaleway harvest-results \
        <run_dir>/pipeline_runtime.yaml --bucket my-bucket --purge

The order is upload, **read the bucket back**, then delete. rclone verifies a
checksum as it copies, but that attests to the transfer it made, not to an
object being there now, and at that moment the snapshots are the only copy of
everything the run produced. A listing that fails counts as nothing verified.
Size is never the test, because a 0-byte final is legitimate; a directory output
counts as present when anything was written beneath it.

It refuses on anything less than a finished run, and this is the part that is
easy to underestimate: a snapshot holds more than the finals, and after
compaction one bin carries several steps' intermediates too, which is what a
resume reads. So it declines if any upload failed, any declared final was never
produced, any final comes from a step that later failed, or any job in the
runtime has not completed. It also keeps a snapshot that is still referenced,
one the profile build owns, one tagged as a saved registry bundle, and one it
cannot read at all, reporting each by name.

``--dry-run --purge`` reports the refusals and which snapshots would go, and
says plainly that it cannot do the verification, since it uploads nothing.


Day-to-day operations
---------------------

Three read-only verbs say what exists::

    pype queues scaleway instances      # --all to include non pype-wkr-*
    pype queues scaleway volumes
    pype queues scaleway snapshots

**Listing never decides what to delete.** Which instances a live coordinator is
driving is knowable only on that coordinator, is invisible across hosts, and
cannot be inferred from age, since a single step routinely runs for hours. The
intended use is that you read the list, remove the ids you know are live, and
delete the rest::

    pype queues scaleway terminate <server-id> [<server-id> ...]
    pype queues scaleway delete-volume <volume-id> ...
    pype queues scaleway delete-snapshot <snapshot-id> ...

``terminate --older-than-hours N`` also terminates every ``pype-wkr-*`` instance
older than ``N`` hours. Choose a value larger than your longest step.

Set ``SCW_KEEP_FAILED_INSTANCES=1`` to keep a failed job's instance for
inspection. It is off by default because an instance kept is an instance billed,
and nothing reclaims it.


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

``PYPE_CARBON_ROLE=follower`` is set by the queue in each worker's cloud-init
and must never be set by hand. The coordinator leaves it at its default and is
immune by construction.


Knobs
-----

Credentials
^^^^^^^^^^^

.. list-table::
   :header-rows: 1
   :widths: 34 66

   * - Variable
     - Meaning
   * - ``SCW_SECRET_KEY``
     - Required. API secret key.
   * - ``SCW_DEFAULT_ZONE``
     - Required. For example ``fr-par-1``.
   * - ``SCW_ACCESS_KEY``
     - Object Storage access key. Required by ``harvest-results`` only.
   * - ``SCW_DEFAULT_PROJECT_ID``
     - Optional, but needed on accounts with more than one project.

Sizing and selection
^^^^^^^^^^^^^^^^^^^^

.. list-table::
   :header-rows: 1
   :widths: 34 66

   * - Variable
     - Meaning
   * - ``SCW_SERVER_TYPE``
     - Fallback instance type when automatic selection cannot decide, and the
       default for ``spawn``. Default ``DEV1-S``.
   * - ``SCW_IMAGE_LABEL``
     - Base OS label, and part of the worker image name. Default
       ``ubuntu_noble``. The queue and the helpers read the same value, so a
       change applies to both.
   * - ``SCW_SCRATCH_SIZE_GB``
     - Scratch volume for a job whose snippet declares no ``scratch_gb``.
       Default 100. Read *on the worker*, and carried there by the queue, so
       setting it on the coordinator is what takes effect.
   * - ``SCW_VOLUME_QUOTA_GB``
     - The project's block storage quota, in GB of provisioned volumes.
       Default 3000. Jobs are admitted against it.
   * - ``SCW_VOLUME_QUOTA_RESERVE_GB``
     - Part of that quota jobs are never admitted into. Default 100.
   * - ``SCW_QUOTA_WAIT_S``
     - How long a worker retries a volume create refused for quota before the
       job fails. Default 1800.
   * - ``SCW_MAX_ATTACHED_VOLUMES``
     - The instance attach ceiling, root included. Default 16, which is
       Scaleway's limit. Read on the worker.
   * - ``SCW_OBJECT_BUCKET``
     - Default bucket for ``harvest-results``, if ``--bucket`` is omitted.
   * - ``SCW_INSTANCE_REUSE_TTL_S``
     - Seconds of an instance's first, always billed hour during which a
       finished worker is kept for the next job. Default 3600; ``0`` disables
       reuse.
   * - ``SCW_REUSE_AFTER_FAILURE``
     - ``1``, ``true`` or ``yes`` keeps the instance of a job that exited
       nonzero for reuse. Default off.

Timeouts and resilience
^^^^^^^^^^^^^^^^^^^^^^^

.. list-table::
   :header-rows: 1
   :widths: 34 66

   * - Variable
     - Meaning
   * - ``SCW_UNRESPONSIVE_TIMEOUT_MINUTES``
     - Fail a job whose instance has been unreachable this long. Default 30.
   * - ``SCW_PROVISION_TIMEOUT_MINUTES``
     - Give up on an instance that never finishes booting, SSH and seeding.
       Default 20.
   * - ``SCW_JOB_START_GRACE_MINUTES``
     - Grace for a job to reach its first line, measured from seeding rather
       than from submission. Default 10.
   * - ``SCW_API_TIMEOUT_SECONDS``
     - Per HTTP request timeout. Default 30. Requests are retried on 429 and
       transient 5xx; a POST is retried only on 429 and 503, since a repeat
       after a later failure could create a second resource nothing tracks.
   * - ``SCW_KEEP_FAILED_INSTANCES``
     - Keep a failed job's instance for inspection. Off by default.

Compaction
^^^^^^^^^^

.. list-table::
   :header-rows: 1
   :widths: 34 66

   * - Variable
     - Meaning
   * - ``SCW_RUNTIME_COMPACT``
     - Merge this run's sub-floor snapshots at drain points. Default on; set
       ``0`` to disable.
   * - ``SCW_COMPACT_MIN_WASTE_GB``
     - Merge only once this much is recoverable. Default 5.
   * - ``SCW_COMPACT_BIN_SIZE_GB``
     - Cap on each merged volume. Default 2.
   * - ``SCW_COMPACT_MAX_SOURCES``
     - Upper bound on one pass, which bounds how long it blocks the poll loop.
       Default 14.

pype settings the coordinator needs
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. list-table::
   :header-rows: 1
   :widths: 34 66

   * - Variable
     - Meaning
   * - ``PYPE_MAX_JOBS_IN_QUEUE``
     - Maximum concurrent instances. Default 8.
   * - ``PYPE_QUEUE_POLL_INTERVAL``
     - Seconds between poll cycles. Default 15.
   * - ``PYPE_OVERLAY_MODE``
     - Must be ``scaleway``. Set by the image; workers get it automatically.
   * - ``PYPE_SNAPSHOT_REGISTRY``
     - The durable registry. Default
       ``/var/lib/pype/snapshot_registry.json``.
   * - ``PYPE_MODULES``
     - The workflow. Its basename is the workflow slug in every snapshot name,
       and the directory is rsynced to every worker.
   * - ``PYPE_CARBON_COUNTRY``
     - The region the run is in, so followers can find it in the seeded cache.

The ``PYPE_SCW_WORKFLOW_SLUG``, ``PYPE_SCW_PROFILE_SLUG``,
``PYPE_SCW_STEP_LABEL`` and ``PYPE_SCW_RUN_FINGERPRINT`` variables are internal.
The queue sets them per job so a worker names its snapshots consistently; do not
set them by hand. ``PYPE_SCW_KEEP_INPUTS`` is internal too: it marks a job
running on a batch lane.


A complete run, end to end
--------------------------

The `test-workflows-registry <https://codeberg.org/bio-pype/test-workflows-registry>`_
contains toy workflows with some complexity that do not require protected data.
The same workflow run locally, which is the better place to start, is in
:ref:`first_run`.
The video_processing workflow downloads a public video and processes it with a series
of video-processing tools. The commands below show a real test run using Blender's
open-source BigBuckBunny video. Credentials and addresses have been removed.

The run uses 20 jobs, with up to 8 concurrent jobs, on fr-par-1. The scheduler automatically
selects the cheapest available instance matching each job's requirements. The workflow takes
about 20 minutes and uses DEV1-S, DEV1-M, and DEV1-L instances.

This workflow is not a useful benchmark for cost or speed: its small jobs are dominated by instance
provisioning overhead, and each instance is billed for at least 60 minutes. Instead, it provides a
cheap and easy way to test bio-pype workflows on Scaleway before running larger workloads.

**Prepare the image, once.** From your own machine::

    export SCW_ACCESS_KEY=... SCW_SECRET_KEY=...
    export SCW_DEFAULT_PROJECT_ID=... SCW_DEFAULT_ZONE=fr-par-1

    pype queues scaleway spawn --type DEV1-S --name pype-coordinator
    # ~9 min: no image yet, so it provisions from the base OS
    pype queues scaleway save-image <server-id>
    # ~11 s: pype-worker-1.0.0-ubuntu_noble
    pype queues scaleway terminate <server-id>

    pype queues scaleway spawn --type DEV1-S --name pype-coordinator
    # ~45 s: boots from the image just saved

**Warm up, on the coordinator.** Inside ``screen`` or ``tmux``, since the build
takes minutes::

    export SCW_ACCESS_KEY=... SCW_SECRET_KEY=...
    export SCW_DEFAULT_PROJECT_ID=... SCW_DEFAULT_ZONE=fr-par-1

    WORKFLOW=video_processing
    PROFILE=yolov8m
    VERSION=2026.10.14-1

    pype registry sync https://codeberg.org/bio-pype/test-workflows-registry.git
    pype registry install "${WORKFLOW}==${VERSION}"
    source pype-activate "${WORKFLOW}==${VERSION}"

    pype profiles build ${PROFILE} \
        --models_dir /home/ubuntu/models \
        --conda_envs /home/ubuntu/conda_envs \
        --tmp /tmp

    pype queues scaleway compact
    pype queues scaleway save-registry \
      --workflow ${WORKFLOW} --profile ${PROFILE} --version ${VERSION}

The build staged six programs and one reference model, then ``compact`` merged
what was worth merging and left the rest::

    Leaving 6424b804-... alone (2.2 GB, above the floor)
    Merging 4 snapshots covering 4 registry entries, billing 4.0 GB today
    Bin 0: 4 snapshot(s), 1.59 GB of data into a 1.9 GB volume -> fcbe075f-...
    4.0 GB billed becomes 1.9 GB, saving 2.1 GB
    Saved 7 registry entries and <modules path> to snapshot 6825259f-...
      [pype-kind=profile-registry, pype-workflow=video_processing,
       pype-profile=yolov8m, pype-version=2026.10.14-1]

**Optionally, report progress to compute.bio.** In ``~/.bio_pype/config``::

    COMPUTE_BIO_TOKEN=<token>
    COMPUTE_BIO_API_URL=https://app.compute.bio/api/v1
    PYPE_CO2EQ_SRC=compute_bio
    PYPE_CARBON_COUNTRY=FR

**Run.** ``restore-registry`` here is what points ``PYPE_MODULES`` at the
modules the bundle carries; on a coordinator that has just built the profile it
is a no-op you can skip, and on a fresh one it is the whole setup::

    export SCW_ACCESS_KEY=... SCW_SECRET_KEY=...
    export SCW_DEFAULT_PROJECT_ID=... SCW_DEFAULT_ZONE=fr-par-1

    export PYPE_MAX_JOBS_IN_QUEUE=8
    export SCW_SCRATCH_SIZE_GB=20

    WORKFLOW=video_processing
    PROFILE=yolov8m
    VERSION=2026.10.14-1

    pype queues scaleway restore-registry --force \
      --workflow ${WORKFLOW} --profile ${PROFILE} --version ${VERSION}
    source pype-activate "${WORKFLOW}==${VERSION}"

    video_url="https://download.blender.org/peach/bigbuckbunny_movies/big_buck_bunny_480p_stereo.avi.zip"

    pype --profile ${PROFILE} run --queue scaleway \
        --run-name "test video_processing v01" \
        --log /home/ubuntu/logs video_processing \
        --video_url ${video_url} \
        --project_dir /home/ubuntu/tests \
        --test_uuid v01 \
        --video_name BigBuckBunny

The progress display fills to the cap and stays there::

    Progress: [2/20] 10.0% | 7 running | 1 submitted | 10 pending
    RESOURCE USAGE:
      current_jobs: 8
      max_jobs: 8
      available_slots: 0
      pct_full: 100.00

and when the DAG drains, compaction runs before the next wave::

    Compacting 18 snapshot(s) holding 0.34 GB but billed 18.00 GB
    Merging 14 of 18 snapshots this pass; an instance takes only so many
    volumes at once. The remaining 4 are untouched and merge on the next pass.
    Bin 0: 14 snapshot(s), 0.34 GB of data into a 1.0 GB volume -> 72bc3369-...
    14.0 GB billed becomes 1.0 GB, saving 13.0 GB

**Harvest and purge.** The run directory holds ``pipeline_runtime.yaml``, the
run-local ``snapshot_registry.json``, and ``pipeline_outputs.tsv`` listing every
step's results with the finals marked::

    RUN=/home/ubuntu/logs/260818225209.217129_UKBP_video_processing
    cat $RUN/pipeline_outputs.tsv | \
        awk -F '\t' 'NR==1 || $5 ~ /true/ {print $0}'
    snippet_name    step_name         result_key  path                        final
    download_video  step_dowload      video      ../BigBuckBunny_original.avi true
    merge_chunks    step_merge_chunks merged     ../BigBuckBunny_filtered.avi true
    generate_report step_make_report  report     ../BigBuckBunny_report.html  true

    pype queues scaleway harvest-results \
        --bucket pype-test $RUN/pipeline_runtime.yaml --purge

::

    3 final output(s) to upload to pype-test/test-video-processing-v01-df0fe1
      (2 snapshot(s), 0 local file(s)); 0 not produced yet
    Uploaded 2 file(s) from /tmp/cow-harvest-...
    Uploaded 1 file(s) from /tmp/cow-harvest-...
    Keeping snapshot 1da617fa-...: the profile build owns it
    Keeping snapshot 6424b804-...: the profile build owns it
    Keeping snapshot d56dc3e1-...: the profile build owns it
    Keeping snapshot fcbe075f-...: the profile build owns it
    Every final output is in pype-test/test-video-processing-v01-df0fe1;
      deleting 2 snapshot(s) of this run
    Uploaded 3 final output(s) to pype-test/test-video-processing-v01-df0fe1

The profile's four snapshots survive, so the next run on this coordinator needs
no rebuild. The run's own two are gone, and the results are in the bucket.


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

**A job starts but the workflow is not there.** The modules rsync resolves
``PYPE_MODULES`` through pype's own settings, so a value in ``PYPE_HOME/config``
counts as much as an exported one. If it is set in neither, the rsync has
nothing to copy and says so.

**An instance is unreachable.** Connect from the coordinator rather than from
your own machine: only the coordinator holds the run's throwaway key, and that
key is deleted when the run ends. Note that Scaleway recycles public IPs, so the
queue deliberately does not keep known hosts entries; a stale entry of your own
will make ``ssh`` refuse outright.

**"volumes.16: extra keys not allowed".** The attach ceiling. It should not
reach you any more, since both the compaction pass and a worker's inputs are
now bounded by a measured budget, but if it does, lower
``SCW_COMPACT_MAX_SOURCES`` and check whether the coordinator is carrying
volumes of its own.

**Jobs stay pending with "Holding ... it needs about N GB".** The storage
ledger at work: the project's volumes are committed. It resolves as running
jobs finish. If it does not, list what holds the quota with
``pype queues scaleway volumes``, and check ``SCW_VOLUME_QUOTA_GB`` against the
project's real quota.

**"Volume quota full, retrying in 30s" on a worker.** The ledger let a job
through that did not fit, which means the quota setting is higher than the
project's, or another run is using the same project.

**"No space left on device".** The step wrote more than its scratch volume.
Give the snippet a ``scratch_gb`` sized for its outputs and temporary files. A
gather step is the usual case: its output is the sum of what it gathers.

**"rclone is not installed".** The image predates rclone being added to the
provisioning script. ``apt-get install -y rclone`` on the coordinator gets you
through the harvest; rebuild the image for the next run.

**A run records no output sizes, and compaction does nothing.** The workers are
running an older pype than the coordinator, because the image's virtualenv is
baked at build time. Rebuild the image.

``pype profiles check`` **says a healthy profile is broken.**
``PYPE_OVERLAY_MODE`` is not set, so the check is stating the local filesystem
instead of resolving through the snapshot registry.

**Orphans after a hard kill.** A clean shutdown terminates every instance the
run created, idle ones included, and volumes are reclaimed as described above. A ``kill -9`` on the
coordinator leaves both behind: list them with the ``instances`` and
``volumes`` verbs and delete what you know is idle. Snapshots outlive the
instances that made them and keep costing, so use ``harvest-results --purge``
at the end of a run rather than leaving result snapshots around.


Known limitations
-----------------

- **The scratch volume is declared, not derived.** A step producing more than
  its ``scratch_gb`` (or ``SCW_SCRATCH_SIZE_GB``) fills its volume instead of
  growing it, and dies with ``No space left on device`` partway through its
  work, which is expensive when a long step is lost late. The storage ledger
  does not catch this: it cannot see how much a step will write.
- **A job's inputs are not known exactly at submit time.** They are built on
  the worker as the snippet declares them. The ledger estimates them from the
  command line, on the high side, and a wide fan-in that was not merged is
  still consolidated on the worker, which costs a copy.
- **A batch merge blocks the poll loop.** The copy runs on the coordinator and
  nothing is submitted or polled while it does; for a batch producing 150 GB
  that is many minutes.
- **What the run knows about a batch is in memory.** A resumed run starts each
  batch on one lane again, and does not merge a batch it did not see finish.
- **Only** ``batch_snippet`` **steps get lanes.** The iterations of a
  ``batch_pipeline`` are separate jobs with nothing marking them as a batch.
- **A batch iteration is admitted on its full estimate** even when it is about
  to reuse a lane that already holds its inputs, so a batch can wait for
  storage it would not have used.
- **There is no array-job style submission.** Lanes are the nearest thing:
  iterations remain individual jobs in the DAG.
- **Attaching a volume on the coordinator is not thread safe.** The new device
  is resolved by diffing the block device list around the attach, which is
  correct only while one thing attaches at a time. Nothing else attaches on the
  coordinator today, which is what makes ``harvest-results --force`` safe
  alongside a running compaction.
