CPM pypeline
============

Simple and slim python framework to build, organize and standardize bioinformatic analyses in the [Computerome HPC][1]


>The system depends [moab/torque][2] for submit and queuing jobs,  and on the [Environment Modules][3] to load the necessary tools.

Install
-------

It is strongly advised to use [virtualenv][4] to install the module locally.

```
git clone https://bitbucket.org/ffavero/cpm_pypeline
cd cpm_pypeline
python setup.py test
python setup.py install
```

**Installation with virtualenv on computerome:**
```
mkdir ~/venv_files
 
# Download virtualenv files (not installed in the python version used in computerome)
curl -L -o ~/venv_files/setuptools-20.2.2-py2.py3-none-any.whl https://github.com/pypa/virtualenv/raw/develop/virtualenv_support/setuptools-20.2.2-py2.py3-none-any.whl
curl -L -o ~/venv_files/pip-8.1.0-py2.py3-none-any.whl https://github.com/pypa/virtualenv/raw/develop/virtualenv_support/pip-8.1.0-py2.py3-none-any.whl
curl -L -o ~/venv_files/virtualenv.py https://github.com/pypa/virtualenv/raw/develop/virtualenv.py
 
# Create a virtual environment
python ~/venv_files/virtualenv.py --extra-search-dir=~/venv_files ~/venv_cpm_pypeline
# Activate the environment
source ~/venv_cpm_pypeline/bin/activate

# Install cpm_pipeline as instructed above

# The pype command line utility will be available upon the "activation" of the environment or by specifying the full path, in this case:

# ~/venv_cpm_pypeline/bin/pype

# To deactivate the virtual env:
deactivate
```

Basic usage
-----------

Access first level modules:
```
$ pype
error: too few arguments
usage: pype [-p PROFILE] {snippets,pipelines,profiles} ...

Slim and simple framework to ease the managements of data, tools and pipelines in the computerome HPC

positional arguments:
    snippets        Snippets
    pipelines       List the available pipelines
    profiles        List of profiles

optional arguments:
  -p PROFILE, --profile PROFILE
                    Select the profile. This will define things like
                    databases, reference genomes paths, specific version of
                    programs to loads and other similar configurations
```

Access submodules in the selected level:
```
$ pype snippets
error: too few arguments
usage: pype snippets {test} ...

positional arguments:
  {test}
    test  test_snippets
```

Execute or access submodule:
```
$ pype snippets test
error: argument --test is required
usage: pype snippets test --test TEST [-o OPT]

optional arguments:
  --test TEST  Test metavar
  -o OPT       test option
```
```
$ pype snippets test --test World
Hello World
```
```
$ pype snippets test --test mate -o Cheers
Cheers mate
```


It is possible to pass local folders where to pick custom snippets and profiles via environment variables:
 
```
$ PYPE_SNIPPETS="/path/to/custom_snippets" PYPE_PROFILES="/path/to/custom_profiles" pype
```

Otherwise, custom **PYPE_SNIPPETS** and **PYPE_PROFILES** paths in the *~/.bashrc* (or equivalents) file would work as well.

[1]: https://computerome.dtu.dk
[2]: http://www.adaptivecomputing.com/
[3]: http://modules.sourceforge.net
[4]: https://virtualenv.pypa.io
