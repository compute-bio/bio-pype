.. index:: Queue Adapters, BaseQueue, QueueCommandHandler

.. _queue_adapters:

Writing a Queue Adapter
=======================

A *queue adapter* teaches Bio_pype how to run jobs on a particular execution
backend: a local machine, an HPC scheduler, or a cloud provider. Bio_pype ships
adapters for ``parallel`` (local), ``slurm``, ``scaleway`` and ``dry_run`` (see
:ref:`queues`); this page explains how to write your own for any other system
(PBS/Torque, SGE, LSF, another cloud …).

You almost never start from scratch. Adapters subclass ``BaseQueue``, which
provides the entire execution loop (dependency scheduling, the live progress
display, compute.bio API integration, carbon/power tracking, graceful shutdown,
blocked-job detection and resume support. You only fill in the parts that are
specific to your backend.

.. note::

   The pipeline→queue interface was renamed. The two module-level entry points
   are now **``register``** (previously ``submit``) and **``execute``**
   (previously ``post_run``). Older adapters defining ``submit`` / ``post_run``
   must be updated.


The module interface
--------------------

A queue module is a Python file on the ``PYPE_QUEUES`` path. The pipeline
machinery resolves three functions from it by name:

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - Function
     - Role
   * - ``register(command, snippet_name, requirements, dependencies, log, profile, batch_id=None) -> str``
     - Called once per job by ``Pipeline.submit()`` to record the job in
       ``pipeline_runtime.yaml``. Most adapters delegate to the shared
       ``yaml_dump`` helper. Registration is identical across queues.
   * - ``execute(log) -> None``
     - Called by ``pype pipelines`` / ``pype resume`` to run the pipeline.
       Instantiates your ``BaseQueue`` subclass and calls ``.execute()`` on it.
   * - ``get_handler(runtime_data=None, runtime_file=None) -> QueueCommandHandler``
     - Returns the handler used for out-of-loop operations: API remote commands
       and ``resume --sync`` reconciliation. Optional, but recommended.

A cloud adapter additionally exposes a ``StorageBackend`` class; see
:ref:`storage_backends`.

A minimal module therefore looks like::

    # my_queues/my_cluster.py

    def register(command, snippet_name, requirements, dependencies, log,
                 profile, batch_id=None):
        return yaml_dump(command, snippet_name, requirements, dependencies,
                         log, profile, batch_id, PYPE_SNIPPETS_MODULES)

    def get_handler(runtime_data=None, runtime_file=None):
        return MyClusterHandler(runtime_file=runtime_file)

    def execute(log):
        log.add_log("my_cluster")
        MyClusterQueue(log.programs_logs["my_cluster"]).execute()


The two layers
--------------

Backend-specific behaviour is split across two collaborating classes:

``BaseQueue`` (``pype/utils/queue_base.py``)
    Owns the **execution loop**. Its concrete ``execute()`` template method is
    shared by every queue and must not be overridden. Each cycle it submits ready
    jobs, monitors running jobs, detects blocking, updates the runtime file and
    refreshes the progress display.

``QueueCommandHandler`` (``pype/utils/queue_commands.py``)
    Owns the **per-job operations**: submit, status check, cancel, queue load.
    The same handler is reused outside the loop to service compute.bio remote
    commands and ``resume --sync`` (via ``get_all_job_states``), so implementing
    it once covers all three call paths.

You can supply a handler to ``BaseQueue`` and let the default hook
implementations delegate to it, or override the hooks on the subclass directly.
Most adapters use a handler.


Subclassing BaseQueue
---------------------

Only two methods are strictly required (declared ``@abstractmethod``):

.. list-table::
   :header-rows: 1
   :widths: 32 68

   * - Method
     - Responsibility
   * - ``_initialize_queue(self)``
     - Start backend services (open a multiprocessing pool, query the scheduler,
       connect to a cloud API). Raise on failure.
   * - ``_cleanup_queue(self)``
     - Tear them down. Always called in the loop's ``finally`` block.

The remaining hooks have working defaults, so override them only when needed:

.. list-table::
   :header-rows: 1
   :widths: 32 68

   * - Method
     - Default behaviour
   * - ``_submit_job(self, run_id, job_data) -> queue_id | None``
     - Delegates to ``handler.submit_job(...)``. Override (or provide a handler)
       to actually launch the job; return a backend job ID for tracking.
   * - ``_check_job_status(self, run_id, job_data) -> (status, reason)``
     - Delegates to ``handler.check_job_status(queue_id)``. ``status`` is one of
       ``completed``, ``failed``, ``running``, ``pending``, ``unknown``.
   * - ``_get_all_job_statuses(self, jobs) -> {run_id: (status, reason)}``
     - Per-job calls to ``_check_job_status``. Override for a bulk query (e.g. a
       single ``sacct`` / ``squeue`` call for all SLURM jobs).
   * - ``_get_ready_jobs_queue_specific(self) -> [(run_id, job_data), …]``
     - Returns jobs whose dependencies are all complete. Override only if your
       backend imposes extra readiness constraints.

If you do not provide a handler, ``_submit_job`` and ``_check_job_status`` raise
``NotImplementedError``, so you must either pass a handler or override both.


Worked example
--------------

A skeleton adapter that delegates per-job operations to a handler::

    from pype.utils.queue_base import BaseQueue

    class MyClusterQueue(BaseQueue):
        def __init__(self, log):
            super().__init__(
                log,
                runtime_file=...,            # path to pipeline_runtime.yaml
                handler=MyClusterHandler(),  # implements submit_job / check_job_status
                poll_interval=5,
            )

        def _initialize_queue(self):
            self.handler.connect()           # open API session, validate quotas

        def _cleanup_queue(self):
            self.handler.disconnect()

        # _submit_job / _check_job_status inherited: they call the handler.
        # Override _get_all_job_statuses for an efficient bulk status query:
        def _get_all_job_statuses(self, jobs):
            return self.handler.get_all_job_states(
                [jd.get("queue_id") for _, jd in jobs]
            )

The matching ``MyClusterHandler`` subclasses ``QueueCommandHandler`` and
implements ``submit_job``, ``check_job_status``, ``_cancel_job_impl``,
``get_queue_load`` and ``get_all_job_states``.


Activating the adapter
----------------------

Point ``PYPE_QUEUES`` at the directory holding your module, then select it by
file name::

    export PYPE_QUEUES=/path/to/my_queues
    pype pipelines --queue my_cluster my_pipeline --input data.txt

The directory must be an importable package (include an ``__init__.py``).
Modules on ``PYPE_QUEUES`` are merged with the built-in queues, so your adapter
sits alongside ``parallel``, ``slurm`` and the others.


See also
--------

- :ref:`queues` - Using the built-in queue systems
- :ref:`storage_backends` - The ``StorageBackend`` interface for cloud adapters
- :ref:`resume` - How ``resume --sync`` uses the handler's
  ``get_all_job_states``
