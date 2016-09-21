CPM pypeline
============

Simple and slim python framework to build, organize and standardize bioinformatics analyses.


>The system is built around the python [argparse][1] module, to provide command line interface to run the configured analyses.
>The framework is heavily customizable and provides basic method to access to [Environment Modules][3] and implements various queuing systems such as [moab/torque][2].

Install
-------

It is strongly advised to use [virtualenv][4] to install the module locally.

```
git clone https://bitbucket.org/ffavero/cpm_pypeline
cd cpm_pypeline
python setup.py test
python setup.py install
```

**Installation with virtualenv in the [computerome HPC][5] system:**

(Or in system where virtualenv is not installed at system level)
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

More  Details
-------------
It is possible to pass local modules for snippets and profiles via environment variables, An example with the package test modules: 

```
$ PYPE_SNIPPETS=test/data/snippets pype snippets
error: too few arguments
usage: pype snippets {reverse_fa,complement_fa,lower_fa,test} ...

positional arguments:
  {reverse_fa,complement_fa,lower_fa,test}
    reverse_fa          reverse a fasta sequence
    complement_fa       lower case a fasta sequence
    lower_fa            lower case a fasta sequence
    test                test_snippets    
```

**Snippets**

The snippets are python programs that perform a specific task:

```
$ PYPE_SNIPPETS=test/data/snippets pype snippets test
error: argument --test is required
usage: pype snippets test --test TEST [-o OPT]

optional arguments:
  --test TEST  Test metavar
  -o OPT       test option
```
```
$ PYPE_SNIPPETS=test/data/snippets pype snippets test --test World
Hello World
```
```
$ PYPE_SNIPPETS=test/data/snippets pype snippets test --test mate -o Cheers
Cheers mate
```
**Pipeline:**

The pipelines are a group of snippets, executable with a specif dependency order.

```
$ PYPE_SNIPPETS=test/data/snippets PYPE_PIPELINES=test/data/pipelines pype pipelines
error: too few arguments
usage: pype pipelines [--queue {echo,none}] {rev_compl_low_fa} ...

positional arguments:
  {rev_compl_low_fa}
    rev_compl_low_fa   Reverse Complement Lower case a fasta

optional arguments:
  --queue {echo,none}  Select the queuing system to run the pipeline
```

The command line interface for a pipeline is constructed on the fly from a pipeline specific YAML template, which also defines the dependency of the execution:

```
info:
   description: Reverse Complement Lower case a fasta
   date:        06/07/2016
snippet:
  name: lower_fa
  arguments:
    - -i: '%(complement_fa)s'
    - -o: '%(output)s'
  dependencies:
    snippets:
      - name: complement_fa
        arguments:
          - -i: '%(reverse_fa)s'
          - -o: '%(complement_fa)s'
        dependencies:
          snippets:
            - name: reverse_fa
              arguments:
                - -i: '%(input_fa)s'
                - -o: '%(reverse_fa)s'

```

resulting argparse interface:

```
$ PYPE_SNIPPETS=test/data/snippets PYPE_PIPELINES=test/data/pipelines pype pipelines rev_compl_low_fa
error: argument --complement_fa is required
usage: pype pipelines rev_compl_low_fa --complement_fa COMPLEMENT_FA --output
                                       OUTPUT --reverse_fa REVERSE_FA
                                       --input_fa INPUT_FA

optional arguments:
  --complement_fa COMPLEMENT_FA
                        complement_fa type: str
  --output OUTPUT       output type: str
  --reverse_fa REVERSE_FA
                        reverse_fa type: str
  --input_fa INPUT_FA   input_fa type: str
```

More details on [read the docs][6] (slowly documenting the various features/changes).


TODO:
-----
- Cleanup/refactoring of the code for Pipeline/Snippet classes
- Cleanup the pipeline structure to use the cleanest YAML syntax
- Enable to use also pipelines in the pipeline YAML definition

Future developments/implementation ideas:
---------------------------

**PipelineItem Definition:**

Short description for the future plan about pipeline development:

- The PipelineItem are block of information constituting a pipeline.
- A PipelineItem can be a snippet, another pipeline or the batch execution of a snippets or a pipeline
- The input of a batch snippet/pipeline consists in a tab separated file in which each line defines a run of the snippet/pipeline and each column refers to an argument of the snippet/pipeline (column names defines the specific argument).
- It would be nice to design a simple way to gather the results files of batches and insert them in a tag defined in the yaml file, to avoid manually cross checking entries from the batch input files and arguments in the pype commmand line
 
Possible `PipelineItem` attribute:

- Required:
  - `type`: possible values: `snippets`, `pipeline`, `batch_snippets`, `batch_pipeline`
  - `name`: name of the item to look for in the specified `type` category.
  - `arguments`: specific arguments for the selected `type`/`name` function
- Optional:
  - `dependencies`: a list of other `PipelineItem`
  - `requirements`: dictionary to alter the default in-snippets requirements (apply only for `snippets` and `batch_snippets`)


[1]: https://docs.python.org/2/library/argparse.html
[2]: http://www.adaptivecomputing.com/
[3]: http://modules.sourceforge.net
[4]: https://virtualenv.pypa.io
[5]: https://computerome.dtu.dk
[6]: http://cpm-pypeline.readthedocs.io
