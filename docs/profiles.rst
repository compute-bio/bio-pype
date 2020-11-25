..
   cSpell:word literalinclude

.. index:: Profiles

.. _profiles:

Profiles
========

Extending profiles:
-------------------

Similarly to the pipelines, the profiles are YAML files in a python
module (it is requires a __init__.py file in the folder containing
the files).
In order to be parsed correctly, the profile YAML file needs to
have a specific structure:

.. literalinclude:: ../test/data/profiles/test_path.yaml
   :language: yaml


.. literalinclude:: ../test/data/profiles/test_docker.yaml
   :language: yaml
