.. index:: Help

Basic usage
-----------

Access first level modules:

.. command-output:: pype --help
  :returncode: 0

Access submodules in the selected level:

.. command-output:: pype snippets
  :returncode: 0

Execute or access submodule:

.. command-output:: pype snippets bwa_mem
  :returncode: 2

.. code-block:: bash

	$ pype snippets test --test World
	Hello World

.. code-block:: bash

	$ pype snippets test --test mate -o Cheers
	Cheers mate


It is possible to pass local folders where to pick custom snippets and
profiles via environment variables:

.. code-block:: bash

   $ PYPE_SNIPPETS="/path/to/custom_snippets" \
     PYPE_PROFILES="/path/to/custom_profiles" pype


Or alternatively it is possible to set custom **PYPE_SNIPPETS** and
**PYPE_PROFILES** in the *~/.bashrc* (or alternatives) file.
