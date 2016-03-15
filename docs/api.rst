Extending snippets:
--------------

All the snippets are include in a python modules (mind the __init__.py in the folder containing the snippets).
Each snippet need to have two specific function: The first called *add_parser* and the second named as the snippet file name. This allow, respectively, to load the function description and arguments in the main parser and execute the snippets code from the main command.


Simple snippets structure

.. literalinclude:: ../test/data/snippets/test.py
   :language: python

Snippets using the Enviroment modules loading and the profile object:

.. literalinclude:: ../pype/snippets/bwa_mem.py
   :language: python


Extending profiles:
--------------

Similarly from the snippets, the yaml files describing the profiles need to be in a modules (the __init__.py file need exists in the folder).
In order to be describe from the main command, the profile yaml file need to have a specific structure: 

.. literalinclude:: ../test/data/profiles/test.yaml
   :language: yaml