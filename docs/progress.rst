.. index:: Progress Tracking

.. _progress:

Progress Tracking
==================

Bio_pype includes a comprehensive progress tracking system that monitors pipeline execution,
tracks job states, manages dependencies, and enables automatic resume functionality.

Overview
--------

The Progress tracking system provides:

- **Job lifecycle tracking**: Monitor jobs from creation through completion
- **State management**: Track PENDING, SUBMITTED, RUNNING, COMPLETED, FAILED, CANCELLED states
- **Dependency resolution**: Ensure jobs execute in correct order
- **Array job support**: Handle batch job submissions
- **Automatic resume**: Continue pipelines from where they left off
- **Persistence**: Save/load progress to JSON files

Core Classes
------------

JobStatus
^^^^^^^^^

Enumeration of possible job states::

    from pype.utils.queues import JobStatus

    JobStatus.PENDING      # Job created but not submitted
    JobStatus.SUBMITTED    # Job submitted to queue
    JobStatus.RUNNING      # Job currently executing
    JobStatus.COMPLETED    # Job finished successfully
    JobStatus.FAILED       # Job failed with error
    JobStatus.CANCELLED    # Job was cancelled

JobRecord
^^^^^^^^^

Dataclass representing a single job's metadata::

    from pype.utils.queues import JobRecord

    job = JobRecord(
        job_id="align_reads_abc123",
        name="Align paired-end reads",
        command="bwa mem ref.fa r1.fq r2.fq",
        status=JobStatus.PENDING,
        queue_id=None,
        requirements={"ncpu": 8, "mem": "16gb", "time": "02:00:00"},
        dependencies=["prepare_reference_xyz789"],
        stdout_log="/logs/align.out",
        stderr_log="/logs/align.err"
    )

**Fields:**

- ``job_id``: Unique identifier for the job
- ``name``: Human-readable job name
- ``command``: Command executed by the job
- ``status``: Current JobStatus
- ``queue_id``: Queue system job ID (e.g., SLURM job number)
- ``requirements``: Resource requirements dictionary
- ``dependencies``: List of job IDs this job depends on
- ``stdout_log``: Path to standard output log
- ``stderr_log``: Path to standard error log
- ``created_at``: ISO format timestamp of creation
- ``submitted_at``: ISO format timestamp of submission
- ``started_at``: ISO format timestamp of execution start
- ``completed_at``: ISO format timestamp of completion/failure

GroupRecord
^^^^^^^^^^^

Dataclass for tracking array job groups::

    from pype.utils.queues import GroupRecord

    group = GroupRecord(
        group_id="variant_calling_batch",
        name="Call variants across samples",
        job_ids=["call_var_sample1", "call_var_sample2", "call_var_sample3"],
        array_job_id="12345_[1-3]"
    )

**Fields:**

- ``group_id``: Unique group identifier
- ``name``: Human-readable group name
- ``job_ids``: List of job IDs in this group
- ``array_job_id``: Queue system array job ID

Progress
^^^^^^^^

Main class for tracking pipeline execution state::

    from pype.utils.queues import Progress

    # Create new progress tracker (fresh run)
    progress = Progress(
        pipeline_name="genomic_analysis",
        progress_file="/path/to/logs/a1b2c3d4_genomic_analysis/progress.json"
    )

    # Load existing progress (resume from previous run)
    progress = Progress.load("/path/to/logs/previous_run_id/progress.json")
    if progress and progress.is_resumed:
        print("Loaded from existing progress - resuming previous run")
    else:
        print("Starting fresh run")

Basic Usage
-----------

Creating and Tracking Jobs
^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. code-block:: python

    from pype.utils.queues import Progress, JobStatus

    # Initialize progress tracker
    progress = Progress("my_pipeline", "progress.json")

    # Add a job
    progress.add_job(
        job_id="align_reads_001",
        name="Align sample 1",
        command="bwa mem ref.fa sample1_r1.fq sample1_r2.fq",
        requirements={"ncpu": 8, "mem": "16gb"},
        dependencies=[]
    )

    # Submit job to queue
    queue_id = "12345"  # From queue system
    progress.submit_job("align_reads_001", queue_id)
    progress.set_log_paths(
        "align_reads_001",
        stdout_log="/logs/align.out",
        stderr_log="/logs/align.err"
    )

    # Update status as job progresses
    progress.start_job("align_reads_001")

    # Mark as completed
    progress.complete_job("align_reads_001")

    # Save progress
    progress.save()

Managing Dependencies
^^^^^^^^^^^^^^^^^^^^^

.. code-block:: python

    # Add jobs with dependencies
    progress.add_job(
        job_id="step1",
        name="Prepare reference",
        command="samtools faidx ref.fa",
        requirements={"ncpu": 1},
        dependencies=[]
    )

    progress.add_job(
        job_id="step2",
        name="Align reads",
        command="bwa mem ref.fa reads.fq",
        requirements={"ncpu": 8},
        dependencies=["step1"]  # Depends on step1
    )

    # Get jobs ready to execute
    ready_jobs = progress.get_ready_jobs()
    # Returns: ['step1'] (step2 not ready until step1 completes)

    # After completing step1
    progress.complete_job("step1")
    ready_jobs = progress.get_ready_jobs()
    # Returns: ['step2'] (now ready)

Array Job Groups
^^^^^^^^^^^^^^^^

.. code-block:: python

    # Create group for batch processing
    job_ids = ["variant_call_sample1", "variant_call_sample2", "variant_call_sample3"]

    for job_id in job_ids:
        progress.add_job(
            job_id=job_id,
            name=f"Call variants {job_id}",
            command=f"gatk HaplotypeCaller -I {job_id}.bam -O {job_id}.vcf",
            requirements={"ncpu": 4}
        )

    # Group them together
    progress.add_group(
        group_id="variant_calling_group",
        name="Variant calling batch",
        job_ids=job_ids
    )

    # Submit as array job
    array_job_id = "12345_[1-3]"  # From queue system
    progress.set_array_job("variant_calling_group", array_job_id)

Resume Functionality
--------------------

Understanding Progress State
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The Progress class provides an ``is_resumed`` flag that indicates whether progress is being loaded from a previous run:

.. code-block:: python

    from pype.utils.queues import Progress

    # Starting a fresh run
    progress = Progress("my_pipeline", "progress.json")
    print(progress.is_resumed)  # False - this is a new run

    # Resuming from a previous run
    loaded_progress = Progress.load("previous_progress.json")
    if loaded_progress:
        print(loaded_progress.is_resumed)  # True - continuing previous work

This flag helps pipelines and queue systems understand whether they're initializing fresh work or continuing from an interruption.

Job Deduplication: Matching by Name and Command
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

When tracking job execution, Bio_pype matches jobs using **both the job name and the exact command executed**.
This ensures accurate tracking of which work has been completed.

**How it works:**

When a job is submitted, the progress system checks if a job with the same name and command already exists:

.. code-block:: python

    # A job is considered a duplicate only when BOTH match:
    # 1. job name: human-readable identifier
    # 2. command: the exact command being executed

    # Example: Processing 3 different samples
    process_sample_001: name="process_sample" command="bash script.sh --sample sample1.txt"
    process_sample_002: name="process_sample" command="bash script.sh --sample sample2.txt"
    process_sample_003: name="process_sample" command="bash script.sh --sample sample3.txt"

    # Each is tracked separately - different commands = different jobs
    # Not skipped despite same name

**Why this matters:**

- Batch processing runs each item with different parameters
- Each variation needs separate progress tracking (different samples, different files, etc.)
- Only identical work (same name + same command) is skipped on resume
- Enables accurate progress for parametric pipelines

**Implementation detail** (from pype/utils/pipeline.py):

When executing a step, the pipeline builds the command string and checks for existing jobs::

    command = " ".join(map(str, [item.name] + arg_str)) if arg_str else item.name

    # Try to find existing job by name AND command
    existing_job = None
    for jid, job in progress.jobs.items():
        # Only match jobs with same name AND same command
        if job.name == friendly_name and job.command == command:
            existing_job = jid
            break

    if not existing_job:
        # Add new job (first time with this name+command combination)
        progress.add_job(...)
    else:
        # Reuse existing job
        job_id = existing_job

Two-Layer Skip Strategy for Resumable Pipelines
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Bio_pype uses a two-layer approach to determine if a job should be skipped during resume:

**Layer 1: Progress History**

Checks if the job was successfully completed in a previous run by examining the progress file::

    should_skip, reason = progress.should_skip_job("job_id")
    if should_skip:
        print(f"Skipping: {reason}")
        # Reason: "Already completed in previous run"

**When to use:**

- When you want to rely on explicit execution history
- When resuming an interrupted run with the same parameters
- Safe even if output files were moved or deleted

**Layer 2: File Existence**

Checks if expected output files exist and automatically records their completion::

    files_exist = all(os.path.isfile(f) for f in expected_outputs)
    if files_exist:
        # Mark job as complete
        progress.mark_completed_if_files_exist("job_id", expected_outputs)
        progress.save()

**When to use:**

- When working with existing output from previous runs
- When output files exist but progress wasn't tracked
- To integrate external results without re-running jobs

Backfilling from Files
^^^^^^^^^^^^^^^^^^^^^^^

When output files exist but aren't tracked in progress::

    # Check and backfill single job
    output_files = ["aligned.bam", "aligned.bam.bai"]
    was_backfilled = progress.mark_completed_if_files_exist(
        "align_reads",
        output_files
    )

    # Batch backfill multiple jobs
    job_files = {
        "job1": ["output1.txt"],
        "job2": ["output2.txt"],
        "job3": ["output3.txt"]
    }
    backfilled = progress.backfill_from_files(job_files)
    print(f"Backfilled {len(backfilled)} jobs")

Progress Persistence
--------------------

Saving and Loading
^^^^^^^^^^^^^^^^^^

.. code-block:: python

    # Create progress
    progress = Progress("my_pipeline", "progress.json")
    progress.add_job("job1", "Job 1", "echo hello")

    # Save to file
    progress.save()
    # Creates: progress.json

    # Load from file
    loaded_progress = Progress.load("progress.json")
    if loaded_progress:
        print(f"Pipeline: {loaded_progress.pipeline_name}")
        print(f"Jobs: {len(loaded_progress.jobs)}")

JSON File Format
^^^^^^^^^^^^^^^^

Progress files are stored in JSON format::

    {
      "version": "1.0",
      "pipeline_name": "genomic_analysis",
      "progress_file": "/logs/genomic_analysis_progress.json",
      "created_at": "2025-01-24T10:00:00",
      "updated_at": "2025-01-24T11:30:00",
      "jobs": {
        "align_reads_abc123": {
          "job_id": "align_reads_abc123",
          "name": "Align paired-end reads",
          "command": "bwa mem ref.fa r1.fq r2.fq",
          "status": "COMPLETED",
          "queue_id": "12345",
          "requirements": {"ncpu": 8, "mem": "16gb"},
          "dependencies": [],
          "stdout_log": "/logs/align.out",
          "stderr_log": "/logs/align.err",
          "created_at": "2025-01-24T10:05:00",
          "submitted_at": "2025-01-24T10:06:00",
          "started_at": "2025-01-24T10:07:00",
          "completed_at": "2025-01-24T10:30:00"
        }
      },
      "groups": {},
      "job_to_group": {}
    }

Querying Progress
-----------------

Getting Statistics
^^^^^^^^^^^^^^^^^^

.. code-block:: python

    stats = progress.get_stats()
    print(stats)
    # {
    #     'total_jobs': 10,
    #     'completed_jobs': 7,
    #     'failed_jobs': 1,
    #     'cancelled_jobs': 0,
    #     'running_jobs': 1,
    #     'pending_jobs': 1,
    #     'submitted_jobs': 0,
    #     'completion_percentage': 70.0,
    #     'average_runtime': 1234.5,  # seconds
    #     'total_runtime': 8641.5
    # }

Checking Pipeline Status
^^^^^^^^^^^^^^^^^^^^^^^^^

.. code-block:: python

    # Check if all jobs completed
    if progress.is_complete():
        print("Pipeline finished!")

    # Check if pipeline can resume
    if progress.can_resume():
        print("Pipeline can be resumed")
    else:
        print("Pipeline has running jobs")

Querying Jobs
^^^^^^^^^^^^^

.. code-block:: python

    # Get jobs by status
    pending = progress.get_jobs_by_status(JobStatus.PENDING)
    running = progress.get_jobs_by_status(JobStatus.RUNNING)
    completed = progress.get_jobs_by_status(JobStatus.COMPLETED)
    failed = progress.get_jobs_by_status(JobStatus.FAILED)

    # Get specific job
    job = progress.get_job("job_id")
    print(f"Job: {job.name}, Status: {job.status}")

    # Get ready-to-execute jobs
    ready = progress.get_ready_jobs()
    print(f"Ready to run: {ready}")

Error Handling
--------------

Handling Job Failures
^^^^^^^^^^^^^^^^^^^^^

.. code-block:: python

    try:
        # Execute job
        run_job("align_reads")
    except Exception as e:
        # Mark as failed with error message
        progress.fail_job("align_reads", str(e))
        progress.save()

Cancelling Jobs
^^^^^^^^^^^^^^^

.. code-block:: python

    # Cancel a submitted job
    progress.cancel_job("job_id")
    progress.save()

    # Cancelled jobs can be reset and resubmitted
    progress.reset_job("job_id")

Resetting Jobs
^^^^^^^^^^^^^^

.. code-block:: python

    # Reset job to pending state
    progress.reset_job("job_id")

    # Reset specific jobs
    progress.reset_jobs(["job1", "job2", "job3"])

    # Reset all failed jobs
    failed_jobs = progress.get_jobs_by_status(JobStatus.FAILED)
    progress.reset_jobs(failed_jobs)

Integration with Pipelines
---------------------------

The Progress system is automatically integrated into pipeline execution.
See :ref:`resume` for details on using progress tracking from the command line.

Best Practices
--------------

1. **Use descriptive job IDs**: Include step name and unique identifier
2. **Track dependencies accurately**: Ensure correct execution order
3. **Save progress frequently**: After each state change
4. **Handle errors gracefully**: Use fail_job() instead of raising exceptions
5. **Check ready jobs**: Use get_ready_jobs() before submission
6. **Validate progress**: Use can_resume() before resuming
7. **Monitor statistics**: Use get_stats() for progress reporting
8. **Clean up old progress**: Remove completed pipeline progress files

API Reference
-------------

Progress Class Methods
^^^^^^^^^^^^^^^^^^^^^^^

**Job Management:**

- ``add_job(job_id, name, command, **kwargs)`` - Add new job
- ``get_job(job_id)`` - Get job record
- ``remove_job(job_id)`` - Remove job
- ``reset_job(job_id)`` - Reset job to pending
- ``reset_jobs(job_ids)`` - Reset multiple jobs

**State Updates:**

- ``submit_job(job_id, queue_id)`` - Mark job as submitted
- ``start_job(job_id)`` - Mark job as running
- ``complete_job(job_id)`` - Mark job as completed
- ``fail_job(job_id, error_msg)`` - Mark job as failed
- ``cancel_job(job_id)`` - Mark job as cancelled
- ``update_status(job_id, status)`` - Update job status

**Dependencies:**

- ``add_dependency(job_id, dependency_id)`` - Add dependency
- ``get_dependencies(job_id)`` - Get job dependencies
- ``get_ready_jobs()`` - Get jobs ready to execute
- ``is_job_ready(job_id)`` - Check if job is ready

**Groups:**

- ``add_group(group_id, name, job_ids)`` - Create job group
- ``get_group(group_id)`` - Get group record
- ``set_array_job(group_id, array_job_id)`` - Set array job ID

**Resume:**

- ``should_skip_job(job_id, check_files)`` - Check if job should skip
- ``mark_completed_if_files_exist(job_id, files)`` - Backfill from files
- ``backfill_from_files(job_file_map)`` - Batch backfill

**Queries:**

- ``get_stats()`` - Get pipeline statistics
- ``get_jobs_by_status(status)`` - Get jobs by status
- ``is_complete()`` - Check if all jobs complete
- ``can_resume()`` - Check if pipeline can resume

**Persistence:**

- ``save()`` - Save progress to file
- ``load(progress_file)`` - Load progress from file (classmethod)

**Logging:**

- ``set_log_paths(job_id, stdout_log, stderr_log)`` - Set log file paths

See Also
--------

- :ref:`resume` - Using resume functionality from CLI
- :ref:`pipelines` - Pipeline definition and execution
- :ref:`queues` - Queue system integration
- :ref:`logs` - Understanding Bio_pype logs
