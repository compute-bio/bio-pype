.. index:: Configuration

.. _configuration:

Configuration
=============

Configuration Overview
----------------------

Bio_pype uses a flexible configuration system that allows you to:

- Customize module locations
- Set system-specific parameters
- Define execution environments
- Manage resource limits

Module Paths
------------

By default, Bio_pype modules (snippets, pipelines, profiles, and queues) are
installed in Python's site-packages directory. However, you can customize these
locations to:

- Make modules easier to edit and maintain
- Switch between different module sets (e.g., stable vs. development)
- Share modules across users or projects

Configuration Methods
---------------------

1. Local Configuration File
^^^^^^^^^^^^^^^^^^^^^^^^^^^

The primary configuration file is located at ``~/.bio_pype/config``. Example::

    PYPE_TMP=/tmp
    PYPE_LOGDIR=/tmp/logs
    PYPE_SNIPPETS=~/bio_pype/snippets
    PYPE_PIPELINES=~/bio_pype/pipelines

2. Environment Variables
^^^^^^^^^^^^^^^^^^^^^^^^

Environment variables override settings in the configuration file::

    export PYPE_SNIPPETS=/custom/path/snippets
    export PYPE_MEM="32GB"

Configuration Variables
-----------------------

.. list-table::
   :widths: 33 66
   :header-rows: 1

   * - Variable
     - Description
   * - PYPE_MODULES
     - Base path for all module types; sets snippets, pipelines, profiles, and queues subdirectories at once
   * - PYPE_SNIPPETS
     - Path to snippet modules (overridden by PYPE_MODULES)
   * - PYPE_PROFILES
     - Path to profile configurations (overridden by PYPE_MODULES)
   * - PYPE_PIPELINES
     - Path to pipeline definitions (overridden by PYPE_MODULES)
   * - PYPE_QUEUES
     - Path to queue system adapters (overridden by PYPE_MODULES)
   * - PYPE_HOME
     - Base directory for Bio_pype state: config file, logs, caches (default: ~/.bio_pype)
   * - PYPE_REGISTRY
     - Registry git URL or local path (default: https://codeberg.org/bio-pype/workflows-registry.git)
   * - PYPE_NCPU
     - Maximum CPUs for parallel local execution
   * - PYPE_GPU
     - Number of GPUs available for local execution
   * - PYPE_NPU
     - Number of NPUs available for local execution
   * - PYPE_MAX_JOBS_IN_QUEUE
     - Maximum number of jobs to keep in the queue at once. Unset means "use
       the queue module's own default", which differs by queue: 100 for
       ``slurm``/``pbs``/``pbs_pro``/``lsf``, 10 for ``scaleway`` (billed
       cloud instances warrant a lower default). Each queue module persists
       its own *effective* value (never a bare ``None``) into
       ``__pipeline_metadata__.queue_config.max_jobs`` in
       ``pipeline_runtime.yaml``, so ``pype resume`` reconstructs the same
       cap the original run used
   * - PYPE_MEM
     - Maximum memory for local execution
   * - PYPE_TMP
     - Temporary directory (available as %(pype_tmp)s in snippets; default: /tmp)
   * - PYPE_LOGDIR
     - Log file directory (default: ~/.bio_pype/logs)
   * - PYPE_DOCKER
     - Container runtime executable (default: docker)
   * - PYPE_CONDA
     - Conda executable path (default: conda)
   * - PYPE_SINGULARITY_CACHE
     - Singularity image cache directory (default: current working directory)
   * - PYPE_PULL_TIMEOUT
     - Timeout in seconds for container/conda pulls during profile build (default: 3600)
   * - PYPE_EDITOR
     - Editor for ``pype profiles edit`` (default: $EDITOR or vi)
   * - PYPE_MONITOR_INTERVAL
     - Resource-monitor sampling interval in seconds (default: 1.0)
   * - PYPE_MONITOR_FLUSH_INTERVAL
     - Resource-monitor sample flush interval in seconds (default: 5.0)
   * - PYPE_QUEUE_POLL_INTERVAL
     - Seconds between queue poll cycles (default: 10)
   * - PYPE_QUEUE_ACCOUNT
     - Default account/project submitted to the queue scheduler
   * - PYPE_QUEUE_PARTITION
     - Default partition/queue name for job submission
   * - PYPE_QUEUE_PARTITIONS_CONFIG
     - Path to a partition configuration file used for resource matching.
       Generate a starting point from the live cluster with
       ``pype queues slurm partition-config`` or
       ``pype queues lsf partition-config``, then edit it
   * - PYPE_TRACEBACK
     - Show the full Python traceback on error instead of a one-line message
       (default: unset, meaning off)
   * - PYPE_FORCE_TAKEOVER
     - Drive a pipeline run whose coordinator lock is still held (default:
       unset). Prefer ``pype resume --force-takeover``; see :ref:`resume`
   * - COMPUTE_BIO_API_URL
     - compute.bio API endpoint for web monitoring (default: https://app.compute.bio/api/v1)
   * - COMPUTE_BIO_TOKEN
     - API authentication token for compute.bio (optional; leave unset to disable API integration)

Error output and tracebacks
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

By default pype reports errors as a single readable line rather than a Python
traceback, because the traceback is rarely what a workflow author needs and it
buries the message that matters:

.. code-block:: console

   ERROR: Snippet 'bwa_mem' failed with exit code 1
   (set PYPE_TRACEBACK=1 to see the full Python traceback)

Set ``PYPE_TRACEBACK`` when you are debugging pype itself, or when an error
message is not specific enough to act on:

.. code-block:: console

   export PYPE_TRACEBACK=1
   pype pipelines --log logs my_pipeline --input data.txt

``0``, ``false``, ``no``, ``off`` and an empty value all disable it; any other
value enables it. So ``PYPE_TRACEBACK=0`` turns tracebacks off, as you would
expect, and a typo enables them rather than silently doing nothing.

It can also be set in ``~/.bio_pype/config``:

.. code-block:: ini

   PYPE_TRACEBACK=1

Temporary directories
^^^^^^^^^^^^^^^^^^^^^^

``PYPE_TMP`` is the variable that points to the temporary folder used during
execution. It follows the same convention as ``TMPDIR``, so many tools pick
it up automatically without needing any extra flag.

It can be a fixed path (``/tmp``, ``/scratch``) or a variable such as
``${TMPDIR}``, which is useful on clusters where the scheduler assigns each job
its own temporary directory. If you use a variable, be careful *where* you set
it:

- In the config file (``~/.bio_pype/config``), ``PYPE_TMP=${TMPDIR}`` is
  resolved on the worker node at run time, so each job gets its own correct
  directory.
- If you instead ``export PYPE_TMP=${TMPDIR}`` in a launch/submission script,
  the shell expands ``${TMPDIR}`` immediately, before the job is even scheduled,
  so every job gets the *same*, stale directory from the submission host. Quote
  it so it isn't expanded early::

      export PYPE_TMP='${TMPDIR}'

Snippets can reference this value with the ``%(pype_tmp)s`` template key; see
:ref:`snippets` for guidance on when a snippet should use it directly versus
expose its own ``--tmp`` argument.

If ``PYPE_OVERLAY_MODE=overlay`` is also set (see below), declared outputs
are physically redirected to ``PYPE_OVERLAY_SCRATCH`` regardless of
``PYPE_TMP``. The two settings often point at the same fast local disk::

    PYPE_TMP=${TMPDIR}
    PYPE_OVERLAY_SCRATCH=${TMPDIR}/pype-overlay

Storage and execution mode
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

These variables select the storage backend that moves data in and out of a
snippet execution.  See :ref:`storage_backends` for full details.

.. list-table::
   :widths: 33 66
   :header-rows: 1

   * - Variable
     - Description
   * - PYPE_OVERLAY_MODE
     - Storage backend: ``direct`` (default), ``overlay``, or a queue-module name (e.g. ``scaleway``)
   * - PYPE_OVERLAY_SCRATCH
     - Scratch directory for the ``overlay`` backend (default: /tmp/pype-overlay)
   * - PYPE_SNAPSHOT_REGISTRY
     - Path to the snapshot→path registry JSON used by cloud backends

Energy and carbon tracking
^^^^^^^^^^^^^^^^^^^^^^^^^^^

These variables enable and tune CO2eq/energy estimation.  See
:ref:`carbon_tracking` for the full guide.

.. list-table::
   :widths: 33 66
   :header-rows: 1

   * - Variable
     - Description
   * - PYPE_CARBON_COUNTRY
     - Electricity region/zone (e.g. DK, DE, FR); setting it enables tracking
   * - PYPE_CO2EQ_SRC
     - Carbon-intensity provider: ``entsoe``, ``electricitymaps`` or ``compute_bio``
   * - ENTSOE_API_KEY
     - API token for the ``entsoe`` provider
   * - ELECTRICITY_MAPS_API_KEY
     - API token for the ``electricitymaps`` provider
   * - PYPE_CARBON_FALLBACK_G_PER_KWH
     - Static carbon intensity used when no provider value is available (default: 300.0)
   * - PYPE_POWER_IDLE_W
     - Idle power of one logical CPU, in watts (default: 2.0)
   * - PYPE_POWER_LOADED_W
     - Full-load power of one logical CPU, in watts (default: 6.0)

Compute.bio API Integration
----------------------------

Bio_pype can optionally integrate with compute.bio for web-based pipeline
monitoring and control.

.. note::

   The compute.bio backend API is not yet public. There is currently one
   hosted instance (``app.compute.bio``), its API is undocumented, and there
   is no open-source implementation you can run yourself. The client side
   described below ships with Bio_pype and works against that instance, but
   without access to it these settings have no effect. Leaving
   ``COMPUTE_BIO_TOKEN`` unset disables the integration entirely, which is
   the default.

Setup
^^^^^

To enable compute.bio integration:

1. Obtain an API token from your compute.bio account

2. Add configuration to ``~/.bio_pype/config``::

    COMPUTE_BIO_API_URL=https://app.compute.bio/api/v1
    COMPUTE_BIO_TOKEN=your_api_token_here

Or set environment variables::

    export COMPUTE_BIO_API_URL=https://app.compute.bio/api/v1
    export COMPUTE_BIO_TOKEN=your_api_token_here

Features
^^^^^^^^

When configured, Bio_pype automatically:

- **Registers workers**: Each pipeline run registers with a unique worker ID
- **Sends progress updates**: Pipeline status sent every 30 seconds (default)
- **Tracks jobs**: Job status, queue IDs, and timestamps synced to API
- **Supports log streaming**: Real-time log viewing through web interface
- **Receives commands**: API can request logs and other information

Configuration Options
^^^^^^^^^^^^^^^^^^^^^

Fine-tune API integration with environment variables:

.. list-table::
   :widths: 40 60
   :header-rows: 1

   * - Variable
     - Description
   * - PYPE_API_PROGRESS_INTERVAL
     - Seconds between progress updates (default: 30)
   * - PYPE_API_COMMAND_INTERVAL
     - Seconds between command polls (default: 60)

Example::

    export PYPE_API_PROGRESS_INTERVAL=60
    export PYPE_API_COMMAND_INTERVAL=120

Verification
^^^^^^^^^^^^

To verify API integration is working:

1. Run a pipeline with API configured
2. Check logs for registration message::

    INFO: Worker registered: worker-hostname-abc123 (Pipeline ID: 12345)
    INFO: Started progress watcher (updates every 30s)
    INFO: Started command watcher (polls every 60s)

3. View pipeline progress on compute.bio web interface

Disabling API Integration
^^^^^^^^^^^^^^^^^^^^^^^^^^

API integration is disabled by default. If you want to ensure it's disabled:

- Don't set ``COMPUTE_BIO_API_URL`` or ``COMPUTE_BIO_TOKEN``
- Or remove them from ``~/.bio_pype/config``

If API credentials are not configured, pipelines run normally without web
monitoring::

    WARNING: compute.bio API not configured. Pipeline progress will not be sent to API.

CLI Commands
^^^^^^^^^^^^

Bio_pype provides CLI commands for testing and running the compute.bio
integration.

**Test API connectivity**::

    pype compute_bio --test

Tests the API connection without creating any records. Verifies that
``COMPUTE_BIO_API_URL`` and ``COMPUTE_BIO_TOKEN`` are set correctly.

**Run listener daemon**::

    pype compute_bio --run

    # With custom log directory
    pype compute_bio --run --log /path/to/logs

Starts a persistent daemon that monitors compute.bio for commands sent to
pipelines running on this machine. The daemon:

- Polls for commands every 10 seconds
- Processes commands for inactive workers (pipelines that finished or crashed)
- Handles log requests, job cancellation, and other remote commands
- Uses a lock file to prevent multiple daemons on the same machine

**Daemon usage notes:**

- Run in the background: ``nohup pype compute_bio --run &``
- Only one daemon should run per machine
- The daemon handles commands for all pipelines registered from this host
- Press Ctrl+C to stop the daemon gracefully
