.. index:: First run, Tutorial

.. _first_run:

Your First Run
==============

The quickest way to see Bio_pype work is a workflow that needs no genome, no
protected data and no cluster. ``video_processing`` is a toy workflow kept for
exactly that: it downloads a public video, splits it into chunks, and processes
the chunks in parallel (filtering, audio analysis, object detection, scene
detection) before merging them back and writing one HTML report. It has the
shape of a real analysis, a scatter, several tools per chunk and a gather, and
runs on a laptop.

This page takes you from an installed ``pype`` to that report. Everything it
uses is described in more depth elsewhere; the links are at the end.

Before you start
----------------

You need ``pype`` installed (:ref:`getting_started`) and two things the
workflow's tools run in:

- **conda**, or a compatible tool. The profile creates five small conda
  environments. Bio_pype calls ``conda`` unless told otherwise, so with mamba
  or micromamba set ``PYPE_CONDA``::

      export PYPE_CONDA=mamba

- **a container runtime**, docker or singularity. Bio_pype calls ``docker``
  unless told otherwise::

      export PYPE_DOCKER=singularity

You also need network access: the build pulls the environments, one container
image and a model file, and the run downloads the video.

Step 1: get the workflow
------------------------

From the test registry, which holds released versions::

    pype registry sync https://codeberg.org/bio-pype/test-workflows-registry.git
    pype registry search video -a
    pype registry install video_processing

``search -a`` lists the available versions. Activate the one you installed,
using the version it reports::

    source pype-activate video_processing==<version>

``pype-activate`` only sets ``PYPE_MODULES``, the variable that tells Bio_pype
which workflow is in use, to the installed path. The same thing by hand is::

    export PYPE_MODULES=$(pype registry path video_processing==<version>)

Alternatively, clone the workflow and point at the checkout, which is what you
would do to read or change it::

    git clone https://codeberg.org/bio-pype/test_workflows.git
    export PYPE_MODULES=$(pwd)/test_workflows/video_processing

Either way, ``pype pipelines`` should now list ``video_processing``.

Step 2: build the profile
-------------------------

A *profile* tells a workflow where its software and reference files are on
your system. This workflow ships a *spec*, so Bio_pype builds the profile for
you. Choose where the environments and the model file should live::

    pype profiles build yolov8n \
        --models_dir $HOME/pype_test/models \
        --conda_envs $HOME/pype_test/conda_envs \
        --tmp /tmp

The three flags are not built in: they are the placeholders this particular
spec uses, and ``pype profiles build yolov8n --help`` lists them. ``yolov8n``
is the smallest of three profiles that differ only in the detection model they
fetch.

Check the result::

    pype profiles check yolov8n

Every program and file should report ``OK``. A line such as
``No such file or directory: 'conda'`` means ``PYPE_CONDA`` or ``PYPE_DOCKER``
does not name a tool you have.

Step 3: run it
--------------

::

    video_url="https://download.blender.org/peach/bigbuckbunny_movies/big_buck_bunny_480p_stereo.avi.zip"

    pype --profile yolov8n run --queue parallel \
        --log $HOME/pype_test/logs video_processing \
        --video_url ${video_url} \
        --project_dir $HOME/pype_test \
        --test_uuid v01 \
        --video_name BigBuckBunny

``--queue parallel`` runs the jobs on this machine, as many at once as its
cores and memory allow. ``pype run`` derives every output path from
``--project_dir``, ``--test_uuid`` and ``--video_name``, so those three are all
you choose. The progress display shows the jobs moving from pending to running
to completed, and the run ends with a summary of jobs, resources and energy.

What you get
------------

::

    $HOME/pype_test/
    ├── original_inputs/BigBuckBunny_original.avi
    ├── logs/<run id>_video_processing/
    └── yolov8n/v01/
        ├── raw_chunks/
        ├── processed_chunks/
        └── results/            # BigBuckBunny_filtered.avi and the HTML report

The run directory under ``logs/`` holds ``pipeline_runtime.yaml``, the state of
every job, and one subdirectory per job with its ``stdout`` and ``stderr``.

Things to try next
------------------

- **Interrupt it and resume.** Press Ctrl+C during the run, then
  ``pype resume <run directory>/pipeline_runtime.yaml``. Finished steps are not
  repeated. See :ref:`resume`.
- **Run it again unchanged.** Steps whose outputs exist are skipped.
- **Plan without running.** ``--queue dry_run`` registers the jobs and their
  dependencies and executes nothing.
- **Look inside.** The workflow is a directory of readable files: snippets in
  ``$PYPE_MODULES/snippets``, the pipeline in ``$PYPE_MODULES/pipelines``. They
  are a good model when writing your own; see :ref:`developer_guide`.

Where to go from here
---------------------

- :ref:`run` and :ref:`queues` for running on a cluster instead of locally.
- :ref:`scaleway` runs this same workflow in the cloud, end to end.
- :ref:`configuration` for making settings such as ``PYPE_CONDA`` permanent.
- :ref:`registry` for real workflows.
