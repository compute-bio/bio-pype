.. _developer_guide:

Developer Guide
===============

How to extend Bio-Pype: write reusable snippets, compose them into pipelines,
wire arguments and results between steps, build execution environments, and
hook into the validation, storage and queue internals.

New to Bio-Pype? Start with the :ref:`user_guide` to understand how workflows
are installed and run before authoring your own.

.. toctree::
   :maxdepth: 2
   :caption: Writing modules

   first_workflow
   cheatsheet
   snippets
   pipelines
   profiles
   profile_specs

.. toctree::
   :maxdepth: 2
   :caption: Pipeline arguments

   composite_arguments_guide
   batch_arguments
   batch_list_arguments_guide
   batch_file_arguments_guide

.. toctree::
   :maxdepth: 2
   :caption: Authoring tools

   builder
   validation

.. toctree::
   :maxdepth: 2
   :caption: Execution internals

   queue_adapters
   storage_backends

.. toctree::
   :maxdepth: 2
   :caption: API reference

   api
   compute_bio_api
