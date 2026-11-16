.. index:: Queue Adapters, BaseQueue, QueueCommandHandler

.. _queue_adapters:

Writing a Queue Adapter
=======================

A *queue adapter* teaches Bio_pype how to run jobs on a particular execution
backend: a local machine, an HPC scheduler, or a cloud provider. Bio_pype ships
adapters for ``parallel`` (local), ``slurm``, ``lsf``, ``pbs`` (Torque),
``pbs_pro``, ``scaleway`` and ``dry_run`` (see :ref:`queues`); this page
explains how to write your own for any other system (SGE, another cloud …).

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
       and the reconciliation every ``pype resume`` starts with. Optional, but
       recommended.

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
    commands and ``pype resume`` (via ``get_all_job_states``), so implementing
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

A further set of hooks does nothing by default. Each exists because some queue
needed it, and one of them is easy to miss:

.. list-table::
   :header-rows: 1
   :widths: 32 68

   * - Method
     - When to override
   * - ``_admits_another_job(self) -> bool``
     - **Whenever your queue has any limit** on concurrent jobs: a scheduler
       quota, a cloud instance cap. The default returns ``True``, and its
       permissiveness is invisible: everything still runs, and only a negative
       ``available_slots`` in the progress display shows that nothing is being
       held back. Returning ``False`` stops this cycle's submissions; the ready
       jobs are tried again on the next.
   * - ``_get_allocation_unit(self, run_id) -> str | None``
     - To record where a job went (a partition, an instance type) on its
       runtime entry, right after submission.
   * - ``_collect_job_artifacts(self, run_id, job_data)``
     - When a job's log directory is not on a filesystem the coordinator
       shares. Called *before* the terminal status is written, because that
       write reads the job's resource and size files and never looks again.
   * - ``_on_job_terminal(self, run_id, status)``
     - To release what one job held (an instance, a volume) once it has
       completed, failed or been cancelled.
   * - ``_on_queue_drained(self)``
     - For work that is only safe while no job of the run is executing. It is
       called on the loop thread, before the next submissions.
   * - ``_clean_outputs(self, paths)``
     - When ``clean_after`` paths cannot be deleted as local files. The default
       goes through the storage backend.
   * - ``_on_pipeline_complete(self, manifest_path, runtime_data)``
     - For anything to do once, when the whole run has finished.

On the handler, set ``JOB_ID_ENV_VARS`` to the environment variable(s) in which
your scheduler gives a job its id (``("SLURM_JOB_ID",)``). The coordinator is
often itself a batch job, and that id is what lets ``pype resume`` tell a dead
coordinator from a live one on another host; see :ref:`resume_lock`.

A module may also define a ``QueueAdmin`` class, with ``add_parser`` and
``queue_admin`` methods, to offer helper commands as
``pype queues <name> ...``. The Scaleway module uses it for everything in
:ref:`scaleway`.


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


Exposing commands to the API
----------------------------

An adapter can offer its own remote commands, on top of the built-in ones
(``cancel``, ``resubmit_job``, ``edit_job_resources``, ``get_snippet_logs``,
``push_progress``, ``stop_following_logs``). A command is a handler method whose
name matches the API ``command_type`` exactly, taking a single ``data`` dict and
returning a result dict that always carries ``success``.

Two rules are enforced, and both matter.

**A method is reachable only if it carries** ``@api_command``. Adding a public
method to a handler does not expose it. Dispatch is by name from an untrusted
field, so without the marker any handler attribute taking one argument would be
callable from the network, including internals that pass their argument
straight to ``subprocess``:

.. code-block:: python

   from pype.utils.queue_commands import QueueCommandHandler, api_command

   class MyClusterHandler(QueueCommandHandler):

       @api_command
       def get_cluster_health(self, data):
           """Reachable as {"command_type": "get_cluster_health"}."""
           return {"success": True, "nodes_up": self._count_up_nodes()}

       def _count_up_nodes(self):
           """Not decorated, so not reachable from the API."""
           ...

**Commands that change the run must say so.** Mark them
``@api_command(needs_run_lock=True)``. The listener daemon then takes the
coordinator lock before executing, so it can never act on a run that some
coordinator is still driving. Read-only commands should stay unmarked, so they
keep working while a pipeline is live:

.. code-block:: python

   @api_command(needs_run_lock=True)
   def drain_node(self, data):
       return {"success": self._drain(data.get("node"))}

Two further constraints on the body of a command:

- **Validate every identifier against local state.** Values arrive from the
  network. A ``queue_id`` reaches ``scancel``/``bkill``, which act on any job
  belonging to the user, so it must be confirmed as one of *this* pipeline's
  jobs. ``QueueCommandHandler`` provides ``_validated_run_id``,
  ``_validated_queue_id``, ``_validated_resources`` and ``_validated_attempt``,
  each raising ``ValueError`` with a message suitable for returning to the
  caller.

- **Honour the attempt number.** A client may send ``attempt``, naming which run
  of the job the command was issued for (``current_attempt()`` computes it from
  ``previous_attempts``). ``_validated_attempt`` refuses a command whose attempt
  no longer matches, which is what stops a resubmit issued against an older
  iteration from launching a second copy of a job the coordinator has already
  moved on from. It is optional, so a client that omits it gets the previous
  behaviour.

- **Never write** ``runtime._data`` **directly.** A command runs on the
  ``CommandWatcher`` thread while the execution loop is reading and flushing the
  same state. Pass a callable to ``apply_runtime_change`` instead: it receives
  the live dict under the lock and returns your result. When a coordinator is
  running, the change is handed to the loop, which is the only writer; in the
  daemon it is applied directly under the coordinator lock. Your code is the
  same either way.

.. code-block:: python

   @api_command(needs_run_lock=True)
   def pin_job_to_node(self, data):
       node = data.get("node")
       try:
           run_id = self._validated_run_id(
               data.get("run_id"), self.runtime.read()
           )
       except ValueError as e:
           return {"success": False, "error": str(e)}

       def change(runtime):
           job = runtime.get(run_id)
           if not isinstance(job, dict):
               return {"success": False, "error": f"'{run_id}' is gone"}
           job.setdefault("requirements", {})["nodelist"] = node
           return {"success": True, "message": f"{run_id} pinned to {node}"}

       return self.apply_runtime_change(change)

Anything the command validated against ``runtime.read()`` should be re-checked
inside the callable, which runs later and against live state.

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
- :ref:`resume` - How a resume uses the handler's ``get_all_job_states``
