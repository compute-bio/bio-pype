.. index:: Profile specs

.. _profile_specs:

Profile Specs
=============

A profile tells a workflow where its reference data lives and how its software
is invoked.  Writing one by hand means downloading genomes, building indexes,
pulling containers and creating conda environments yourself, then typing every
resulting path into a YAML file.

A **profile spec** replaces that with a declarative description of where each
resource comes from and how it is built.  ``pype profiles build`` reads the
spec, provisions everything it declares, and writes the finished profile for
you:

.. code:: console

   pype profiles build t2t --reference_dir /data/references \
       --conda_envs /data/envs --tmp /scratch

This page is the format reference.  For the structure of the *output* profile,
its namespace types and how snippets consume it, see :ref:`profiles`.

--------------

Where specs live
----------------

A spec is a file named ``<name>.yaml.spec`` inside a profiles module on
``PYPE_PROFILES``, alongside the profiles themselves:

::

   my_profiles/
   ├── __init__.py
   ├── t2t.yaml.spec      # the spec you write
   └── t2t.yaml           # what pype profiles build writes

The output profile is always **co-located with the spec**, named by stripping
the ``.spec`` suffix.  The name you pass to ``pype profiles build`` is the
basename with ``.yaml.spec`` removed, so ``t2t.yaml.spec`` is built with
``pype profiles build t2t``.

The spec is the file you keep under version control.  The generated ``.yaml``
holds absolute paths specific to one machine and can be rebuilt at any time.

--------------

A minimal spec
--------------

This is a complete, working spec, simplified from the ``video_processing``
workflow.  It downloads one model file and declares four conda environments:

.. code:: yaml

   info:
     description: Local profile for video processing
     date: 19/03/2026
     arguments:
       models_dir: Root path to save the model files
       conda_envs: Root path to store the conda environments
       tmp: Path to the temporary directory

   files:
     yolo_model:
       depends_on: []
       build:
         snippet: _download_files
         args:
           --urls: https://example.org/models/yolov8n.onnx
           --output: "%(models_dir)s"
           --tmp: "%(tmp)s"
       target:
         results_key: file_0

   programs:
     ffmpeg:
       namespace: conda@ffmpeg
       path: "%(conda_envs)s"
       environment:
         channels:
           - conda-forge
         dependencies:
           - ffmpeg
           - bc

     scenedetect:
       namespace: conda@env_scenedetect
       path: "%(conda_envs)s"
       environment:
         channels:
           - conda-forge
         dependencies:
           - python=3.11
           - pandas
           - pip:
               - scenedetect[opencv]

Building it:

.. code:: console

   pype profiles build yolov8n --models_dir /data/models \
       --conda_envs /data/envs --tmp /scratch

produces ``yolov8n.yaml`` with the model path filled in and every
``%(conda_envs)s`` resolved:

.. code:: yaml

   info:
     description: Local profile for video processing
     date: 19/03/2026
   files:
     yolo_model: /data/models/yolov8n.onnx
   programs:
     ffmpeg:
       namespace: conda@ffmpeg
       path: /data/envs
       environment:
         ...

Note what changed: ``info.arguments`` is gone (it exists only to describe CLI
flags during the build), ``files`` now holds a resolved path instead of a build
recipe, and everything else was carried over with ``%(key)s`` references
substituted.

--------------

Spec sections
-------------

A spec has the same top-level shape as a profile, with one addition and one
substitution: an ``info.arguments`` block, and a ``files`` section whose values
describe *how to build* each path rather than hard-coding it.

info
~~~~

``description`` and ``date`` are carried into the output profile unchanged.
Two further keys are build-time only and are stripped from the output.

**info.arguments** supplies help text for the CLI flags:

.. code:: yaml

   info:
     arguments:
       reference_dir: Root path to save the reference files
       tmp: Path to the temporary directory

This is *descriptive only*.  It does not declare which arguments exist; that is
derived from the spec body (see `Arguments are discovered, not declared`_).  An
argument with no entry here still works, it just gets a bare ``--help`` line.

**info.template_paths** derives sub-paths from arguments so a caller supplies
one root instead of five:

.. code:: yaml

   info:
     arguments:
       reference_dir: Root path to save the reference files
     template_paths:
       genome_dir:
         template: "%(reference_dir)s/genome"
         type: directory
       variants_dir:
         template: "%(reference_dir)s/variants"
         type: directory

``genome_dir`` and ``variants_dir`` are now usable as ``%(genome_dir)s`` and
``%(variants_dir)s`` anywhere in the spec, and are **not** CLI arguments.  Each
directory is created before any build step runs, so a build snippet can write
into it without an ``mkdir`` of its own.  ``type`` is either ``directory``
(create the path itself) or ``file`` (create its parent).

This is the same ``template_paths`` format that ``pype run`` uses in a pipeline,
so the two are worth keeping consistent when a workflow ships both.

genome_build
~~~~~~~~~~~~

A top-level ``genome_build`` key is copied verbatim into the output profile:

.. code:: yaml

   genome_build: chm13v2.0

It is the only top-level key outside ``info``, ``files``, ``variables`` and
``programs`` that survives the build.  Any other top-level key you invent is
**silently dropped**; put such values under ``variables`` instead.

variables
~~~~~~~~~

Constants that belong to the environment rather than to a file path.  They are
substituted with the CLI arguments, carried into the output profile, and are
available as ``%(key)s`` throughout the spec:

.. code:: yaml

   variables:
     genome_build: chm13v2.0
     dorado_model: dna_r10.4.1_e8.2_400bps_hac@v6.0.0
     clairs_platform: ont_r10_dorado_hac_5khz

Because a variable key is something the spec defines, it is never mistaken for
a CLI argument.

programs
~~~~~~~~

Identical to the ``programs`` section of a profile (see :ref:`profiles` for the
namespace types), with one extra capability: ``path`` and ``modulepath`` may
contain ``%(key)s`` references.

.. code:: yaml

   programs:
     minimap2:
       namespace: docker@staphb/minimap2
       version: "2.30"

     dorado:
       namespace: docker@ontresearch/dorado
       version: sha38b4ce849afa13eac8075f0b41cecd30799f169b
       extra_args: --nv

     severus:
       namespace: conda@severus
       path: "%(conda_envs)s"
       environment:
         channels:
           - conda-forge
           - bioconda
         dependencies:
           - python>=3.8
           - pysam
           - pip:
               - git+https://github.com/KolmogorovLab/Severus.git@1.7

Every container here is pulled and every conda environment created **before**
the first file is built, because the build snippets themselves usually run
inside these namespaces.  ``--force`` re-pulls and re-creates even when they
already exist.

Pin versions to an immutable reference wherever the registry allows it: a tag
like ``2.30`` can be moved, an image digest (``sha...``) and a git commit
cannot.  The point of a spec is that rebuilding it a year later gives the same
environment.

files
~~~~~

Every entry is a build recipe.  Plain path strings do not belong in a spec; if
a path genuinely needs to be hard-coded, the file is not something the spec
builds and belongs in a hand-written profile.

.. code:: yaml

   files:
     genome_fa:
       depends_on: []
       source:
         urls:
           - https://example.org/chm13v2.0.fa.gz
       build:
         snippet: _download_fa
         args:
           --url: "%(source_urls)s"
           --output: "%(genome_dir)s"
           --tmp: "%(tmp)s"
       target:
         results_key: reference_fa

.. list-table::
   :header-rows: 1
   :widths: 24 76

   * - Field
     - Meaning
   * - ``build.snippet``
     - Name of the snippet that produces this file.  Required; an entry with no
       snippet is skipped.
   * - ``build.args``
     - Arguments passed to that snippet, as ``--flag: value`` pairs.  Values
       support ``%(key)s`` substitution.
   * - ``target.results_key``
     - Which key of the snippet's ``results()`` dict holds the path that becomes
       this profile entry.  Required.
   * - ``depends_on``
     - Keys of files that must be built first.  Drives build order and makes the
       upstream paths available; see `Chaining build steps`_.
   * - ``source.urls``
     - Optional list of URLs, joined with spaces and injected into this entry's
       ``build.args`` as ``%(source_urls)s``.

``source.urls`` is a convenience, not a requirement.  Both real workflows more
often write the URL directly into ``build.args`` and skip the ``source`` block
entirely; use whichever reads better.  The distinction matters only in that
``source_urls`` is scoped to the entry that declares it, whereas a variable is
global.

--------------

The build snippet contract
--------------------------

Anything ``pype profiles build`` invokes is an ordinary snippet, subject to one
extra requirement: its ``results()`` block must report the paths it produces,
because the build has three separate uses for them.

.. code:: markdown

   ## results

   ```python
   @/usr/bin/env python3, json

   import json
   import os

   prefix = '%(prefix)s'
   outdir = '%(output)s'
   preset = '%(preset)s'
   base_path = os.path.join(outdir, prefix)

   res = {
       "minimap_idx": f"{base_path}_{preset}.mmi",
   }
   print(json.dumps(res))
   ```

The three uses are:

1. **The profile entry.**  ``target.results_key`` selects one key, and its value
   becomes the path recorded in the output profile.
2. **The skip check.**  Before running, the build stats *every* path in
   ``results()``.  If all of them exist, the step is skipped.
3. **The success check.**  After running, it stats them again.  A missing path
   fails the build; a zero-byte path is logged as an error but does not stop it.

So a snippet that produces several files should list all of them, even when
only one is named by ``results_key``: the others are what makes the resume
check honest.

**Generic snippets number their results.**  ``_download_files``, shipped with
Bio-Pype, accepts any number of URLs and cannot know what to call them, so it
emits ``file_0``, ``file_1`` and so on in argument order.  This is why so many
entries end in:

.. code:: yaml

   target:
     results_key: file_0

For a single URL that is entirely idiomatic.  A purpose-built snippet like
``_index_minimap2_fa`` names its result properly and reads better at the call
site.

--------------

Chaining build steps
--------------------

``depends_on`` orders the build, but the more important half is how the
downstream snippet actually *reads* the upstream file.  It does not come
through ``build.args``.

After every successful step the build writes the partial profile back to disk
and reloads it, so by the time a dependent step runs, the file it depends on is
already a **profile entry**.  The snippet reaches it the ordinary way, with the
``profile_`` prefix:

.. code:: yaml

   files:
     genome_fa:
       depends_on: []
       build:
         snippet: _download_fa
         args:
           --url: "https://example.org/chm13v2.0.fa.gz"
           --output: "%(genome_dir)s"
           --tmp: "%(tmp)s"
       target:
         results_key: reference_fa

     genome_fa_mmi:
       depends_on: [genome_fa]
       build:
         snippet: _index_minimap2_fa
         args:
           --prefix: chm13v2.0
           --output: "%(genome_dir)s"
           --preset: lrhq
       target:
         results_key: minimap_idx

Note that ``genome_fa`` appears nowhere in the second step's arguments.  Inside
``_index_minimap2_fa`` it is declared as an input and used like any other
profile file:

.. code:: markdown

   > _input_: profile_genome_fa

   > _output_: output

   ```bash
   @/bin/bash, mm2_index, namespace=minimap2

   minimap2 -x lr:hq -d "${index_path}" "%(profile_genome_fa)s"
   ```

The practical consequence is that a build snippet is not a special kind of
snippet.  It reads a profile and writes files, exactly as it would inside a
pipeline, which is why the same snippet can serve both.

A built path is *also* available as a plain ``%(<file_key>)s`` reference in
later ``build.args``, which is occasionally useful for deriving an output
directory.  Prefer the ``profile_`` form for the file itself: it keeps the
snippet usable outside a build.

Dependencies are resolved with the same topological sort pipelines use, so
entries may be written in any order and a cycle is reported rather than
looping.

--------------

Arguments are discovered, not declared
--------------------------------------

Every CLI flag ``pype profiles build`` accepts beyond ``--force`` and ``--log``
is inferred by scanning the spec for ``%(key)s`` references.  Nothing declares
them.

References are collected from:

- ``build.args`` values in every file entry
- ``variables`` values
- ``info.template_paths`` template strings
- ``path`` and ``modulepath`` in every program

From that set, everything the spec can satisfy on its own is subtracted:

- ``source_urls``, injected per entry
- every ``target.results_key`` value
- every ``variables`` key
- every ``info.template_paths`` key

What remains becomes a **required** CLI argument, converted to a flag by
prefixing ``--`` to the name exactly as written: ``%(reference_dir)s`` becomes
``--reference_dir``, underscore included.  Built file
keys are also resolvable, since a step's output is available to later steps.

This has one very useful property: **a typo cannot fail silently.**  Writing
``%(refernce_dir)s`` does not produce a broken path, it produces an unexpected
``--refernce-dir`` flag on the very first ``--help``, before anything is
downloaded.

It also means ``info.arguments`` can drift.  A description there for an
argument that no longer appears anywhere in the spec is simply ignored, and a
new argument with no description still works.  Neither is an error, so treat
``info.arguments`` as documentation to keep tidy rather than as a contract.

--------------

What the build actually does
----------------------------

.. code:: console

   pype profiles build <name> [--force] [--log DIR] --<arg> ...

1. **Resolve arguments.**  CLI arguments, ``variables`` and ``template_paths``
   are merged into one substitution namespace, and every ``directory``
   template is created.
2. **Write a partial profile.**  The output ``.yaml`` is written immediately
   with an empty ``files`` section and all program paths substituted.  This
   resolves a chicken-and-egg problem: the build snippets need a real profile
   object to set up their namespaces, and this partial file is it.
3. **Provision programs.**  Every container is pulled and every conda
   environment created, at the now-resolved paths.  A failure here stops the
   build.
4. **Build files in dependency order.**  For each entry: compute ``results()``,
   skip if every result path already exists, otherwise run the snippet and
   verify the paths appeared.  The profile is rewritten and reloaded after each
   step.
5. **Write the final profile**, then run the equivalent of
   ``pype profiles check`` over it and report.

Two properties follow from this that are worth relying on.

**The build is resumable.**  Because the skip check is per entry and the
profile is rewritten after each one, an interrupted build re-run with the same
arguments picks up where it stopped.  Deleting a single file from disk is
enough to force just that entry to rebuild.

**The build needs no scheduler.**  Snippets run sequentially, in-process, not
through a queue, so the same command works on a laptop and on a login node with
no batch submission rights.  It also means a long download is a foreground
operation; on an HPC system, run it inside a session that survives a
disconnect.

--------------

Gotchas
-------

.. list-table::
   :header-rows: 1
   :widths: 38 62

   * - Symptom
     - Cause
   * - An unexpected required ``--flag``
     - A typo in a ``%(key)s`` reference, or a key you expected ``variables`` /
       ``template_paths`` to define.
   * - A top-level key vanished from the output
     - Only ``genome_build`` is carried at the top level.  Move it under
       ``variables``.
   * - A step re-runs on every build
     - Its ``results()`` reports a path the snippet does not actually create, so
       the skip check never passes.  A path that differs by so much as a suffix
       is enough.
   * - A step is skipped that should not be
     - The converse: ``results()`` under-reports, and the one path it does name
       happens to exist.  List every output.
   * - A dependent step cannot find its input
     - ``depends_on`` is missing, or the snippet declares the wrong
       ``profile_<key>`` name.  The key is the ``files`` entry name, not the
       ``results_key``.
   * - A conda environment was created in the wrong place
     - ``path`` was hard-coded rather than templated to an argument.
   * - The build succeeded but a pipeline cannot find a file
     - The profile is correct but incomplete: the pipeline wants a key the spec
       never builds.  ``pype profiles check <name>`` lists what is present.

--------------

Related pages
-------------

- :ref:`profiles`: the output format, namespace types and the rest of the
  ``pype profiles`` CLI
- :ref:`snippets`: writing the snippets a spec calls, including ``results()``
- :ref:`registry`: shipping a spec as part of a workflow package
