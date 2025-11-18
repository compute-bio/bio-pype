.. index:: Composite Arguments, Results Pattern, Snippet Outputs

.. _composite_arguments:

Composite Arguments and Snippet Results Pattern
===============================================

This guide explains how snippet **results** (outputs) connect to pipeline **composite arguments** (inputs),
enabling data flow between snippet steps and supporting complex pipelines with multiple interdependent tasks.

Quick Concept
-------------

**The Pattern:**

1. A snippet declares what it **outputs** using the ``results`` section
2. A pipeline step uses those outputs as **inputs** via composite arguments
3. The pipeline's ``result_arguments`` field disambiguates which upstream step instance to reference

.. code-block:: yaml

    # In snippet (defines outputs):
    ## results
    printf 'output_bam: %(output_dir)s/file.bam\n'
    printf 'output_index: %(output_dir)s/file.bam.bai'

    # In pipeline (uses those outputs):
    --bam:
      value:
        snippet_name: minimap2_align
        result_key: output_bam         # Use the "output_bam" from results
        result_arguments:
          --fastq: "%(tumor_reads)s"   # Disambiguate which alignment call
      type: composite_arg

---

Argument Value Syntax Rules
----------------------------

Before diving into composite arguments, understand how pipeline arguments work:

**Allowed patterns:**

1. **Pure variable:** ``--output: "%(variable)s"`` - references a pipeline argument
2. **Pure fixed string:** ``--output: "fixed_output"`` - literal constant value
3. **Composite argument:** Uses special ``composite_arg`` type to reference snippet results

**NOT allowed:**

- **Mixed syntax:** ``--output: "%(variable)s/fixed"`` - cannot mix variables and fixed strings

This design enforces clean data dependencies: every value comes from exactly one source
(user input, previous snippet output, or constant), never a combination.

---

Understanding Snippet Results
-----------------------------

What are Results?
~~~~~~~~~~~~~~~~~

Results are **output definitions** declared in a snippet's ``results`` section.
They map result names to file paths, using placeholder syntax ``%(variable)s``.

**Example from minimap2_align snippet:**

.. code-block:: bash

    ## results

    ```bash
    @/bin/sh, yaml

    printf 'bam: %(output_bam)s\n'
    printf 'index: %(output_bam)s.bai'
    ```

This declares two outputs:
- ``bam`` → the BAM file path
- ``index`` → the BAM index file path

When the snippet runs with arguments ``--output_bam results/sample.bam``,
the results become:
- ``bam: results/sample.bam``
- ``index: results/sample.bam.bai``

How Results Work in Code
~~~~~~~~~~~~~~~~~~~~~~~~~~

The results section is **executable code** that:

1. **Receives snippet arguments** as ``%(variable)s`` placeholders
2. **Computes output paths** dynamically based on those arguments
3. **Returns a YAML dictionary** with result keys and values

This enables the powerful pattern where:

.. code-block:: yaml

    # Snippet receives --out_dir as argument
    # Results dynamically generates:
    file1: %(out_dir)s/file1.txt
    file2: %(out_dir)s/file2.txt
    file3: %(out_dir)s/file3.txt

Each result becomes available for downstream steps to reference.

---

Understanding Composite Arguments
---------------------------------

What are Composite Arguments?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Composite arguments are **input connections** in pipeline steps that pull outputs
from previous steps instead of using pipeline-level arguments.

**Structure:**

.. code-block:: yaml

    --argument_name:
      value:
        snippet_name: <upstream_snippet>
        result_key: <output_key>
        result_arguments: <disambiguation>
      type: composite_arg

**Fields:**

- ``--argument_name``: The argument flag (e.g., ``--bam``, ``--vcf``)
- ``snippet_name``: Which snippet type to pull from (e.g., ``minimap2_align``)
- ``result_key``: Which output from results to use (e.g., ``bam``, ``index``)
- ``result_arguments``: Disambiguate which execution of that snippet (see below)
- ``type: composite_arg``: Marks this as a composite argument

---

The Disambiguation Problem and Solution
----------------------------------------

The Problem: Multiple Instances of the Same Snippet
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

In complex pipelines, you might call the same snippet **multiple times with different inputs**:

.. code-block:: yaml

    # Tumor alignment
    step_tumor_align:
      name: minimap2_align
      type: snippet
      depends_on: []
      arguments:
        --fastq: "%(tumor_reads)s"
        --output_bam: "%(tumor_bam)s"

    # Normal alignment (same snippet, different input)
    step_normal_align:
      name: minimap2_align
      type: snippet
      depends_on: []
      arguments:
        --fastq: "%(normal_reads)s"
        --output_bam: "%(normal_bam)s"

    # Variant calling that needs the TUMOR BAM specifically
    step_call_somatic:
      name: some_tool
      type: snippet
      depends_on: [step_tumor_align, step_normal_align]
      arguments:
        --bam: ???  # Which BAM? tumor or normal?

When you reference ``minimap2_align``, the system has **two different outputs**
(one from tumor, one from normal).

The Solution: result_arguments
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The ``result_arguments`` field specifies **which execution** of the snippet
by matching its input arguments:

.. code-block:: yaml

    step_call_somatic:
      name: some_tool
      type: snippet
      depends_on: [step_tumor_align, step_normal_align]
      arguments:
        --bam:
          value:
            snippet_name: minimap2_align
            result_key: bam
            result_arguments:
              --fastq: "%(tumor_reads)s"  # Get the BAM from the alignment of tumor_reads
          type: composite_arg

The ``result_arguments`` **match the exact inputs** used in the upstream step:

- If upstream had ``--fastq: "%(tumor_reads)s"``, then result_arguments must have the same
- This uniquely identifies which execution to pull from

**Real Example: Tumor-Normal Pipeline**

.. code-block:: yaml

    info:
      arguments:
        tumor_reads: Tumor FASTQ files
        normal_reads: Normal FASTQ files

    steps:
      step_tumor_align:
        name: minimap2_align
        arguments:
          --fastq: "%(tumor_reads)s"
          --output_bam: "%(outdir)s/tumor.bam"

      step_normal_align:
        name: minimap2_align
        arguments:
          --fastq: "%(normal_reads)s"
          --output_bam: "%(outdir)s/normal.bam"

      step_deepsomatic:
        name: deepsomatic
        depends_on: [step_tumor_align, step_normal_align]
        arguments:
          --tumor_bam:
            value:
              snippet_name: minimap2_align
              result_key: bam
              result_arguments:
                --fastq: "%(tumor_reads)s"
            type: composite_arg
          --normal_bam:
            value:
              snippet_name: minimap2_align
              result_key: bam
              result_arguments:
                --fastq: "%(normal_reads)s"
            type: composite_arg

Now the system knows:
- ``--tumor_bam`` gets the output from minimap2_align run with tumor_reads
- ``--normal_bam`` gets the output from minimap2_align run with normal_reads

---

When result_arguments is Empty
------------------------------

If a snippet is **called only once** in the pipeline, you don't need to disambiguate:

.. code-block:: yaml

    result_arguments: {}  # Empty - only one execution exists

**Example:**

.. code-block:: yaml

    info:
      arguments:
        reads: Input FASTQ file
        output_bam: Output BAM file path
        outdir: Output directory

    steps:
      step_align:
        name: minimap2_align
        arguments:
          --fastq: "%(reads)s"
          --output_bam: "%(output_bam)s"

      step_call_variants:
        name: clair3_call
        depends_on: [step_align]
        arguments:
          --bam:
            value:
              snippet_name: minimap2_align
              result_key: bam
              result_arguments: {}
            type: composite_arg

Note: The pipeline passes pure variables (``%(reads)s``, ``%(output_bam)s``) to the snippet.
The snippet's ``results`` section then determines the actual file structure.
Downstream steps use ``composite_arg`` to access those snippet-defined results.

---

Complete Real-World Example
---------------------------

Somatic variant calling with tumor-normal paired samples:

.. code-block:: yaml

    info:
      description: Somatic variant calling pipeline
      api: 2.1.0
      arguments:
        tumor_reads: Tumor FASTQ files
        normal_reads: Normal FASTQ files
        sample_name: Sample identifier
        tumor_bam: Output BAM path for tumor
        normal_bam: Output BAM path for normal
        output_vcf: Output VCF file path
      defaults: {}

    steps:
      step_tumor_align:
        name: minimap2_align
        type: snippet
        depends_on: []
        arguments:
          --fastq: "%(tumor_reads)s"
          --output_bam: "%(tumor_bam)s"

      step_normal_align:
        name: minimap2_align
        type: snippet
        depends_on: []
        arguments:
          --fastq: "%(normal_reads)s"
          --output_bam: "%(normal_bam)s"

      step_somatic_call:
        name: deepsomatic
        type: snippet
        depends_on: [step_tumor_align, step_normal_align]
        arguments:
          --tumor_bam:
            value:
              snippet_name: minimap2_align
              result_key: bam
              result_arguments:
                --fastq: "%(tumor_reads)s"
            type: composite_arg
          --normal_bam:
            value:
              snippet_name: minimap2_align
              result_key: bam
              result_arguments:
                --fastq: "%(normal_reads)s"
            type: composite_arg
          --output_vcf: "%(output_vcf)s"

**Key points:**

- ``step_tumor_align`` and ``step_normal_align`` pass **pure variables** to the snippet
- The minimap2_align snippet's ``results`` section defines the actual BAM file locations
- ``step_somatic_call`` uses **composite arguments** to pull those BAM results from the previous steps
- All argument values follow the rules: pure variable, pure string, or composite_arg - never mixed

---

Summary
-------

**The Flow:**

1. Snippet declares outputs in ``results`` section
2. Pipeline step depends on a previous step that uses that snippet
3. Pipeline step uses ``composite_arg`` to connect to previous step's output
4. ``result_arguments`` ensures correct execution is referenced
5. Data flows automatically from snippet results through the pipeline

See :ref:`snippets` and :ref:`pipelines` for more details.
