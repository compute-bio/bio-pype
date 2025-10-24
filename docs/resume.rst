.. index:: Pipeline Resume

.. _resume:

Pipeline Resume
===============

Bio_pype pipelines automatically save their progress and can resume from where they left off if interrupted.
This feature is enabled by default and requires no configuration.

How It Works
------------

Automatic Resume (Default Behavior)
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

When you run a pipeline, Bio_pype automatically:

1. Creates a progress file to track job execution
2. Updates progress as each job completes
3. Checks for existing progress when restarted
4. Resumes from the last completed job

Example workflow::

    # First run - pipeline starts normally
    $ pype pipeline --queue slurm genomic_analysis --input sample.fq

    # Pipeline runs for a while...
    # Job 1/5 completed
    # Job 2/5 completed
    # [Interrupted by Ctrl+C, system crash, etc.]

    # Resume - just run the same command again
    $ pype pipeline --queue slurm genomic_analysis --input sample.fq
    INFO: Resuming pipeline from existing progress
    INFO: Pipeline status: {'completed_jobs': 2, 'pending_jobs': 3}
    [SKIP-PROGRESS] Job 1: Already completed in previous run
    [SKIP-PROGRESS] Job 2: Already completed in previous run
    INFO: Submit Snippet job3 with queue: slurm
    # Continues from job 3...

Progress File Location
^^^^^^^^^^^^^^^^^^^^^^^

Progress files are stored **outside** the unique run log folders to persist across runs:

.. code-block:: none

    /path/to/logs/
    ├── genomic_analysis_progress.json  ← Progress file (shared across runs)
    ├── a1b2c3d4_genomic_analysis/      ← Run 1 logs
    │   ├── genomic_analysis.log
    │   └── align_reads.out
    ├── e5f6g7h8_genomic_analysis/      ← Run 2 logs (resume)
    │   ├── genomic_analysis.log
    │   └── sort_bam.out
    └── x9y8z7w6_genomic_analysis/      ← Run 3 logs (another resume)
        ├── genomic_analysis.log
        └── call_variants.out

**Key points:**

- Progress file: ``<log_base_dir>/<pipeline_name>_progress.json``
- Run logs: ``<log_base_dir>/<uid>_<pipeline_name>/``
- Each run gets a unique log folder, but all share the same progress file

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

Example 1: Basic Resume After Interruption
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. code-block:: bash

    # Start pipeline
    $ pype pipeline --queue slurm genomic_analysis --input sample1.fq --output results/

    # Pipeline runs for a while...
    # Job 1/5 completed
    # Job 2/5 completed
    # [System crash or Ctrl+C]

    # Resume by running the same command
    $ pype pipeline --queue slurm genomic_analysis --input sample1.fq --output results/
    INFO: Resuming pipeline from existing progress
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

Example 3: Files Exist But No Progress
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. code-block:: bash

    # You have output files from a previous run
    $ ls results/
    aligned.sam  sorted.bam  variants.vcf

    # Run pipeline - files are detected and backfilled
    $ pype pipeline --queue slurm genomic_analysis --input sample1.fq --output results/
    INFO: Starting new pipeline: genomic_analysis
    [SKIP-FILES] Align reads: Backfilling progress
    [SKIP-FILES] Sort BAM: Backfilling progress
    [SKIP-FILES] Call variants: Backfilling progress
    INFO: Pipeline genomic_analysis terminated

Example 4: Multiple Pipeline Instances
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. code-block:: bash

    # Run pipeline for sample1
    $ pype pipeline --progress-file sample1_progress.json --queue slurm analysis --input sample1.fq

    # Run pipeline for sample2 (different progress file)
    $ pype pipeline --progress-file sample2_progress.json --queue slurm analysis --input sample2.fq

    # Resume sample1
    $ pype pipeline --progress-file sample1_progress.json --queue slurm analysis --input sample1.fq

Example 5: Resume with Different Queue
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

.. code-block:: bash

    # Start with SLURM
    $ pype pipeline --queue slurm genomic_analysis --input sample.fq

    # Resume with local queue (e.g., for debugging)
    $ pype pipeline --queue none genomic_analysis --input sample.fq
    INFO: Resuming pipeline from existing progress
    # Progress is preserved, but new jobs run locally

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

1. **Let it auto-resume**: Don't add extra options unless needed. The default behavior is smart.

2. **Use ``--restart`` sparingly**: Only use when you truly want to start fresh.

3. **Check progress files**: Inspect JSON files to see what's been completed::

    $ cat /path/to/logs/pipeline_progress.json | python -m json.tool | less

4. **Backup progress files**: For long-running pipelines, consider backing up::

    $ cp /path/to/logs/pipeline_progress.json /path/to/backups/

5. **Clean up completed pipelines**: Remove progress files for pipelines you won't resume::

    $ rm /path/to/logs/pipeline_progress.json

6. **Use custom progress files for parallel runs**: Avoid conflicts when running multiple instances::

    $ pype pipeline --progress-file run1_progress.json ...
    $ pype pipeline --progress-file run2_progress.json ...

7. **Monitor progress**: Check progress file periodically for long-running pipelines

8. **Don't manually edit progress files**: Use the API if you need to modify progress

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
