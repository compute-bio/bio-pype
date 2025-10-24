.. index:: Pipelines

.. _pipelines:

Pipelines
=========

A pipeline file (in YAML format) describes a sequence of computational steps that transform and
connect data.
Each step can be either a pipeline (complex multi-action unit) or a snippet (atomic reusable
component).
Dependencies between steps define their execution order.
The file can be written using different API styles, which are described below

.. note::
  The API 2.1.0 pipeline structure is designed to be readable, declarative, and easy to write and parse, while
  preserving full expressiveness for complex workflows (including batched, composite, and dependent
  pipeline steps) as API 2.0.0. In fact, the API 2.1.0 is the suggested format to use for all new pipelines.

Info Section
------------

Required Fields
^^^^^^^^^^^^^^^

- description: Brief explanation of pipeline purpose
- api: API version indicating in which format version the file will be parsed

Optional Fields
^^^^^^^^^^^^^^^

- arguments: Documentation for pipeline arguments
- defaults: Default values for arguments
- batches: Batch processing configurations

Example with all fields:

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


.. tabs::
   .. tab:: API 2.1.0

      Defines all pipeline components at a single hierarchical level.
      Dependencies determine execution.

      Each step key (step_1_align_reads, step_2_recalibrate, etc.) is a unique identifier for referencing that step in dependencies.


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
      ------------

      Item Types
      ^^^^^^^^^

      1. snippet: Single task execution
      2. pipeline: Nested pipeline execution
      3. batch_snippet: Parallel snippet execution
      4. batch_pipeline: Parallel pipeline execution

      Arguments
      ^^^^^^^^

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
      ^^^^^^^^^^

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
      ----------------

      Override snippet requirements:

      .. code-block:: yaml

          items:
            - name: intensive_step
              type: snippet
              requirements:
                cpu: 8
                mem: "16GB"
                walltime: "12:00:00"

Running Pipelines
--------------

Basic execution::

    pype pipelines my_pipeline --input input.fa --output output.fa

With specific queue::

    pype pipelines --queue slurm my_pipeline --input input.fa --output output.fa

Batch processing::

    pype pipelines my_pipeline --sample_sheet samples.tsv

Complete Example
-------------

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

