Bio-Pype
========

A lightweight Python framework to organize, standardize and execute
bioinformatics scripts and analyses.

Quickstart (requires Python 3.12 or later)::

    pip install --pre bio-pype
    pype registry sync https://codeberg.org/bio-pype/test-workflows-registry.git
    pype registry install video_processing
    source pype-activate video_processing==<version>

:ref:`first_run` takes it from there: build the workflow's profile and run it
on your laptop, no reference data needed.

The documentation is split into two parts:

:ref:`user_guide`
    Install and configure Bio-Pype, pull workflows from the registry, run them,
    and monitor execution, including energy and carbon tracking.

:ref:`developer_guide`
    Write your own snippets, pipelines and profiles, wire data between steps,
    and work with the validation, storage and queue internals.

.. toctree::
   :hidden:

   user_guide
   developer_guide

Indexes and tables
------------------

* :ref:`genindex`
* :ref:`modindex`
* :ref:`search`
