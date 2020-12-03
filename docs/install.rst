..
   cSpell:word pype, sunsetting, virtualenv, mkdir, literalinclude, returncode
.. index:: Get started

Get started
===========

Requirements
____________

*Bio-pype* is a python package available from the `python package index`_.
So `Python` is required to use the software. Only Python3 (Python >= 3.4)
is supported.


.. note::
   Earlier version of *bio-pype* supported `python2.7`, however after the official
   `sunsetting of python2 in 2020`_ and the increasing divergence of the legacy `python2`
   from `python3`, `bio-pype` will support only `python3` from version `2.0.0`


Installation
____________

.. note::
   It is strongly advised to use `virtualenv`_ to install the module locally.

From pip:
---------

.. tip::
    The installation from pip may not include the latest fixes/features but it
    is generally a good choice for a production environment.

.. code-block:: bash

   pip install bio_pype

From git:
---------

.. code-block:: bash

   git clone https://bitbucket.org/ffavero/bio_pype
   cd bio_pype
   python -m unittest discover
   python setup.py install

.. _simple_snippet:

Running tasks in a Snippet
___________________________

You need to configure `bio_pype` to match your system setting (see
:ref:`configuration`).

Additionally, in most cases, the `profiles` files section needs to be adjusted
to match your system file structure. See :ref:`profiles` for details.

In short, something like the following highlighted section shows a minimal
setup to use pype in the example code for this documentation:

.. admonition:: Minimal `pype` setup

   In this documentation we set the root location for the `pype modules` to
   the repository test data:

   .. command-output:: mkdir ~/.bio_pype
      :shell:
   .. command-output:: echo "PYPE_MODULES=`dirname $PWD`/test/data" > ~/.bio_pype/config
      :shell:

   This results in the config file:

   .. command-output:: cat ~/.bio_pype/config
      :shell:

   Additionally, we also need to replace the `dummy_file` value in the profile files
   to match the path of `test/data/files/dummy_file.txt` in the repository test
   data:

   .. command-output:: sed -i "s,/just/a/dummy/file/for/testing.txt,`dirname $PWD`/test/data/files/dummy_file.txt," ../test/data/profiles/test_path.yaml
      :shell:
   .. command-output:: sed -i "s,/just/a/dummy/file/for/testing.txt,`dirname $PWD`/test/data/files/dummy_file.txt," ../test/data/profiles/test_docker.yaml
      :shell:



After the configuration of `pype` with the desired `modules` folders, copy
the following lines as a file named `test_base.md` (or any other name. The
final snippet name corresponds to the file name -minus the .md extension-)
in the `snippet` folder.

.. literalinclude:: ../test/data/snippets/test_base.md
   :language: md

For more detailed information on how to write `snippets`
and on their structure see :ref:`snippets`

The `snippets` are run via the `pype` command line:

.. command-output:: pype
  :returncode: 0
  :shell:

Using the `snippets` sub-command

.. command-output:: pype snippets
  :returncode: 0
  :shell:

The selected snippet will prompt the command line interface
according to the `arguments` section in the snippet:

.. command-output:: pype snippets test_base
  :returncode: 1
  :shell:

Now that we know how to use it, we may run the `snippets`
using any text file availabe at hand:

.. command-output:: pype -p test_path snippets test_base -i ../test/data/files/input.fa
  :returncode: 0
  :shell:

inspecting the output:

.. command-output:: tail -n 2 output.txt
   :returncode: 0

how canged from the original file:

.. command-output:: tail -n 2 ../test/data/files/input.fa
  :returncode: 0
  :shell:

inspecting the output:

.. command-output:: tail -n 2 output.txt
   :returncode: 0

This was an amazingly useless task, but the `snipoets`
showcased the use of the `profiles`, enabling to
reuse the same code in different environments (eg using
`-p test_docker` instructs to use `docker` to run the
code in the snippet chunks), abstracting technical amenities.

Now that you can run a simple task using `profiles`
and `snippets`, you can chain tasks to form complex
dependencies using :ref:`pipelines`.

.. _virtualenv: https://virtualenv.pypa.io
.. _python package index: https://pypi.org
.. _sunsetting of python2 in 2020: https://www.python.org/doc/sunset-python-2/
.. _configure bio_pype: Configuration
