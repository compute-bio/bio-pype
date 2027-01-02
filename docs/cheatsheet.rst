.. index:: Cheat sheet

.. _cheatsheet:

Cheat Sheet
===========

The rules and code blocks for writing snippets, profiles and pipelines on one
page. Each section is short on purpose and links to the full reference. It is
written to be read in one pass, by a person or by a coding assistant, before
writing or reviewing a workflow.

.. contents::
   :local:
   :depth: 1

--------------

Workspace
---------

::

   my_workflow/
   ├── snippets/    __init__.py  <name>.md  <name>.py
   ├── pipelines/   __init__.py  <name>.yaml
   └── profiles/    __init__.py  <env>.yaml  <env>.yaml.spec

- A snippet, pipeline or profile is named by its **filename**, never by its
  title. A ``.py`` snippet's main function has the same name as the file.
- ``PYPE_MODULES`` points at the workspace root.
- By convention a snippet that only exists to build a profile starts with
  ``_`` (``_download_fa``, ``_index_minimap2_fa``).
- Check everything after every edit: ``pype validate all --workspace .``, then
  plan a run with ``--queue dry_run`` before using real compute.

--------------

The one storage rule
--------------------

Every chunk of a markdown snippet, and every ``Command`` of a python snippet,
is one unit of storage. On a copy on write backend (the Scaleway queue) each
``Command`` gets its own scratch volume. When it closes, the declared outputs
that hold a result are snapshotted and everything else is discarded with the
volume, ``%(pype_tmp)s`` included. On a local filesystem nothing is discarded,
so a snippet that breaks this rule works on a laptop and then fails, or leaks
storage, on a cloud queue. See :ref:`storage_backends`.

.. list-table::
   :header-rows: 1
   :widths: 45 55

   * - Data flow
     - Verdict
   * - Pipe between chunks (``stdout=<next>``) or commands (``b.pipe_in(a)``)
     - Best. Nothing is written.
   * - A temporary file written and read inside **one** chunk or ``Command``
     - Fine. Put it under ``%(pype_tmp)s``.
   * - A file in ``%(pype_tmp)s`` read by a **later** chunk or ``Command``
     - Broken on copy on write: the file is gone.
   * - An extra file written into a directory that also holds a result
     - Stranded: it is snapshotted with the result, nothing in the pipeline
       names it, so ``clean_after`` can never remove it.
   * - An intermediate a later chunk must read
     - Make it a ``results`` key, read it with ``_input_: results_<key>``,
       remove it downstream with ``clean_after``.
   * - A directory a tool needs writable (``sort -T``) but nobody keeps
     - md: ``_output_: tmp`` with no result under it. py:
       ``add_output(tmp, harvest=False)``. Mounted, never snapshotted.

Corollaries:

- Several tools that share a container: one chunk with a shell pipeline, not
  one chunk per tool.
- Several tools in different containers: one chunk per tool joined by
  ``stdout=``, which also keeps each container small.
- Never write output next to the input "because it is convenient": write it
  where ``results`` says it is.

--------------

Markdown snippet
----------------

Full reference: :ref:`snippets`.

.. code:: markdown

   # Align reads and sort

   Free text for humans: what it does, what it assumes about its inputs.

   ## description

   Align a FASTQ pair with minimap2 and write a sorted, indexed BAM

   ## requirements

   ```yaml
   ncpu: 8
   time: '24:00:00'
   mem: 16gb
   ```

   ## results

   ```python
   @/usr/bin/env python3, json

   import json

   out = '%(output)s'
   print(json.dumps({"bam": out, "bai": out + ".bai"}))
   ```

   ## name

   ```bash
   @/bin/sh
   echo "align_$(basename '%(output)s' .bam)"
   ```

   ## arguments

   1. f1/1
       - help: First mate FASTQ
       - type: str
       - required: true
   2. f2/2
       - help: Second mate FASTQ, single end when omitted
       - type: str
   3. output/o
       - help: Output BAM
       - type: str
       - required: true
   4. preset/x
       - help: minimap2 preset
       - type: str
       - default: sr
       - choices: sr map-ont

   ## snippet

   > _input_: f1 f2 profile_genome_mmi

   ```bash
   @/bin/bash, align, stdout=sort, namespace=minimap2

   set -euo pipefail
   f2='%(f2)s'
   [ "$f2" = None ] && f2=
   minimap2 -t %(requirements_ncpu)s -ax %(preset)s \
       '%(profile_genome_mmi)s' '%(f1)s' $f2
   ```

   > _output_: output

   ```bash
   @/bin/bash, sort, namespace=samtools

   set -euo pipefail
   samtools sort -@ %(requirements_ncpu)s -T '%(pype_tmp)s/sort' \
       --write-index -o '%(output)s##idx##%(output)s.bai' -
   ```

**Sections**: title, ``description``, ``requirements``, ``results``,
``arguments`` and ``snippet`` are required; ``name`` is optional and should
make each job name unique (one per sample, interval, lane).

**Arguments**

- ``long/short``. Always reference the **long** name: ``%(output)s``.
- ``type``: ``str``, ``int`` or ``float``. A flag is ``action: store_true``
  and renders as ``True`` or ``False``.
- ``nargs``: ``*``, ``+``, ``?`` or a number. A list renders space separated.
- Optional argument: leave ``default`` out. It renders as ``None`` (test for
  it, as with ``f2`` above) and an ``_input_``/``_output_`` naming it binds
  nothing.
- A default is taken as written: ``default: ''`` is two quote characters. For
  an empty string write ``default:`` with nothing after it.

**Template keys** available in every chunk, results and name included:

.. list-table::
   :widths: 40 60

   * - ``%(<argument>)s``
     - the argument value (long name)
   * - ``%(profile_<key>)s``
     - a profile ``files`` **or** ``variables`` entry (one shared namespace,
       so keys must not repeat across the two)
   * - ``%(profile_name)s``, ``%(profile_genome_build)s``
     - the active profile
   * - ``%(results_<key>)s``
     - a path this snippet's ``results`` returns
   * - ``%(requirements_ncpu)s``, ``%(requirements_mem)s``,
       ``%(requirements_time)s``
     - the **effective** requirements, after step and API overrides;
       ``mem`` is an integer in MB
   * - ``%(pype_tmp)s``
     - scratch for this chunk only (see `The one storage rule`_)

Code is expanded with Python ``%`` formatting, so a literal percent sign is
``%%`` (``date +%%Y``, ``printf '%%s\n'``). ``%(x)i`` and ``%(x)f`` format a
number.

**Chunk header**: ``@<interpreter>, <chunk_name>[, namespace=<program>][,
stdout=<next_chunk>]``. ``namespace`` is a key of the profile's ``programs``;
without it the chunk runs on the host, so give one to every chunk that runs a
tool. ``results`` and ``name`` chunks take ``@<interpreter>, json|yaml`` and
``@<interpreter>``.

**Inputs and outputs** are declared on the lines before a chunk and are what
a container mounts. Undeclared paths work locally and fail in a container.

.. list-table::
   :widths: 25 75

   * - ``> _input_: x``
     - exactly the path in ``x``
   * - ``> _input_: x*``
     - ``x`` and everything that starts with it (``genome.fa``, ``.fai``)
   * - ``> _input_: x..``
     - same basename, any extension (``a.bam``, ``a.bai``)
   * - ``> _input_: x~``
     - the whole directory containing ``x`` (read only: never put an output
       inside it)
   * - ``> _output_: x``
     - a file or directory written by the chunk. Snapshotted only when a
       ``results`` path is, or lies under, it.

Declare profile files too (``profile_genome_fa*``). An ``_input_`` naming a
``results_<key>`` is an intermediate of this snippet: mounted, but not counted
as input data.

--------------

Python snippet
--------------

A ``.py`` snippet is supported for logic that needs real code. Its structure
beyond the contract below is up to the author. Full reference:
:ref:`snippets`.

.. code:: python

   from pype.process import Command


   def requirements():
       return {"ncpu": 8, "time": "24:00:00", "mem": "16gb"}


   def results(argv):
       out = argv.get("--out", argv.get("-o"))
       return {"bam": out, "bai": f"{out}.bai"}


   def friendly_name(argv):                      # optional, like ## name
       return f"align_{argv.get('--out', argv.get('-o'))}"


   def add_parser(subparsers, module_name):
       return subparsers.add_parser(module_name, help="Align and sort",
                                    add_help=False)


   def align_sort(subparsers, module_name, argv, profile, log):
       parser = add_parser(subparsers, module_name)
       parser.add_argument("-1", "--f1", required=True, help="first mate")
       parser.add_argument("-o", "--out", required=True, help="output BAM")
       args = parser.parse_args(argv)
       mmi = profile.files["genome_mmi"]

       align = Command(f"minimap2 -ax sr {mmi} {args.f1}", log, profile,
                       name="align")
       align.add_namespace(profile.programs["minimap2"])
       align.add_input(args.f1)
       align.add_input(mmi)

       sort = Command(f"samtools sort --write-index "
                      f"-o {args.out}##idx##{args.out}.bai -",
                      log, profile, name="sort")
       sort.add_namespace(profile.programs["samtools"])
       sort.add_output(args.out)
       sort.add_output(f"{args.out}.bai")

       sort.pipe_in(align)
       sort.run()
       sort.close()

- Required: ``requirements()``, ``results(argv)``, ``add_parser(subparsers,
  module_name)`` and a function named like the file taking ``(subparsers,
  module_name, argv, profile, log)``. ``friendly_name(argv)`` is optional.
- ``argv`` in ``results`` is keyed by the flag as the caller wrote it, so
  accept the long and the short form.
- Profile access: ``profile.files``, ``profile.variables``,
  ``profile.programs``, ``profile.genome_build``.
- ``Command`` is what a markdown chunk becomes, with the same storage rule:
  ``add_namespace`` for the program, ``add_input`` for every file read
  (``match="recursive"`` is the ``*`` suffix), ``add_output`` for every file
  or directory written, ``add_output(path, harvest=False)`` for a writable
  directory nobody keeps, ``pipe_in`` to chain. ``run()`` and ``close()`` on
  the last command of a chain; ``close()`` raises if any stage failed.

--------------

The results contract
--------------------

``results`` is the most important function a snippet has. Pipelines never
read a snippet's outputs from disk to wire steps: they **call** ``results``
with arguments. ``composite_arg``, ``final_outputs``, ``clean_after``, job
deduplication, the run manifest and the output conflict check all depend on
it.

- It is a pure function of its arguments. It runs before the snippet does, so
  it must not read the filesystem or depend on what exists.
- It may receive only part of the arguments (only those a ``composite_arg``
  passes in ``result_arguments``): use only what it needs and give the rest
  defaults.
- Decide by the shape of a value, never by whether a file exists, so the
  answer at submission and at run time is the same.
- Return every file the snippet writes that anyone may need, including indexes
  (``bai``, ``tbi``). Every returned path must really be written.
- A scatter snippet returns a **list** under one key (``intervals:
  [0000.interval_list, ...]``), computed from its arguments, and checks after
  running that the tool produced exactly those files.

--------------

Profiles
--------

A profile is the environment: reference files, constants and how each program
runs. Full reference: :ref:`profiles`.

.. code:: yaml

   info:
     description: hg38 on docker
     date: '2026-12-18'
   genome_build: hg38
   files:
     genome_fa: /ref/hg38/genome.fa
     genome_mmi: /ref/hg38/genome_sr.mmi
   variables:
     bwa_mem3_idx: /ref/hg38/bwa_mem3_idx_hg38
   programs:
     samtools:
       namespace: docker@quay.io/biocontainers/samtools
       version: 1.24--h9dcdb79_1
     parabricks:
       namespace: docker@nvcr.io/nvidia/clara/clara-parabricks
       version: 4.7.1-1
       extra_args: --nv
     severus:
       namespace: conda@severus
       path: /envs/conda

- ``info.description`` and ``info.date`` are required; update ``date`` when
  editing.
- ``files`` and ``variables`` values are strings, paths are absolute, keys use
  underscores. Keys are unique across both sections.
- Every program has ``namespace`` (``path``, ``env_module@...``,
  ``docker@image``, ``conda@env``) and ``version``. Pin an immutable tag or
  digest, never ``latest``.
- Keep the same keys in every profile of a workflow (``hg38``, ``t2t``) so
  pipelines and snippets stay portable.

**Profile spec** (``<env>.yaml.spec``) is the version controlled recipe;
``pype profiles build <env> --<arg> ...`` writes ``<env>.yaml`` beside it.
Full reference: :ref:`profile_specs`.

.. code:: yaml

   info:
     description: hg38 profile
     date: '2026-12-18'
     arguments:
       reference_dir: Root folder for the reference files
     template_paths:
       genome_dir:
         template: '%(reference_dir)s/genome'
         type: directory
   genome_build: hg38
   files:
     genome_fa:
       depends_on: []
       build:
         snippet: _download_fa
         args:
           --url: https://example.org/hg38.fa.gz
           --output: '%(genome_dir)s'
       target:
         results_key: reference_fa
     genome_mmi:
       depends_on: [genome_fa]
       build:
         snippet: _index_minimap2_fa
         args:
           --prefix: hg38
           --output: '%(genome_dir)s'
           --preset: sr
       target:
         results_key: minimap_idx
   variables:
     bwa_mem3_idx: '%(genome_dir)s/bwa_mem3_idx_hg38'
   programs: {}

- The names differ from a pipeline's ``composite_arg``: here ``snippet``,
  ``args`` and ``results_key``, there ``snippet_name``, ``result_arguments`` and
  ``result_key``.
- Every ``files`` entry is a build recipe; a hard coded path belongs in a hand
  written profile instead.
- CLI flags are discovered from the ``%(key)s`` references that nothing in the
  spec defines. A typo shows up as an unexpected required flag.
- A build step reads an upstream file as ``%(profile_<key>)s`` inside the
  snippet (it is in the profile by then), not through ``build.args``.
- A build snippet's ``results`` must list every file it writes: all of them
  existing is what makes the step skip on a re-run.
- Only ``info``, ``genome_build``, ``files``, ``variables`` and ``programs``
  survive the build. Put any other constant under ``variables``.

--------------

Pipelines
---------

Full reference: :ref:`pipelines`.

.. code:: yaml

   info:
     description: Align one sample and call variants
     date: '2026-12-18'
     api: 2.1.0
     arguments:
       f1: First mate FASTQ
       f2: Second mate FASTQ
       bam: Output BAM
       qc_dir: Output folder for the coverage QC
       preset: minimap2 preset
     defaults:
       preset: sr
     choices:
       preset: [sr, map-ont]
   steps:
     step_align:
       name: align_sort
       type: snippet
       depends_on: []
       final_outputs: [bam, bai]
       arguments:
         --f1: '%(f1)s'
         --f2: '%(f2)s'
         --preset: '%(preset)s'
         --output: '%(bam)s'
     step_qc:
       name: mosdepth
       type: snippet
       depends_on: [step_align]
       mute: true
       requirements:
         mem: 8gb
       arguments:
         --input:
           type: composite_arg
           value:
             snippet_name: align_sort
             result_key: bam
             result_arguments:
               --output: '%(bam)s'
         --output_dir: '%(qc_dir)s'

**Info**: ``description`` and ``api: 2.1.0`` are required. Describe every
argument under ``arguments``. An argument with no entry in ``defaults`` is
required. ``nargs``, ``choices`` and ``batches`` belong here, not on the
steps.

**Steps**

- ``type``: ``snippet``, ``pipeline``, ``batch_snippet`` or
  ``batch_pipeline``. ``name`` is the snippet or pipeline filename.
- ``depends_on`` is the only thing that orders jobs; ``[]`` for roots. A
  ``composite_arg`` gives a path, not an edge, so always pair it with the
  matching ``depends_on``.
- Depend on a step inside a sub-pipeline with a dotted id:
  ``step_tumors.step_align``.
- A value is **one** ``%(var)s``, fixed text, a list, or a typed argument.
  ``'%(dir)s/x.txt'`` is rejected: derive paths with ``template_paths`` or in
  the snippet's ``results``.
- ``%(x)i`` and ``%(x)f`` pass a number unchanged (``--scatter-count:
  '%(scatter_count)i'``).
- ``requirements`` on a step overrides the snippet's, key by key, with the
  snippet's own key names (``ncpu``, ``mem``, ``time``, ``gpu``).
- ``mute: true``: the step runs but nothing waits for it or is cancelled when
  it fails. Only for side branches nobody reads (plots, notifications).
- ``final_outputs`` and ``clean_after``: see `Patterns`_.
- YAML anchors (``&name`` / ``*name``) are plain YAML and are the way to repeat
  a long ``composite_arg`` without copying it.

**Argument types**

.. list-table::
   :header-rows: 1
   :widths: 22 78

   * - Type
     - Shape
   * - plain
     - ``--out: '%(bam)s'``, ``--label: pooled``, ``--input: ['%(a)s',
       '%(b)s']``
   * - ``composite_arg``
     - ``{snippet_name, result_key, result_arguments}``: calls that snippet's
       ``results(result_arguments)``. List values inside
       ``result_arguments`` give a list of results.
   * - ``batch_file_arg``
     - ``value: '%(sheet)s'``, a TSV whose header is the flags, one iteration
       per row. Optional ``columns`` (list keeps, dict renames).
   * - ``batch_list_arg``
     - ``value: {--flag: '%(list_arg)s', ...}``: lists of equal length zipped
       into iterations, scalars repeated. A ``composite_arg`` returning a list
       makes the number of iterations dynamic.

**pype run** adds path templating, so a user passes a few names instead of
every path (:ref:`run`):

.. code:: yaml

   info:
     template_arguments:
       project_dir: Base folder
       donor_id: Donor ID
     template_paths:
       bam:
         template: '%(project_dir)s/bam/%(sample_name)s_%(profile_name)s.bam'
         type: file
       qc_dir:
         template: '%(project_dir)s/%(donor_id)s/qc/%(sample_name)s'
         type: directory

- ``profile_name`` is injected. ``type: directory`` creates the path,
  ``type: file`` its parent.
- A template over a list argument (``nargs: '*'``) expands element by element
  into a list, so ``sample_name_tumor: [t1, t2]`` gives one path per tumor.
- ``switches: {mode: Description}`` in ``info`` and ``when: {mode: tumor_only}``
  on a step, or next to the ``value`` of an argument: more than one path in one
  pipeline. See :ref:`switches`.
- ``n_tumors: {count: sample_name_tumor}`` in ``template_arguments`` makes
  ``%(n_tumors)s`` the number of values (here 2): a multi-sample output gets a
  new folder when a sample is added. Only for ``nargs`` ``'*'`` or ``'+'``.
- Include ``%(profile_name)s`` in outputs that depend on the reference, so two
  builds never overwrite each other.

--------------

Patterns
--------

Chain by result
~~~~~~~~~~~~~~~

Wire a consumer to its producer with ``composite_arg``, not by repeating a
path. ``result_arguments`` only needs the arguments the producer's
``results`` reads.

.. code:: yaml

   step_align:
     name: samtools_bwa_mem3_mdups
     type: snippet
     depends_on: [step_download]
     arguments:
       --f1:
         type: composite_arg
         value:
           snippet_name: download_fastq_pair
           result_key: fastq1
           result_arguments:
             --lane: '%(lane)s'
             --outdir: '%(fastq_dir)s'

Batches
~~~~~~~

One iteration per row of a sample sheet, keeping only the columns this step
takes:

.. code:: yaml

   step_lanes:
     name: align_lane
     type: batch_pipeline
     depends_on: []
     arguments:
       --sample_name: '%(sample_name)s'
       --input_batch:
         type: batch_file_arg
         value: '%(lanes)s'
         columns: [--lane, --url1, --url2]

One iteration per element of list arguments (``nargs: '*'`` in ``info``):

.. code:: yaml

   step_tumors:
     name: ont_base_variants
     type: batch_pipeline
     arguments:
       --input_batch:
         type: batch_list_arg
         value:
           --sample_name: '%(sample_name_tumor)s'
           --output_cram: '%(output_cram_tumor)s'

Each iteration is an independent job; non batch arguments go to every
iteration. Full reference: :ref:`batch_arguments`.

Gather a batch
~~~~~~~~~~~~~~

A batch argument inside ``result_arguments`` yields one result per iteration,
so the gather step receives the list (its argument needs ``nargs``):

.. code:: yaml

   step_merge:
     name: samtools_merge_markdup
     type: snippet
     depends_on: [step_lanes]
     arguments:
       --input:
         type: composite_arg
         value:
           snippet_name: samtools_bwa_mem3_mdups
           result_key: bam
           result_arguments:
             --input_batch:
               type: batch_file_arg
               value: '%(lanes)s'
               columns: [--lane]
             --outdir: '%(lane_bam_dir)s'
       --out: '%(bam_markdups)s'

Split, process, gather
~~~~~~~~~~~~~~~~~~~~~~

The split snippet returns a list computed from its arguments; the batch
iterates over it; the gather resolves the per piece results by nesting the
same composite.

.. code:: yaml

   steps:
     step_split:
       name: gatk_split_intervals
       type: snippet
       depends_on: []
       arguments:
         --out: '%(scatter_out)s'
         --scatter-count: '%(scatter_count)i'
     step_scatter:
       name: gatk_base_recalibrator
       type: batch_snippet
       depends_on: [step_split]
       arguments:
         --input: '%(input)s'
         --out: '%(table)s'
         --input_batch:
           type: batch_list_arg
           value:
             --intervals: &intervals
               type: composite_arg
               value:
                 snippet_name: gatk_split_intervals
                 result_key: intervals
                 result_arguments:
                   --out: '%(scatter_out)s'
                   --scatter-count: '%(scatter_count)i'
     step_gather:
       name: gatk_gather_bqsr_reports
       type: snippet
       depends_on: [step_scatter]
       arguments:
         --input:
           type: composite_arg
           value:
             snippet_name: gatk_base_recalibrator
             result_key: report
             result_arguments:
               --out: '%(table)s'
               --intervals: *intervals
         --out: '%(table)s'

The number of iterations is known before the split runs, because it comes
from the split snippet's ``results`` and not from the files it writes;
``step_split`` still has to run to write them, hence the ``depends_on``. The
per piece snippet must derive a distinct output from each piece
(``table_0003-scattered.txt``), in ``results`` and in the run alike. Full
reference: :ref:`batch_list_arguments`.

Zip two batches
~~~~~~~~~~~~~~~

By default every iteration of a batch step waits for every iteration of a
batch it depends on. ``batch_align`` makes iteration *i* wait only for its own
producer:

.. code:: yaml

   step_deepsomatic:
     name: deepsomatic
     type: batch_snippet
     depends_on: [step_tumors.step_dorado]
     batch_align:
       step_tumors.step_dorado: sample_name
     arguments:
       --input_batch:
         type: batch_list_arg
         value:
           --tumor_bam: '%(output_cram_tumor)s'
           --sample_name: '%(sample_name_tumor)s'

- Dict form matches on a key present on both sides (``sample_name``); list
  form (``[dep]``) matches by position.
- Leave it out where the fan in is real (``multiqc`` over every sample).

See :ref:`batch_align`.

Shared steps
~~~~~~~~~~~~

The same snippet with the same results is one job, however many steps or
sub-pipelines ask for it, and it waits for the dependencies of every caller.
Declare a shared upstream once and list it in each consumer's
``depends_on``. If that funnels parallel branches through one job, lift the
shared step to a level above the branches.

Final results
~~~~~~~~~~~~~

.. code:: yaml

   step_call:
     name: clair_3
     type: snippet
     depends_on: [step_align]
     final_outputs: [merged_vcf, merged_tbi]

- Keys are ``results`` keys, not paths. They are flagged ``final`` in
  ``pipeline_outputs.tsv``.
- When all of them exist the step is complete for good: it is skipped and the
  steps that only fed it are cancelled, even if their outputs were deleted.
- A batch step is complete only when **every** iteration is.
- Tag every deliverable. Anything untagged is an intermediate a later run may
  have to rebuild.

See :ref:`final_outputs`.

Clean up
~~~~~~~~

The last consumer of an intermediate removes it when its job completes:

.. code:: yaml

   step_gather_bam:
     name: gatk_gather_bam_files
     type: snippet
     depends_on: [step_apply]
     final_outputs: [bam, bai, md5]
     clean_after:
       - '%(input)s'
       - '%(clean_extra)s'
       - type: composite_arg
         value:
           snippet_name: gatk_apply_bsqr
           result_key: bam
           result_arguments:
             --out: '%(bam_recal)s'
             --intervals: unmapped

- Values are written like argument values, with no flag. Removal goes through
  the storage backend, so the same list frees snapshots on a cloud queue.
- Nothing is removed when the job fails or is cancelled.
- ``snippet`` steps only (not batch steps). Bio-Pype does not check that no
  other step still needs the files: put it on the real last consumer, and give
  the step ``final_outputs`` so a later run does not rebuild what was cleaned.
- To clean a parent's intermediates from inside a sub-pipeline, give the
  sub-pipeline a list argument (``nargs: {clean_extra: '*'}``, ``defaults:
  {clean_extra: []}``), pass the paths or composites from the parent, and
  list ``'%(clean_extra)s'`` under ``clean_after``.
- Only files ``results`` names can be cleaned, which is one more reason to
  follow `The one storage rule`_.

--------------

Gotchas
-------

.. list-table::
   :header-rows: 1
   :widths: 45 55

   * - Symptom
     - Cause
   * - Works locally, file missing on a cloud queue
     - A later chunk reads a file from ``%(pype_tmp)s``, or a path is not
       declared in ``_input_`` / ``add_input``.
   * - Storage keeps growing on a cloud queue
     - Unnamed files in result directories, or intermediates with no
       ``clean_after``.
   * - ``'None'`` in a command line
     - An optional argument left unset and not tested in the chunk.
   * - ``ValueError`` or ``KeyError`` expanding a chunk
     - A literal ``%`` not written as ``%%``, or a short name used as a key.
   * - Step rejected at load
     - A value mixing a variable and text (``'%(dir)s/x'``).
   * - A list of ``composite_arg`` inside ``batch_list_arg`` is zipped
       across iterations instead of resolved per iteration
     - Not supported. Use one composite per argument, or a sub-pipeline per
       iteration.
   * - ``final_outputs`` never satisfied
     - A key the snippet's ``results`` does not return (``pype validate``
       reports it).
   * - Output path conflict at submission
     - Two different snippets return the same path.

See also :ref:`validation` and the dry run queue in :ref:`queues`.
