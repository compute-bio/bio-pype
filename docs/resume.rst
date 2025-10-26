.. index:: Pipeline Resume

.. _resume:

Pipeline Resume
===============

Bio_pype pipelines save their progress to enable resuming from where they left off.
Each run gets isolated progress tracking, and resuming requires explicit indication via the ``--progress-file`` flag.

How It Works
------------

Explicit Resume Model (Default Behavior)
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

When you run a pipeline, Bio_pype:

1. Creates isolated progress file in the run's log folder
2. Saves progress as each job completes
3. **Does NOT automatically resume** - each run starts fresh by default
4. Resumes **only when explicitly specified** with ``--progress-file``

Example workflow::

    # First run - pipeline starts fresh
    $ pype pipeline --queue slurm genomic_analysis --input sample1.fq
    INFO: Starting new pipeline run (progress tracking: .../a1b2c3d4_genomic_analysis/progress.json)

    # Pipeline runs for a while...
    # Job 1/5 completed
    # Job 2/5 completed
    # [Interrupted by Ctrl+C, system crash, etc.]

    # Second run with SAME sample - starts FRESH (no resume)
    $ pype pipeline --queue slurm genomic_analysis --input sample1.fq
    INFO: Starting new pipeline run (progress tracking: .../e5f6g7h8_genomic_analysis/progress.json)
    # Restarts from job 1, runs all jobs again

    # To resume from previous run, use --progress-file flag
    $ pype pipeline --progress-file .../a1b2c3d4_genomic_analysis/progress.json --queue slurm genomic_analysis --input sample1.fq
    INFO: Resuming pipeline from existing progress: .../a1b2c3d4_genomic_analysis/progress.json
    INFO: Pipeline status: {'completed_jobs': 2, 'pending_jobs': 3}
    [SKIP-PROGRESS] Job 1: Already completed in previous run
    [SKIP-PROGRESS] Job 2: Already completed in previous run
    INFO: Submit Snippet job3 with queue: slurm
    # Continues from job 3...

Progress File Location
^^^^^^^^^^^^^^^^^^^^^^^

Progress files are stored **inside** each run's unique log folder for isolation:

.. code-block:: none

    /path/to/logs/
    ├── a1b2c3d4_genomic_analysis/      ← Run 1 (sample1)
    │   ├── genomic_analysis.log
    │   ├── align_reads.out
    │   └── progress.json               ← Run 1 progress (isolated)
    ├── e5f6g7h8_genomic_analysis/      ← Run 2 (sample2, different sample)
    │   ├── genomic_analysis.log
    │   ├── align_reads.out
    │   └── progress.json               ← Run 2 progress (isolated)
    └── x9y8z7w6_genomic_analysis/      ← Run 3 (resume of sample1)
        ├── genomic_analysis.log
        ├── sort_bam.out
        └── progress.json               ← Run 3 progress (isolated)

**Key points:**

- Progress file: ``<log_base_dir>/<uid>_<pipeline_name>/progress.json``
- Run logs: ``<log_base_dir>/<uid>_<pipeline_name>/``
- Each run gets isolated progress tracking
- Different samples run independently without interference
- Resume requires explicit ``--progress-file`` flag pointing to a previous run

Isolated Progress Files
^^^^^^^^^^^^^^^^^^^^^^^

Each pipeline run gets its own isolated progress file in its unique log folder. This design provides:

**Benefits:**

- **Independence**: Running the same pipeline on different samples doesn't interfere
- **Clean state**: No stale progress from unrelated runs
- **Explicit resume**: Resume requires intentional action (``--progress-file`` flag)
- **Multiple instances**: Run same pipeline on many samples in parallel safely

**Example scenario:**

.. code-block:: bash

    # Run on sample 1 (creates isolated progress file)
    $ pype pipeline --queue slurm analysis --input sample1.fq
    # Creates: /logs/a1b2c3d4.../progress.json
    # Progress only tracks sample1's jobs

    # Run on sample 2 (creates new isolated progress file)
    $ pype pipeline --queue slurm analysis --input sample2.fq
    # Creates: /logs/e5f6g7h8.../progress.json
    # Progress only tracks sample2's jobs
    # No interaction with sample1's progress

    # If sample1 run is interrupted, resume explicitly
    $ pype pipeline --progress-file /logs/a1b2c3d4.../progress.json --queue slurm analysis --input sample1.fq
    # Resumes ONLY the sample1 run from where it left off

Two-Layer Skip Strategy
^^^^^^^^^^^^^^^^^^^^^^^^

Bio_pype uses a smart two-layer approach to determine which jobs to skip:

**Layer 1: Progress History (NEW)**

Checks if the job was successfully completed in a previous run::

    [SKIP-PROGRESS] Align reads: Already completed in previous run

**Benefits:**

- Skips even if output files have been moved or deleted
- Respects your execution history
- Prevents redundant computation

**Layer 2: File Existence (EXISTING)**

Checks if expected output files exist::

    [SKIP-FILES] Sort BAM: Backfilling progress

**Benefits:**

- Works with existing pipelines
- Handles manually created files
- Integrates external results

**Example scenario:**

.. code-block:: bash

    # Run pipeline, generate aligned.bam
    $ pype pipeline --queue slurm align_pipeline --input reads.fq

    # Move the file to archive
    $ mv aligned.bam /archive/aligned.bam

    # Rerun pipeline (e.g., with different downstream steps)
    $ pype pipeline --queue slurm align_pipeline --input reads.fq
    [SKIP-PROGRESS] Align reads: Already completed in previous run
    # Alignment step is skipped even though file is missing

Command Line Options
--------------------

--restart: Force Fresh Start
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Use ``--restart`` to ignore existing progress and start from scratch::

    $ pype pipeline --restart --queue slurm genomic_analysis --input sample.fq

This will:

- Ignore any existing progress file
- Start the pipeline fresh
- Create new progress tracking

**When to use:**

- Rerun completed pipeline
- Reset after failures
- Test pipeline changes

--progress-file: Custom Progress Location
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Specify a custom location for the progress file::

    $ pype pipeline --progress-file /custom/path/progress.json --queue slurm genomic_analysis --input sample.fq

**Default location:** ``<log_dir>/<pipeline_name>_progress.json``

**Use cases:**

- Running multiple instances of the same pipeline
- Organizing progress files in a specific location
- Sharing progress across different log directories

Log Messages
------------

Progress Status Messages
^^^^^^^^^^^^^^^^^^^^^^^^^

When starting a pipeline::

    INFO: Starting new pipeline: genomic_analysis

When resuming::

    INFO: Resuming pipeline from existing progress: /logs/genomic_analysis_progress.json
    INFO: Pipeline status: {'total_jobs': 10, 'completed_jobs': 5, 'pending_jobs': 5}
    INFO: Pipeline can be resumed - continuing from where it left off

When already complete::

    INFO: Pipeline already completed. Use --restart to run again.

Warning about running jobs::

    WARNING: Pipeline has running jobs. Resume may not be possible.

Skip Messages
^^^^^^^^^^^^^

Progress-based skip::

    [SKIP-PROGRESS] Align reads: Already completed in previous run

File-based skip (with backfill)::

    [SKIP-FILES] Sort BAM: Backfilling progress

Job Tracking Messages
^^^^^^^^^^^^^^^^^^^^^

When a job is submitted::

    [PROGRESS] Tracked job align_reads_a1b2c3d4 with queue ID 12345

Usage Examples
--------------

Example 1: Resume After Interruption Using --progress-file
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. code-block:: bash

    # Start pipeline - note the log folder in the output
    $ pype pipeline --queue slurm genomic_analysis --input sample1.fq --output results/
    INFO: Starting new pipeline run (progress tracking: /logs/a1b2c3d4_genomic_analysis/progress.json)

    # Pipeline runs for a while...
    # Job 1/5 completed
    # Job 2/5 completed
    # [System crash or Ctrl+C]

    # Without --progress-file: STARTS FRESH (new run)
    $ pype pipeline --queue slurm genomic_analysis --input sample1.fq --output results/
    INFO: Starting new pipeline run (progress tracking: /logs/e5f6g7h8_genomic_analysis/progress.json)
    # Reruns all jobs from the beginning

    # With --progress-file: RESUMES the interrupted run
    $ pype pipeline --progress-file /logs/a1b2c3d4_genomic_analysis/progress.json \
        --queue slurm genomic_analysis --input sample1.fq --output results/
    INFO: Resuming pipeline from existing progress: /logs/a1b2c3d4_genomic_analysis/progress.json
    INFO: Pipeline status: {'completed_jobs': 2, 'pending_jobs': 3}
    INFO: Pipeline can be resumed - continuing from where it left off
    [SKIP-PROGRESS] Job 1: Already completed in previous run
    [SKIP-PROGRESS] Job 2: Already completed in previous run
    INFO: Submit Snippet job3 with queue: slurm
    # Continues from job 3...

Example 2: Restart From Scratch
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. code-block:: bash

    # Pipeline completed but you want to rerun everything
    $ pype pipeline --queue slurm genomic_analysis --input sample1.fq
    INFO: Pipeline already completed. Use --restart to run again.

    # Force restart
    $ pype pipeline --restart --queue slurm genomic_analysis --input sample1.fq
    INFO: Starting pipeline from scratch (--restart flag)
    # Runs all steps from the beginning

Example 3: Starting Fresh Runs (Multiple Samples)
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. code-block:: bash

    # Run pipeline on sample 1 (creates isolated progress)
    $ pype pipeline --queue slurm analysis --input sample1.fq
    INFO: Starting new pipeline run (progress tracking: /logs/a1b2c3d4_analysis/progress.json)
    # Job 1, 2, 3... are processed

    # Run same pipeline on sample 2 (completely independent)
    $ pype pipeline --queue slurm analysis --input sample2.fq
    INFO: Starting new pipeline run (progress tracking: /logs/e5f6g7h8_analysis/progress.json)
    # Separate progress tracking, no interaction with sample1

    # Run on sample 3 in parallel (also independent)
    $ pype pipeline --queue slurm analysis --input sample3.fq &
    INFO: Starting new pipeline run (progress tracking: /logs/x9y8z7w6_analysis/progress.json)

    # All three runs proceed independently without interference

Example 4: Files Exist But No Progress
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. code-block:: bash

    # You have output files from a previous run
    $ ls results/
    aligned.sam  sorted.bam  variants.vcf

    # Run pipeline - files are detected and backfilled
    $ pype pipeline --queue slurm genomic_analysis --input sample1.fq --output results/
    INFO: Starting new pipeline run (progress tracking: /logs/a1b2c3d4_genomic_analysis/progress.json)
    [SKIP-FILES] Align reads: Backfilling progress
    [SKIP-FILES] Sort BAM: Backfilling progress
    [SKIP-FILES] Call variants: Backfilling progress
    INFO: Pipeline genomic_analysis terminated

Example 5: Multiple Pipeline Instances with Custom Progress Files
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. code-block:: bash

    # Run pipeline for sample1 with explicit progress file
    $ pype pipeline --progress-file ./samples/sample1_progress.json --queue slurm analysis --input sample1.fq

    # Run pipeline for sample2 with different progress file
    $ pype pipeline --progress-file ./samples/sample2_progress.json --queue slurm analysis --input sample2.fq

    # Resume sample1 from its progress file
    $ pype pipeline --progress-file ./samples/sample1_progress.json --queue slurm analysis --input sample1.fq

Example 6: Resume with Different Queue
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. code-block:: bash

    # Start with SLURM (creates progress in /logs/a1b2c3d4.../progress.json)
    $ pype pipeline --queue slurm genomic_analysis --input sample.fq

    # Resume with local queue for debugging (same progress file)
    $ pype pipeline --progress-file /logs/a1b2c3d4.../progress.json --queue none genomic_analysis --input sample.fq
    INFO: Resuming pipeline from existing progress
    # Progress is preserved, but remaining jobs run locally for testing

Integration with Queue Systems
-------------------------------

Resume functionality works with all queue systems:

- **Local** (``--queue none``): Jobs tracked, full resume support
- **SLURM** (``--queue slurm``): Queue IDs tracked, full resume support
- **PBS/Torque** (``--queue pbs``): Queue IDs tracked, full resume support
- **SGE** (``--queue sge``): Queue IDs tracked, full resume support

Inspecting Progress Files
--------------------------

Progress files are JSON format and can be inspected::

    $ cat /path/to/logs/pipeline_progress.json | python -m json.tool

Example output::

    {
      "version": "1.0",
      "pipeline_name": "genomic_analysis",
      "created_at": "2025-01-24T10:00:00",
      "updated_at": "2025-01-24T11:30:00",
      "jobs": {
        "align_reads_a1b2c3d4": {
          "job_id": "align_reads_a1b2c3d4",
          "name": "Align reads to reference",
          "status": "COMPLETED",
          "queue_id": "12345",
          "completed_at": "2025-01-24T10:30:00"
        }
      }
    }

Troubleshooting
---------------

Pipeline Won't Resume
^^^^^^^^^^^^^^^^^^^^^

**Symptom:** Pipeline starts from the beginning even though progress file exists

**Solutions:**

1. Check that you're using the same log directory::

    $ ls <log_dir>/pipeline_progress.json

2. Verify progress file exists::

    $ cat <log_dir>/<pipeline_name>_progress.json

3. Check progress file is valid JSON::

    $ python -m json.tool < <log_dir>/pipeline_progress.json

4. Ensure you're using the same pipeline name

Pipeline Has Running Jobs
^^^^^^^^^^^^^^^^^^^^^^^^^

**Symptom:** Warning message about running jobs

**Message:**

.. code-block:: none

    WARNING: Pipeline has running jobs. Resume may not be possible.

**Cause:** Progress file shows jobs in SUBMITTED or RUNNING state

**Solutions:**

1. Wait for running jobs to complete::

    $ squeue -u $USER  # For SLURM
    $ qstat -u $USER   # For PBS/Torque

2. Check if jobs are actually running or stale

3. If jobs are stale, use ``--restart`` to start fresh::

    $ pype pipeline --restart --queue slurm ...

   .. warning::
      Using ``--restart`` while jobs are running may create duplicate jobs!

Job Runs Even Though Files Exist
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

**Symptom:** Snippet executes even though output files are present

**Possible causes:**

1. Output files are being generated by current execution
2. Progress was reset with ``--restart``
3. Job ID changed (rare)
4. Files don't match expected paths in snippet results

**Solutions:**

- Let the pipeline complete normally
- Files will be detected on next run
- Check snippet results section for expected file paths

Progress File Corruption
^^^^^^^^^^^^^^^^^^^^^^^^^

**Symptom:** JSON parsing errors when loading progress

**Solutions:**

1. Backup the corrupted file::

    $ cp progress.json progress.json.backup

2. Try to recover with Python::

    $ python -c "import json; json.load(open('progress.json'))"

3. If unrecoverable, start fresh::

    $ pype pipeline --restart ...

Best Practices
--------------

1. **Each run is isolated by default**: No automatic resume means different samples don't interfere. This is intentional!

2. **Explicitly resume only when needed**: Use ``--progress-file`` only if you want to continue a previous run::

    # Default: fresh run on same sample data (restarts from job 1)
    $ pype pipeline --queue slurm analysis --input sample1.fq

    # Explicit: resume previous run (continue from last completed job)
    $ pype pipeline --progress-file /logs/uuid1_analysis/progress.json --queue slurm analysis --input sample1.fq

3. **Use ``--restart`` to force fresh start**: Useful when progress file is stale or you want to completely redo::

    $ pype pipeline --restart --queue slurm analysis --input sample.fq

4. **Check progress files**: Inspect JSON files to see what's been completed::

    $ cat /path/to/logs/uuid_analysis/progress.json | python -m json.tool | less

5. **Backup progress files**: For long-running pipelines, consider backing up critical progress files::

    $ cp /path/to/logs/uuid_analysis/progress.json /path/to/backups/

6. **Archive old runs**: Move completed run folders to archive after confirmation::

    $ mkdir /archive/runs && mv /logs/uuid1_analysis /archive/runs/

7. **Multiple samples in parallel**: Leverage isolation to run many samples safely::

    $ for sample in sample1.fq sample2.fq sample3.fq; do
        pype pipeline --queue slurm analysis --input "$sample" &
      done
    # All run independently with their own progress tracking

8. **Monitor progress**: Check progress file periodically for long-running pipelines

9. **Don't manually edit progress files**: Use the API if you need to modify progress. Manual edits may cause inconsistencies.

Migration from Old Pipelines
-----------------------------

If you have existing pipelines without progress tracking:

1. **First run with Progress enabled**: Will start fresh
2. **Existing files detected**: Will be backfilled automatically
3. **Subsequent runs**: Will use both progress and file checking

No changes needed to your pipeline definitions!

See Also
--------

- :ref:`progress` - Progress tracking API and internals
- :ref:`pipelines` - Pipeline definition and execution
- :ref:`logs` - Understanding Bio_pype logs
- :ref:`queues` - Queue system integration
