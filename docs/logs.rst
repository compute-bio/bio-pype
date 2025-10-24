.. index:: Logs

.. _logs:

Understanding Bio_pype Logs
=========================

Log Structure
-----------

Bio_pype organizes logs hierarchically in PYPE_LOGDIR (default: ~/.bio_pype/logs).
Each pipeline run creates a unique log folder, while progress files persist across runs::

    logs/
    ├── genomic_analysis_progress.json  # Progress file (shared across runs)
    ├── a1b2c3d4_genomic_analysis/      # Run 1: unique ID + pipeline name
    │   ├── genomic_analysis.log        # Main pipeline log
    │   ├── abc123_align_slurm.out      # Job stdout
    │   ├── abc123_align_slurm.err      # Job stderr
    │   └── xyz789_sort_slurm.out
    ├── e5f6g7h8_genomic_analysis/      # Run 2: resume (new unique ID)
    │   ├── genomic_analysis.log
    │   ├── def456_call_vars_slurm.out
    │   └── def456_call_vars_slurm.err
    └── another_pipeline_progress.json  # Progress file for different pipeline

**Key points:**

- **Unique run folders**: Each run gets a unique identifier (UID) + pipeline name
- **Progress files**: Stored at base level (``<pipeline_name>_progress.json``)
- **Separate logs per run**: Each run's logs are isolated for debugging
- **Shared progress**: All runs of the same pipeline share one progress file

Log File Types
------------

pipeline.log
^^^^^^^^^^^
Contains overall pipeline execution information:
- Arguments and configuration used
- Step execution order
- Dependencies between steps
- Resource allocations
- Final status

Example pipeline.log::

    2023-12-05 14:30:22 INFO: Starting pipeline rev_compl_low_fa
    2023-12-05 14:30:22 INFO: Using profile: local
    2023-12-05 14:30:23 INFO: Submitting step reverse_fa to queue slurm
    2023-12-05 14:35:45 INFO: Step reverse_fa completed successfully
    ...

job.log
^^^^^^^
Contains snippet-specific information:
- Input validation
- Command execution
- Output generation
- Resource usage

Example job.log::

    2023-12-05 14:30:23 INFO: Processing input file: sample1.fa
    2023-12-05 14:30:23 INFO: Command: reverse_fa -i sample1.fa -o reversed.fa
    2023-12-05 14:30:24 INFO: Generated output: reversed.fa
    2023-12-05 14:30:24 INFO: Peak memory usage: 2.1GB

queue.log (.out / .err files)
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
Contains queue system output:
- Job submission details
- Resource allocation
- Error messages
- Exit codes

Example stdout file (SLURM)::

    Submitted batch job 123456
    slurmstepd: Job 123456 started on node034
    ...
    slurmstepd: Job 123456 completed with exit code 0

progress.json
^^^^^^^^^^^^^
Contains pipeline execution state (see :ref:`progress` for details):
- Job status tracking
- Queue IDs
- Timestamps
- Dependencies
- Resource requirements

Example progress file::

    {
      "version": "1.0",
      "pipeline_name": "genomic_analysis",
      "created_at": "2025-01-24T10:00:00",
      "jobs": {
        "align_reads_abc123": {
          "status": "COMPLETED",
          "queue_id": "12345",
          "completed_at": "2025-01-24T10:30:00"
        }
      }
    }

**Note:** Progress files are stored at the base log directory level, not inside individual run folders.

Useful Log Commands
----------------

Find recent pipeline runs::

    ls -ltr ~/.bio_pype/logs/*_*/

Find progress files::

    ls ~/.bio_pype/logs/*_progress.json

View progress file (formatted)::

    cat ~/.bio_pype/logs/pipeline_progress.json | python -m json.tool | less

Monitor active pipeline::

    tail -f ~/.bio_pype/logs/<latest_run_folder>/pipeline.log

Check completed jobs in progress::

    cat ~/.bio_pype/logs/pipeline_progress.json | python -m json.tool | grep '"status": "COMPLETED"' | wc -l

Check failed jobs::

    grep -r "ERROR" ~/.bio_pype/logs/*/pipeline.log

Check resume messages::

    grep -r "SKIP-PROGRESS\|SKIP-FILES" ~/.bio_pype/logs/*/pipeline.log

Get resource usage::

    grep "memory usage" ~/.bio_pype/logs/*/pipeline.log

Debug Tips
---------

1. Start with pipeline.log for overall status
2. Check job.log for specific step failures
3. See queue.log for system-level issues
4. Use PYPE_DEBUG=1 for verbose logging::

    export PYPE_DEBUG=1
    pype pipelines my_pipeline ...

Common Issues
-----------

Memory Errors::

    2023-12-05 14:35:45 ERROR: MemoryError in step bwa_mem
    2023-12-05 14:35:45 INFO: Peak memory: 32GB, Allocated: 16GB

Solution: Increase memory in snippet requirements or profile

Queue Timeouts::

    2023-12-05 15:00:00 ERROR: Job exceeded walltime limit

Solution: Adjust walltime in queue configuration
