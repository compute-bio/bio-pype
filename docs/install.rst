.. index:: Get started

Get started
===========

Requirements
____________

*Bio-pype* is a python package available from the `python package index`_.
So `Python` is required to use the software. Only Python3 (Python >= 3.4) is supported.


.. note::
   Earlier version of *bio-pype* supported `python2.7`, however after official
   `sunsetting of python2 in 2020`_ and the increasing divergence of `python3`,
   `bio-pype` will be only support python3 from version `2.0.0`


Installation
____________

.. note::
   It is strongly advised to use `virtualenv`_ to install the module locally.

From pip:
--------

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


Running tasks in a Snippet
___________________________

Copy the following example in a file named `test_base.md` in the snippets
folder (you can configure bio_pype (see :ref:`configuration`) to match your
liking or quickly set the snippet folder to an arbitrary directory with the
variable `PYPE_SNIPPETS`)

.. literalinclude:: ../test/data/snippets/test_base.md
   :language: md

To be able to run the above snippet, we also need to setup a profile. which is a `YAML`
formatted file, found in the `profiles` folder, like the following:

.. literalinclude:: ../test/data/profiles/test.yaml
   :language: yaml

For the examples in this documentation we are going to set
the `test modules` as the folder to look for when executing the `pype` commands

.. command-output:: pype repos info

.. command-output:: mkdir ~/.bio_pype
   :shell:
.. command-output:: echo `pwd`
   :sHell:
.. command-output:: echo $HOME
   :shell:
.. command-output:: echo "PYPE_SNIPPETS=`dirname $PWD`/test/data/snippets" > /home/docs/.bio_pype/config
   :shell:
.. command-output:: cat ~/.bio_pype/config
   :shell:
.. command-output:: pype repos info


To run a snippet via the `pype` command line:


.. command-output:: pype snippets
  :returncode: 0
  :shell:

The selected snippet will prompt the command line interface
according to the `arguments` section in the snippet:

.. command-output:: PYPE_MODULES=../test/data pype snippets test_base
  :returncode: 1
  :shell:



.. _virtualenv: https://virtualenv.pypa.io
.. _python package index: https://pypi.org
.. _sunsetting of python2 in 2020: https://www.python.org/doc/sunset-python-2/
.. _configure bio_pype: Configuration
