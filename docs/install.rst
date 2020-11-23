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

.. note::
   In this documentation we set the root location for the `pype modules` to
   the repository test data:

   .. command-output:: mkdir ~/.bio_pype
      :shell:
   .. command-output:: echo "PYPE_MODULES=`dirname $PWD`/test/data" > ~/.bio_pype/config
      :shell:
   .. command-output:: cat ~/.bio_pype/config
      :shell:

   Additionally, we also replace the `dummy_file` value in the profile files
   to match the path of `test/data/files/dummy_file.txt` in the repository test
   data:

   .. command-output:: PROFILE_DUMMY_VALUE="/just/a/dummy/file/for/testing.txt"
      :shell:
   .. command-output:: PROFILE_PROPER_VALUE="`dirname $PWD`/test/data/test/data/files/dummy_file.txt"
      :shell:        
   .. command-output:: sed -i "s/$PROFILE_DUMMY_VALUE/$PROFILE_PROPER_VALUE/" ../test/data/profiles/test_path.yaml
      :shell:
   .. command-output:: sed -i "s/$PROFILE_DUMMY_VALUE/$PROFILE_PROPER_VALUE/" ../test/data/profiles/test_docker.yaml
      :shell:

.. literalinclude:: ../test/data/snippets/test_base.md
   :language: md

To be able to run the above snippet, we also need to setup a profile. which is a `YAML`
formatted file, found in the `profiles` folder, like the following:

.. literalinclude:: ../test/data/profiles/test_path.yaml
   :language: yaml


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



.. _virtualenv: https://virtualenv.pypa.io
.. _python package index: https://pypi.org
.. _sunsetting of python2 in 2020: https://www.python.org/doc/sunset-python-2/
.. _configure bio_pype: Configuration
