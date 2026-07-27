.. index:: Batch File Arguments, Sample Sheets, Column Filtering

.. _batch_file_arguments:

Batch File Arguments and Column Filtering
==========================================

This guide explains how to use ``batch_file_arg`` to drive a ``batch_snippet``
or ``batch_pipeline`` from an external tab-separated file (a "sample sheet"),
and how to use ``columns`` to reuse a single batch file across steps that
only need a subset of its columns.

See :ref:`batch_arguments` for what is common to all batch steps, including
``batch_align`` for per-iteration dependencies between them.

Overview
--------

A ``batch_file_arg`` reads a tab-separated file where the header row names
the arguments and each subsequent row is one batch item:

.. code-block:: text

    --f1        --f2        --out
    lane1_R1    lane1_R2    lane1.bam
    lane2_R1    lane2_R2    lane2.bam

.. code-block:: yaml

    step_align:
      name: gatk_bwa_mem
      type: batch_snippet
      depends_on: []
      arguments:
        input_batch:
          value: "%(fastq_batch)s"
          type: batch_file_arg
        -r: "%(reference)s"

Every column in the header becomes an argument key, and every row is run as
one independent invocation of the target snippet. The column names must
match the flags the snippet actually accepts (``--f1``, ``--f2``, ``--out``
in the example above).

Reusing One Batch File Across Steps
------------------------------------

It's common for a single batch file to describe everything an upstream
snippet needs (e.g. read pairs, output paths, sample metadata for
``gatk_bwa_mem``), while a *different* step in the same pipeline also wants
to iterate over the same rows but only needs a subset of the columns (e.g. a
``fastqc`` step that only cares about the fastq paths, not the BAM output
path or sample name).

Because ``batch_file_arg`` forwards every column from the file verbatim,
feeding the same file to a second, narrower snippet will fail as soon as the
extra columns don't match that snippet's own arguments:

.. code-block:: text

    fastqc: error: unrecognized arguments: --sample-name BIT14-p12 --out /path/to/lane.bam

The ``columns`` Attribute
--------------------------

``columns`` restricts (and optionally renames) which columns from the batch
file are forwarded for a given step. It accepts two forms:

**List form**: keep only the listed columns, unchanged:

.. code-block:: yaml

    step_fastqc:
      name: fastqc
      type: batch_snippet
      depends_on: []
      arguments:
        input_batch:
          value: "%(fastq_batch)s"
          type: batch_file_arg
          columns: [--f1, --f2]
        -o: "%(out_qc)s"
        -t: "%(tmp_dir)s"

Given the batch file above (with an extra ``--sample-name`` column, say),
each row is now filtered down to just ``{"--f1": ..., "--f2": ...}`` before
being passed to ``fastqc``; ``--sample-name`` and ``--out`` are dropped.

**Dict form**: keep only the listed source columns and rename each to the
target key the consuming snippet expects:

.. code-block:: yaml

    columns:
      --fastq1: --f1
      --fastq2: --f2

Any column not present as a key in ``columns`` is dropped, regardless of
form. A column listed in ``columns`` that isn't present in the file is
simply never matched, which lets the same mapping tolerate more than one
possible header spelling:

.. code-block:: yaml

    columns:
      --fastq1: --f1
      -1: --f1
      --fastq2: --f2
      -2: --f2

Here, whichever of ``--fastq1``/``-1`` actually appears in a given batch
file's header is used; the other is a no-op.

Without ``columns``, behavior is unchanged from before: every column in the
file is forwarded as-is. Most pipelines, where a batch file is designed
around a single consuming step, don't need it. It's best practice to add
``columns`` whenever the same batch variable feeds more than one step, so
each step only receives what it can actually use.

Validation
----------

If ``columns`` is set and *none* of the batch file's header columns match
any key in it, the step fails immediately with a clear error naming the
batch file, the expected columns, and the actual header found, rather than
silently producing empty argument dicts or failing deep inside the
consuming snippet's own argument parsing:

.. code-block:: text

    Error in batch_snippet 'fastqc': Argument error: None of the columns
    configured in 'columns' (['--f1', '--f2']) were found in the batch file
    header (['--sample-name', '--out']) of '/path/to/batch.txt'

This only catches a *complete* mismatch (e.g. the wrong batch file wired to
a step, or every column misspelled). A partially wrong ``columns`` mapping
(where most columns match and one is misspelled) is not caught here; the
misspelled column is simply dropped like any other unlisted column, and the
consuming snippet will typically fail on a missing required argument
instead.

See Also
--------

- :ref:`batch_arguments` for what applies to every batch step: choosing between
  the two batch argument types, and controlling dependencies between batch steps
  with ``batch_align``
- :ref:`batch_list_arguments` for batch items defined inline or generated
  dynamically instead of from an external file
- :ref:`pipelines` for general pipeline documentation
- :ref:`snippets` for snippet argument definitions
