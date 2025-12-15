.. index:: Configuration

.. _configuration:

Configuration
=============

Configuration Overview
-------------------

Bio_pype uses a flexible configuration system that allows you to:
- Customize module locations
- Set system-specific parameters
- Define execution environments
- Manage resource limits

Module Paths
----------

By default, Bio_pype modules (snippets, pipelines, profiles, and queues) are installed
in Python's site-packages directory. However, you can customize these locations to:
- Make modules easier to edit and maintain
- Switch between different module sets (e.g., stable vs. development)
- Share modules across users or projects

Configuration Methods
------------------

1. Local Configuration File
^^^^^^^^^^^^^^^^^^^^^^^^^

The primary configuration file is located at ``~/.bio_pype/config``. Example::

    PYPE_TMP=/tmp
    PYPE_LOGDIR=/tmp/logs
    PYPE_SNIPPETS=~/bio_pype/snippets
    PYPE_PIPELINES=~/bio_pype/pipelines

2. Environment Variables
^^^^^^^^^^^^^^^^^^^^^

Environment variables override settings in the configuration file::

    export PYPE_SNIPPETS=/custom/path/snippets
    export PYPE_MEM="32GB"

Environment Configuration
----------------------

The current module path is set to::

    $ echo $PYPE_MODULES
    test/data

Configuration Variables
--------------------

.. list-table::
   :widths: 33 66
   :header-rows: 1

   * - Variable
     - Description
   * - PYPE_MODULES
     - Base path for all module types (overrides individual module paths)
   * - PYPE_SNIPPETS
     - Path to snippet modules
   * - PYPE_PROFILES
     - Path to profile configurations
   * - PYPE_PIPELINES
     - Path to pipeline definitions
   * - PYPE_QUEUES
     - Path to queue system adapters
   * - PYPE_REPOS
     - Path to repository configuration file
   * - PYPE_NCPU
     - Maximum CPUs for parallel local execution
   * - PYPE_MEM
     - Maximum memory for local execution
   * - PYPE_TMP
     - Temporary directory (available as %(pype_tmp)s)
   * - PYPE_LOGDIR
     - Log file directory (default: ~/.bio_pype/logs)
   * - PYPE_DOCKER
     - Container runtime path (docker/singularity/udocker)
   * - PYPE_SINGULARITY_CACHE
     - Singularity image cache directory
   * - COMPUTE_BIO_API_URL
     - compute.bio API endpoint for web monitoring (optional)
   * - COMPUTE_BIO_TOKEN
     - API authentication token for compute.bio (optional)

Compute.bio API Integration
----------------------------

Bio_pype can optionally integrate with compute.bio for web-based pipeline monitoring and control.

Setup
^^^^^

To enable compute.bio integration:

1. Obtain an API token from your compute.bio account

2. Add configuration to ``~/.bio_pype/config``::

    COMPUTE_BIO_API_URL=https://api.compute.bio
    COMPUTE_BIO_TOKEN=your_api_token_here

Or set environment variables::

    export COMPUTE_BIO_API_URL=https://api.compute.bio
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

If API credentials are not configured, pipelines run normally without web monitoring::

    WARNING: compute.bio API not configured. Pipeline progress will not be sent to API.

CLI Commands
^^^^^^^^^^^^

Bio_pype provides CLI commands for testing and running the compute.bio integration.

**Test API connectivity**::

    pype compute-bio --test

Tests the API connection without creating any records. Verifies that
``COMPUTE_BIO_API_URL`` and ``COMPUTE_BIO_TOKEN`` are set correctly.

**Run listener daemon**::

    pype compute-bio --run

    # With custom log directory
    pype compute-bio --run --log /path/to/logs

Starts a persistent daemon that monitors compute.bio for commands sent to
pipelines running on this machine. The daemon:

- Polls for commands every 10 seconds
- Processes commands for inactive workers (pipelines that finished or crashed)
- Handles log requests, job cancellation, and other remote commands
- Uses a lock file to prevent multiple daemons on the same machine

**Daemon usage notes:**

- Run in the background: ``nohup pype compute-bio --run &``
- Only one daemon should run per machine
- The daemon handles commands for all pipelines registered from this host
- Press Ctrl+C to stop the daemon gracefully
