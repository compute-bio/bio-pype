.. index:: Tutorial, First workflow

.. _first_workflow:

Your First Workflow
===================

This page builds a complete workflow from an empty directory: one snippet, one
pipeline that uses it twice, and a profile. It needs no containers and no data
beyond a text file, and every command on it has been run as written. The pages
it links to are the references; this one is the order to do things in.

If you have not run a workflow yet, do :ref:`first_run` first.

The layout
----------

A workflow is a directory with three folders, and ``PYPE_MODULES`` names it::

    mkdir -p ~/my_workflow/{snippets,pipelines,profiles}
    export PYPE_MODULES=~/my_workflow

Nothing else is needed for Bio-Pype to find what you put there.

A snippet
---------

A snippet wraps one task. Save this as ``snippets/upper.md``; the file name is
the snippet's name.

.. code:: markdown

   # Uppercase

   ## description

   Converts a text file to uppercase

   ## requirements

   ​```yaml
   ncpu: 1
   time: '00:01:00'
   mem: 1gb
   ​```

   ## results

   ​```bash
   @/bin/sh, yaml

   printf 'file_out: %(output)s'
   ​```

   ## arguments

   1. input/i
       - help: input text file
       - type: str
       - required: true

   2. output/o
       - help: output file
       - type: str
       - required: true

   ## snippet

   > _input_: input

   > _output_: results_file_out

   ​```bash
   @/bin/sh, chk1

   awk '{ print toupper($0) }' '%(input)s' > '%(output)s'
   ​```

Four things carry the weight:

- **arguments** become the snippet's command line, here ``-i/--input`` and
  ``-o/--output``, and are available in every code chunk as ``%(input)s`` and
  ``%(output)s``.
- **results** is a small script that *prints* the files the snippet produces,
  as ``name: path``. It is how Bio-Pype knows what a step makes without running
  it, which is what lets it skip a finished step and connect one step to the
  next.
- ``> _input_:`` and ``> _output_:`` declare which arguments and results are
  files read and written. Storage backends and containers rely on them, so
  declare them even when a local run works without.
- The chunk header ``@/bin/sh, chk1`` names the interpreter and the chunk. A
  real snippet adds ``namespace=<program>`` to run inside the software the
  profile defines for that name.

See :ref:`snippets` for all of it.

A profile
---------

A profile says where software and reference files are on one system. This
workflow needs neither, so ``profiles/local.yaml`` is nearly empty:

.. code:: yaml

   info:
     description: Local test profile
     date: 2026-01-01
   files: {}
   variables: {}
   programs: {}

A real one lists reference files under ``files`` and one entry per tool under
``programs``; see :ref:`profiles`. To let users build theirs with one command
instead of editing it, write a spec: :ref:`profile_specs`.

Try the snippet alone
---------------------

::

    echo "hello world" > /tmp/in.txt
    pype snippets                      # 'upper' is listed
    pype --profile local snippets upper -i /tmp/in.txt -o /tmp/out.txt
    cat /tmp/out.txt                   # HELLO WORLD

A snippet that works by itself is worth having before any pipeline exists.

A pipeline
----------

A pipeline is a YAML file of steps and the dependencies between them. Save this
as ``pipelines/shout.yaml``:

.. code:: yaml

   info:
     description: Uppercase a file, twice
     api: 2.1.0
     arguments:
       input: Input text file
       first: Where to write the first copy
       second: Where to write the second copy
   steps:
     step_first:
       name: upper
       type: snippet
       depends_on: []
       arguments:
         -i: '%(input)s'
         -o: '%(first)s'
     step_second:
       name: upper
       type: snippet
       depends_on: [step_first]
       arguments:
         -i: '%(first)s'
         -o: '%(second)s'

Every ``%(name)s`` used in the steps becomes an argument of the pipeline, so
this one takes ``--input``, ``--first`` and ``--second`` without declaring them
anywhere; ``info.arguments`` only supplies their help text.

Two rules save time when a pipeline will not load:

- **A value is one variable or fixed text, never a mix.** ``'%(dir)s/a.txt'``
  is rejected. Pass whole paths, or derive them with ``template_paths``
  (:ref:`run`).
- **One broken pipeline file stops every pipeline command**, since they are all
  loaded to build the command line. The error names the file and the reason.

See :ref:`pipelines`.

Check, plan, run
----------------

Validate the files before running anything::

    pype validate all --workspace ~/my_workflow

Plan the run. ``dry_run`` is the default queue, so leaving ``--queue`` out
registers the jobs and executes nothing::

    pype --profile local pipelines --log /tmp/logs shout \
        --input /tmp/in.txt --first /tmp/one.txt --second /tmp/two.txt

It prints the run directory. ``pipeline_runtime.yaml`` in it lists the two jobs,
the second depending on the first. Then run it for real, on this machine::

    pype --profile local pipelines --queue parallel --log /tmp/logs shout \
        --input /tmp/in.txt --first /tmp/one.txt --second /tmp/two.txt

Run the same command again and both steps are skipped, because their results
exist.

Where to go next
----------------

- **Fan out and gather.** ``batch_snippet`` runs a snippet once per item of a
  list or per row of a file: :ref:`batch_arguments`.
- **Connect steps by result, not by path.** A ``composite_arg`` takes its value
  from what an upstream snippet declares it produces:
  :ref:`composite_arguments`.
- **Mark deliverables and clean up intermediates** with ``final_outputs`` and
  ``clean_after``: :ref:`final_outputs`.
- **Let users give three arguments instead of thirty** with ``template_paths``
  and ``pype run``: :ref:`run`.
- **Edit with live checking.** ``pype validate lsp`` is a language server for
  snippets, pipelines and profiles: :ref:`validation`.
- **Publish it**: :ref:`registry`.
