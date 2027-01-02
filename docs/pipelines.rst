.. index:: Pipelines

.. _pipelines:

Pipelines
=========

A pipeline file (in YAML format) describes a sequence of computational steps
that transform and connect data. Each step can be either a pipeline (complex
multi-action unit) or a snippet (atomic reusable component). Dependencies
between steps define their execution order.

.. note::
  API 2.1.0 is recommended for new pipelines. It provides a flat, declarative
  structure that is easier to read and write while supporting complex workflows.

Info Section
------------

**Required fields:**

- ``description``: Brief explanation of pipeline purpose
- ``api``: API version (``2.1.0`` recommended, ``2.0.0`` supported)

**Optional fields:**

- ``arguments``: Documentation for pipeline arguments
- ``defaults``: Default values for arguments. Not for a flag
  (``action: store_true``), which is false unless it is given
- ``choices``: Accepted values of an argument
- ``nargs``: Arguments that take more than one value (``'+'``, ``'*'``)
- ``batches``: Batch processing configurations
- ``switches``: Arguments that choose which steps and arguments are part of the
  run, see :ref:`switches`

Only for ``pype run`` (see :ref:`run`):

- ``template_paths``: Paths made from other arguments
- ``template_arguments``: Arguments used in the templates
- ``template_extra_paths``: List of folders to create before the run, for a
  snippet that needs one and does not create it. Same syntax as a template, but
  it can only use the arguments, not the ``template_paths``

Example:

.. code-block:: yaml

    info:
      description: Process multiple FASTA files
      date: 2025-06-01
      api: 2.1.0
      arguments:
        input_dir: Directory containing FASTA files
        output_dir: Output directory for results
      defaults:
        threads: 4
        quality: "high"
      batches:
        sample_sheet:
          required: ["sample_id", "fasta_file"]
          optional: ["quality"]
          snippet: process_fasta


Steps/Items
-----------

**Step types:**

- ``snippet``: Single task execution
- ``pipeline``: Nested pipeline execution
- ``batch_snippet``: Parallel snippet execution across batch items
- ``batch_pipeline``: Parallel pipeline execution across batch items

.. tabs::
   .. tab:: API 2.1.0

      Defines all pipeline components at a single hierarchical level.
      Dependencies determine execution order.

      Each step key is a unique identifier used in ``depends_on`` lists.


      .. code-block:: yaml

          steps:
            step_1_fastq_to_bam:
              name: gatk4_fastq_to_bam
              type: pipeline
              depends_on: []
              arguments:
                --bam_output: '%(bam_markdups)s'
                --sample_name: '%(sample_name)s'
                --fastq_batch: '%(fastq_batch)s'
                --dup_metrics: '%(dup_metrics)s'
                --tmp_dir: '%(tmp_dir)s'

            step_2_base_recalibrator:
              name: gatk_base_recalibrator
              type: snippet
              depends_on: [step_1_fastq_to_bam]
              arguments:
                -i: '%(bam_markdups)s'
                -o: '%(recalibration_table)s'

            step_3_apply_bsqr:
              name: gatk_apply_BSQR
              type: snippet
              depends_on: [step_2_base_recalibrator]
              arguments:
                -i: '%(bam_markdups)s'
                -o: '%(bam_recalibrated)s'
                -r: '%(recalibration_table)s'


      **Dependencies**

      Each step lists the other steps it depends on under depends_on.
      Dependencies define which steps must complete before the current one can run.

      **Rules:**

        - depends_on accepts a list of step IDs (e.g., [step_1_fastq_to_bam]).
        - Steps without dependencies ([]) are roots and execute first.
        - A step can depend on multiple others to represent joins or merges.

      **Example:**

      .. code-block:: yaml

          depends_on: [step_2_prepare_data, step_3_generate_reference]

      **Arguments**

      Arguments define how parameters and data are passed into each pipeline or snippet.
      They correspond to command-line or workflow parameters and can take one of several forms.

      1. Simple Arguments

        Most arguments are direct string references or expressions:

        .. code-block:: yaml

            arguments:
              -i: '%(bam_input)s'
              -o: '%(recalibrated_bam)s'
              --threads: 8


        The value may use string interpolation with pipeline variables (%(variable_name)s).

        A value is either one variable or fixed text, never a mix:
        ``'%(out_dir)s/result.txt'`` is rejected when the pipeline is loaded.
        Build such a path inside the snippet, from separate arguments, or
        derive it with ``template_paths`` (see :ref:`run`).

      2. Multiple Values per Prefix

          Use lists when the same argument appears multiple times:

          .. code-block:: yaml

              arguments:
                -i:
                  - '%(tumor_bam)s'
                  - '%(normal_bam)s'

      3. Extended Argument Objects

          Arguments may include metadata, such as type or special handling flags:

          .. code-block:: yaml

              arguments:
                input_batch:
                  value: '%(intervals)s'
                  type: batch_file_arg


          This supports batched processing or nonstandard argument semantics.

      4. Composite Arguments

          Composite arguments define sub-invocations of other snippets or pipelines.
          They allow dynamically generating intermediate files or results based on other steps.

          .. code-block:: yaml

              arguments:
                -o: '%(pileup_summary_tumor)s'
                -t: '%(tmp_dir)s'
                -i:
                  value:
                    snippet_name: gatk_pileup_summary
                    result_key: table
                    result_arguments:
                      input_batch:
                        value: '%(intervals)s'
                        type: batch_file_arg
                      -o: '%(pileup_summary_tumor)s'
                  type: composite_arg

          How It Works?

          - The value describes the nested snippet to invoke (snippet_name).
          - result_key defines which output from that snippet should be used.
          - result_arguments provides the snippet’s own arguments, written using the same compact syntax.
          - type: composite_arg indicates this argument triggers an internal subtask.

          Composite arguments enable reusable sub-snippets for preprocessing, filtering, or dynamic file generation.

      .. code-block:: yaml

          Example: Combined Pipeline
          info:
            description: Somatic variant calling with pileup summaries
            date: 2024-09-20
            api: 2.1.0

          steps:
            step_1_align:
              name: bwa_mem
              type: snippet
              depends_on: []
              arguments:
                -r: '%(reference)s'
                -1: '%(fastq_1)s'
                -2: '%(fastq_2)s'
                -o: '%(aligned_bam)s'

            step_2_pileup_tumor:
              name: gatk_pileup_summary
              type: snippet
              depends_on: [step_1_align]
              arguments:
                input_batch:
                  value: '%(intervals)s'
                  type: batch_file_arg
                -i: '%(aligned_bam)s'
                -o: '%(pileup_summary_tumor)s'

            step_3_mutect2:
              name: gatk_mutect2
              type: batch_snippet
              depends_on: [step_2_pileup_tumor]
              arguments:
                -i:
                  - '%(bam_tumor)s'
                  - '%(bam_normal)s'
                -n: '%(sample_name_normal)s'
                -o: '%(vcf_output)s'
                input_batch:
                  value: '%(intervals)s'
                  type: batch_file_arg



   .. tab:: API 2.0.0

      .. code-block:: yaml

          info:
            description: Simple FASTA processing pipeline
            date: 2023-12-01
            api: 2.0.0
            arguments:
              input_fa: Input FASTA file
              output_fa: Output FASTA file

          items:
            - name: process_fasta
              type: snippet
              arguments:
                - prefix: -i
                  pipeline_arg: "%(input_fa)s"
                - prefix: -o
                  pipeline_arg: "%(output_fa)s"



      Pipeline Items
      --------------

      Item Types
      ^^^^^^^^^^

      1. snippet: Single task execution
      2. pipeline: Nested pipeline execution
      3. batch_snippet: Parallel snippet execution
      4. batch_pipeline: Parallel pipeline execution

      Arguments
      ^^^^^^^^^

      Arguments connect inputs/outputs between steps:

      .. code-block:: yaml

          arguments:
            - prefix: "-i"  # Command-line flag
              pipeline_arg: "%(input_file)s"  # Reference to pipeline argument
              type: argv_arg  # Argument type (default)

      Available argument types:

      - argv_arg: Command-line argument
      - batch_file_arg: Arguments from batch file
      - batch_list_arg: Arguments from list
      - composite_arg: Arguments from snippet results
      - constant_arg: Fixed value

      Dependencies
      ^^^^^^^^^^^^

      Control execution order and data flow:

      .. code-block:: yaml

          items:
            - name: step2
              type: snippet
              arguments:
                - prefix: -i
                  pipeline_arg: "%(intermediate)s"
                - prefix: -o
                  pipeline_arg: "%(output)s"
              dependencies:
                items:
                  - name: step1
                    type: snippet
                    arguments:
                      - prefix: -i
                        pipeline_arg: "%(input)s"
                      - prefix: -o
                        pipeline_arg: "%(intermediate)s"

      Resource Management
      -------------------

      Override snippet requirements:

      .. code-block:: yaml

          items:
            - name: intensive_step
              type: snippet
              requirements:
                cpu: 8
                mem: "16GB"
                walltime: "12:00:00"

.. _switches:

Switches: More Than One Path
----------------------------

A pipeline can have more than one path, e.g. with or without a normal sample.
``info.switches`` declares what chooses the path, and ``when``, on a step or on
an argument, says for which value it is part of the run:

.. code-block:: yaml

    info:
      description: Somatic calls
      api: 2.1.0
      switches:
        mode: Analysis with or without the normal
      choices:
        mode: [tumor_normal, tumor_only]
      defaults:
        mode: tumor_normal
      template_arguments:
        project_dir: Base folder path
      template_paths:
        calls_dir:
          template: '%(project_dir)s/calls_%(mode)s'
          type: directory
    steps:
      step_align_normal:
        name: align
        type: pipeline
        when: {mode: tumor_normal}
        arguments:
          --sample: '%(sample_normal)s'
          --bam: '%(bam_normal)s'
      step_align_tumor:
        name: align
        type: pipeline
        arguments:
          --sample: '%(sample_tumor)s'
          --bam: '%(bam_tumor)s'
      step_call:
        name: call_variants
        type: snippet
        depends_on: [step_align_normal, step_align_tumor]
        arguments:
          --tumor: '%(bam_tumor)s'
          --normal:
            when: {mode: tumor_normal}
            value: '%(bam_normal)s'
          --outdir: '%(calls_dir)s'

The path is chosen before anything else. What remains is the pipeline you would
have written for that path only: skipping, pruning, ``dry_run`` and ``resume``
work as usual, and nothing of the other path is registered or created.

**An argument is required only if something that is part of the run uses it, and
refused if nothing does.** Here ``--sample_normal`` and ``--bam_normal`` are:

- asked by default. If they are forgotten the command stops: ``required with
  --mode tumor_normal: --sample_normal, --bam_normal``;
- not asked with ``--mode tumor_only``. If they are given the command stops:
  ``not used with --mode tumor_only: ...``.

So a missing value never changes the analysis, only a switch does. Don't give
``None`` as default to an argument that one path needs: it removes this check.

Rules
~~~~~

- A switch has a name and a description, as in ``arguments``, and must be
  declared. With ``choices`` it takes one of them, without it is a flag:
  ``when: {exome: true}`` or ``when: {exome: false}``.
- Without a default, a switch with ``choices`` must always be given.
- More switches in one ``when`` must all match. A list means any of its values:
  ``when: {aligner: [bwa, minimap2]}``.
- On an argument, ``when`` goes next to ``value``. It works in a list, in
  ``result_arguments``, inside a ``batch_list_arg`` and in ``clean_after`` too,
  but not on a whole ``batch_list_arg`` or ``batch_file_arg``: use two steps.
- To choose between two values, give both:

  .. code-block:: yaml

      --bed:
        - when: {exome: true}
          value: '%(targets)s'
        - when: {exome: false}
          value: '%(genome)s'

- A step that depends on a removed step waits for what the removed step depended
  on. It can wait for a bit more than needed, never for less.
- A switch is also a normal argument: ``%(mode)s`` works in a template or to
  pass it on.

A mistake in a ``when`` (a switch that is not declared, a value it can't have)
is an error when the pipeline is loaded. ``pype validate`` checks every path:
e.g. it reports a snippet that requires ``--normal`` in the path without it.

Sub-pipelines
~~~~~~~~~~~~~

A ``when`` sees only the switches of its own pipeline. Pass them on as any other
argument (the names can be different), with the same ``when`` on the arguments
of one path:

.. code-block:: yaml

    step_calls:
      name: somatic_calls
      type: pipeline
      arguments:
        --mode: '%(mode)s'
        --bam_normal:
          when: {mode: tumor_normal}
          value: '%(bam_normal)s'
        --exome:                      # a flag
          value: '%(exome)s'
          action: store_true

The same check on the arguments is done for each sub-pipeline. In a
``batch_pipeline`` the switch can be a column of the batch file, one value for
each sample. Write ``None`` in the columns that a sample doesn't use.

Things to know
~~~~~~~~~~~~~~

- A step is skipped if its results exist, whatever the switch. If two paths
  write different results to the same place, the second run keeps those of the
  first. Put the switch in the path, as ``calls_%(mode)s`` above.
- ``pype validate`` sees what a snippet declares. If ``--normal`` is optional but
  the code needs it, only a real run shows it.
- Release candidates before ``2.0.99rc16`` ignore ``when`` and run every path.

DAG Execution Model
-------------------

Bio-Pype uses a Directed Acyclic Graph (DAG) model to execute pipeline steps
efficiently and correctly.

**How It Works**

Bio-Pype builds a flat dependency graph where:

1. **All steps coexist at the same level**: No nested hierarchies of
   dependencies
2. **Topological ordering**: Steps execute in the order determined by their
   dependencies using Kahn's algorithm
3. **Single execution guarantee**: Each step runs exactly once, regardless of
   how many downstream steps depend on it

**Why This Design**

When a step has multiple downstream dependencies, it needs to run only once with
results available to all dependents. This prevents redundant computation and
ensures efficient resource usage.

**Example:**

Consider a pipeline where multiple processing steps both depend on data
preparation::

    prepare_data (root)
        ├── process_type_a (depends on prepare_data)
        └── process_type_b (also depends on prepare_data)

With DAG execution: **prepare_data runs once**, and both type_a and type_b use
the same prepared data.

**Topological Sorting Example**

For this dependency structure::

    steps:
      step_1_prepare:         # No dependencies - runs first
        depends_on: []
      step_2_process_a:       # Depends on step_1
        depends_on: [step_1_prepare]
      step_2_process_b:       # Also depends on step_1
        depends_on: [step_1_prepare]
      step_3_aggregate:       # Depends on both step_2s
        depends_on: [step_2_process_a, step_2_process_b]

Execution order is determined by topological sorting::

    Execution Order:
    1. step_1_prepare          (no dependencies, start)
    2. step_2_process_a        (after step_1 completes)
    3. step_2_process_b        (after step_1 completes)
    4. step_3_aggregate        (after both step_2s complete)

**Depending on a step inside a sub-pipeline**

A ``depends_on`` entry may name a step inside a ``pipeline`` or
``batch_pipeline`` step with a dotted path, at any depth. The step then waits
only for that sub-step, not for the whole sub-pipeline::

    steps:
      step_align:              # runs pipeline align_lanes
        ...
      step_calls:
        depends_on:
        - step_align.step_bqsr                      # one level down
        - step_align.step_qc_bam.step_mosdepth      # two levels down

Every segment but the last must be a pipeline step, and each must exist in the
pipeline the previous one runs; anything else is reported when the pipeline is
loaded. On a ``batch_pipeline`` the reference covers that sub-step in every
iteration.

When the dependent step is itself a pipeline, the narrower wait applies to all
of its steps. A step inside it that reads the outputs of other sub-steps (a
MultiQC report reading every QC metric, for instance) is then no longer
covered, and is better placed at the top level with its own dependencies.

**Benefits**

- No duplicate execution of shared dependencies
- Correct execution order guaranteed
- Support for complex dependency graphs
- Proper data flow between steps

See :ref:`progress` for details on the deduplication strategy.

Job Deduplication and Batch Items
----------------------------------

Bio-Pype tracks and deduplicates jobs intelligently to handle both:

- Resuming previously completed work
- Tracking each item in batch processing separately

**How Job Matching Works**

Jobs are matched by **both their name and their command string**.
This ensures precise tracking of which specific work has completed.

For example::

    # Scenario: Batch processing 3 samples with same step
    prepare_sample:
      name: "process_sample"
      command: "bash process.sh --sample sample1.txt"

    prepare_sample:
      name: "process_sample"
      command: "bash process.sh --sample sample2.txt"

    prepare_sample:
      name: "process_sample"
      command: "bash process.sh --sample sample3.txt"

    # Each gets a separate progress entry because commands differ
    # This allows batch items to track independently

**Implementation**

When executing a step, the pipeline:

1. Builds a command string from the step name and arguments
2. Searches for existing jobs with matching name AND command
3. Reuses existing job if both match (skip execution)
4. Creates new job if no match found

Code reference (pype/utils/pipeline.py)::

    command = " ".join(map(str, [item.name] + arg_str)) if arg_str else item.name

    # Try to find existing job matching BOTH name and command
    existing_job = None
    for jid, job in progress.jobs.items():
        if job.name == friendly_name and job.command == command:
            existing_job = jid
            break

    if not existing_job:
        progress.add_job(job_id, friendly_name, command, ...)
    else:
        job_id = existing_job  # Reuse existing

**Design Benefits**

- **Precise batch tracking**: Each batch item is tracked independently based on
  what it actually executes
- **Correct resume behavior**: On resume, identical work is skipped while
  variations are re-evaluated
- **Accurate runtime tracking**: pipeline_runtime.yaml reflects exactly which
  commands have completed, not just names
- **Parametric pipeline support**: Pipelines with varying arguments are properly
  handled

**Example: Batch Processing Pipeline**

.. code-block:: yaml

    steps:
      step_1_prepare:
        name: prepare_data
        type: snippet
        depends_on: []
        arguments:
          -i: raw_data.txt
          -o: '%(prepared_data)s'

      step_2_process_batch:
        name: process_sample
        type: batch_snippet
        depends_on: [step_1_prepare]
        arguments:
          batch_snippet: process_snippet
          input_batch:
            value: '%(sample_list)s'
            type: batch_file_arg
          -o: '%(output_prefix)s_%(batch_item)s.txt'

    # When executed with 3 samples:
    # - step_1_prepare: Creates 1 job (prepare_data command)
    # - step_2_process_batch: Creates 3 jobs (one for each sample)
    #
    # Progress tracking:
    # - 4 separate job entries in pipeline_runtime.yaml
    # - step_1_prepare: runs once, results available to all batch items
    # - Each batch item: tracks independently on resume

.. _final_outputs:

Final Outputs and the Run Manifest
----------------------------------

Every pipeline run writes ``pipeline_outputs.tsv`` into its log directory,
listing every output file the run declared. It is a tab-separated file with
five columns:

.. code-block:: text

    snippet_name    step_name       result_key  path                          final
    dorado_align    step_dorado     cram        /project/bam/NORMAL.cram      false
    dorado_align    step_dorado     cram_crai   /project/bam/NORMAL.cram.crai false
    wakhan          step_wakhan     segments    /project/scna/NORMAL.bed      true

- ``snippet_name``: the snippet that produces the file
- ``step_name``: the step id it ran as, so batch iterations of one snippet stay
  distinguishable
- ``result_key``: the key under which the snippet's ``results()`` returned the
  path
- ``path``: the output path
- ``final``: whether the step tagged this result key as a deliverable

The rows come from each snippet's ``results()`` dictionary, so a snippet that
returns several files contributes one row per file. Use the manifest to collect
a run's deliverables without having to walk the log tree.

Tagging Deliverables
~~~~~~~~~~~~~~~~~~~~

By default every output is an intermediate (``final`` is ``false``). A step can
mark which of its results are deliverables with the optional ``final_outputs``
key, which takes a list of **result keys** (not paths):

.. code-block:: yaml

    steps:
      step_wakhan:
        name: wakhan_hapcorrect
        type: batch_snippet
        depends_on: [step_dorado]
        final_outputs:
          - segments
          - plots
        arguments:
          --tumor_bam: '%(cram)s'

Those results are then written with ``final`` set to ``true`` in
``pipeline_outputs.tsv``.

The keys must match what the snippet's ``results()`` returns. A key the snippet
never produces can never be satisfied, so the step is not treated as complete
and a warning is logged. ``pype validate`` reports it as an error before the
pipeline runs:

.. code-block:: text

    final_outputs key 'segement' is not a result of snippet 'wakhan_hapcorrect'
    (available: plots, segments)

Reusing Finished Work
~~~~~~~~~~~~~~~~~~~~~

Tagging deliverables does more than label the manifest. When every key listed in
``final_outputs`` exists on disk, the step is treated as permanently complete,
even if the inputs it consumed are long gone. The upstream steps that existed
only to feed it are then cancelled rather than rebuilt.

This is what makes a clean-up-and-extend workflow practical:

1. Run the pipeline to completion.
2. Delete the intermediates, which are every row with ``final`` set to
   ``false`` in ``pipeline_outputs.tsv``.
3. Later, add a step, or run a related pipeline that shares the same
   sub-pipelines.

Only the genuinely new work runs. The deleted intermediates are not recreated,
because nothing that still has to run depends on them.

Cancellation happens while jobs are still ``pending`` in
``pipeline_runtime.yaml``, before anything is submitted, so no job reaches the
scheduler only to be killed. A step is never cancelled if it declares
``final_outputs`` of its own that are missing, or if any of its other consumers
still has work to do. A shared intermediate feeding both a finished step and a
newly added one is therefore rebuilt, as it must be.

Batch steps
^^^^^^^^^^^

A batch step counts as complete only when **every** iteration has its final
outputs. A half-finished batch keeps its feeders.

This matters because iterations can have different dependencies, especially
under :ref:`batch_align`, so a feeder that an unfinished iteration still needs
must survive. Consider a per-sample alignment feeding a per-sample analysis,
where the run dies after the first two samples finish: samples three and four
have neither an alignment nor a deliverable, and their alignment jobs have to
run on the restart.

.. note::

   The rule is deliberately conservative and currently costs some rebuilding.
   If you delete the intermediates of a finished donor and then add one more
   sample, the whole step is incomplete again, so the feeders for the samples
   that were already finished are re-run along with the new one. Finer,
   per-iteration pruning is planned; until then, prefer adding new samples
   before cleaning up intermediates if the feeding steps are expensive.

Cleaning Up Intermediates
~~~~~~~~~~~~~~~~~~~~~~~~~

A ``snippet`` step can remove files it has finished with using the optional
``clean_after`` key. It is a list of values written exactly like argument
values, so templates and composite arguments both work. No flag is given,
because nothing is passed to the snippet:

.. code-block:: yaml

    steps:
      step_gather:
        name: gatk_gather_bqsr_reports
        type: snippet
        depends_on: [step_bqsr]
        clean_after:
          - '%(partials_dir)s'
          - type: composite_arg
            value:
              snippet_name: gatk_base_recalibrator
              result_key: report
              result_arguments:
                --out: '%(bsqr_table)s'
        arguments:
          --input: '%(bsqr_table)s'

When the job of that step completes, the queue removes the resolved paths
through the storage backend, so the same declaration works on a local
filesystem and on a cloud queue. On the Scaleway queue the registry entries are
dropped and a snapshot is deleted once nothing in the registry names it any
more.

Nothing is removed when the job fails or is cancelled, so a resume still finds
its inputs. The step that declares ``clean_after`` should be the last consumer
of the files: Bio-Pype does not check whether another step still needs them.
Give the producer ``final_outputs`` so that a later run treats it as complete
instead of rebuilding what was cleaned. ``clean_after`` is accepted on
``snippet`` steps only.

Not Waiting for a Step
~~~~~~~~~~~~~~~~~~~~~~

A step normally hands its jobs to the steps that depend on it, which then wait
for them. ``mute: true`` makes a step hand on only what it was itself waiting
for: it still runs, but nothing downstream waits for it or is cancelled when it
fails.

.. code-block:: yaml

    steps:
      step_qc_plot:
        name: plot_qc
        type: snippet
        depends_on: [step_align]
        mute: true
        arguments:
          --input: '%(bam)s'

Use it for a side branch whose result nothing else reads, such as a plot or a
notification. A step that depends on a muted one starts as soon as the muted
step's own dependencies are done, so never mute a step whose outputs are
consumed.

Output Path Conflicts
~~~~~~~~~~~~~~~~~~~~~

While building the manifest, Bio-Pype also checks that two different snippets
never claim the same output path. If they do, the run stops before submitting
anything:

.. code-block:: text

    Output path conflict: sort_bam result 'bam' -> /project/aligned.bam
    already claimed by a different snippet

This usually means two steps were given the same output argument by mistake.
Note that the *same* snippet producing the *same* outputs twice is not a
conflict: that case is deduplicated and both steps share one job. The shared
job waits for the upstream jobs of every step it stands for, so it runs once,
after all of them.

Running Pipelines
-----------------

Basic execution::

    pype pipelines my_pipeline --input input.fa --output output.fa

With specific queue::

    pype pipelines --queue slurm my_pipeline --input input.fa --output output.fa

Batch processing::

    pype pipelines my_pipeline --sample_sheet samples.tsv

Complete Example
----------------

Here's a tested example combining multiple features:


.. tabs::

   .. tab:: API 2.1.0

      .. literalinclude:: ../test/data/pipelines/rev_compl_low_fa_210.yaml
        :language: yaml
        :caption: Complete pipeline example
        :name: complete-pipeline

   .. tab:: API 2.0.0

      .. literalinclude:: ../test/data/pipelines/rev_compl_low_fa.yaml
        :language: yaml
        :caption: Complete pipeline example
        :name: complete-pipeline

This pipeline:

1. Takes a FASTA file as input
2. Reverses the sequences
3. Creates complement sequences
4. Converts to lowercase
5. Demonstrates dependency management

--------------

Quick Reference
---------------

Info Section
~~~~~~~~~~~~

**Required:** ``description``, ``api``

**Optional:** ``arguments``, ``defaults``, ``choices``, ``nargs``, ``batches``,
``switches``, ``template_paths``, ``template_arguments``,
``template_extra_paths``

Step Structure (API 2.1.0)
~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: yaml

   steps:
     step_id:
       name: snippet_or_pipeline_name
       type: snippet|pipeline|batch_snippet|batch_pipeline
       depends_on: [list_of_step_ids]
       final_outputs: [result_keys_to_tag_as_deliverables]   # optional
       clean_after: [paths_to_remove_when_done]              # optional, snippet only
       batch_align: {dep_step: shared_key}                   # optional, batch steps
       when: {switch: value}                                 # optional, see Switches
       mute: true                                            # optional
       requirements: {mem: 64gb}                             # optional
       arguments:
         --arg: value

Any other key is an error when the pipeline is loaded. ``final_outputs`` goes on
the steps that run a snippet: for a sub-pipeline, declare it inside that pipeline.

See :ref:`final_outputs` for ``final_outputs`` and the run manifest.

Argument Types
~~~~~~~~~~~~~~

- Simple: ``--arg: '%(variable)s'`` or ``--arg: fixed_value``
- List: ``--arg: ['%(val1)s', '%(val2)s']``
- Batch file: ``value: '%(var)s'`` with ``type: batch_file_arg``
- Batch list: ``value: {dict-of-lists or list-of-dicts}`` with
  ``type: batch_list_arg``
- Composite: ``value: {snippet_name, result_key, result_arguments}`` with
  ``type: composite_arg``

See :ref:`composite_arguments` for details on composite arguments.

See :ref:`batch_list_arguments` for details on batch list arguments and dynamic
batch expansion.
