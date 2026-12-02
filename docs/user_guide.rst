.. _user_guide:

User Guide
==========

Everything you need to install Bio-Pype, configure it for your system, pull
workflows from the registry, and run them, without writing any pipeline code
yourself.

If you instead want to *author* snippets, pipelines and profiles, see the
:ref:`developer_guide`.

Running a workflow requires a **profile**, which points it at reference data and
software on your system.  A workflow that ships a *spec* builds its own with a
single ``pype profiles build`` command, and you need to know nothing about the
format; :ref:`registry` and :ref:`getting_started` cover that path.

An older workflow may ship no spec, or ship a profile written for a different
site, in which case you have to write or adapt one by hand.  The format is
documented in the developer guide, under :ref:`profiles` for profiles
themselves and :ref:`profile_specs` for the spec that generates them.

.. toctree::
   :maxdepth: 2
   :caption: Getting started

   about
   install
   first_run
   configure

.. toctree::
   :maxdepth: 2
   :caption: Running workflows

   registry
   run
   queues
   scaleway

.. toctree::
   :maxdepth: 2
   :caption: Monitoring & sustainability

   progress
   resume
   logs
   carbon_tracking
