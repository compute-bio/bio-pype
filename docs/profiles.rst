.. index:: Profiles

.. _profiles:

Profiles
========

Profiles define execution environments for Bio_pype workflows. They
specify reference data locations and software configurations in a
portable, reproducible way. By separating environment configuration from
workflow logic, profiles enable the same pipeline to run across
different systems.

--------------

Profile Structure
-----------------

File Organization
~~~~~~~~~~~~~~~~~

Profiles must be organized as a Python module:

::

   my_profiles/
   ├── __init__.py           # Required for module
   ├── hg38_cluster.yaml     # Example profile
   ├── hg38_docker.yaml      # Another profile
   └── hg19_local.yaml       # Another profile

Profile Format
~~~~~~~~~~~~~~

Profiles are written in YAML format with three main sections:

.. code:: yaml

   info:
     description: Brief description of the profile  # required
     date: Creation or last update date             # required

   files:
     # Reference data paths (all values must be strings)
     genome_fa: /path/to/genome.fa

   programs:
     # Software namespace configurations
     bwa:
       namespace: env_module@bwa   # required
       version: 0.7.17             # required

--------------

Section Details
---------------

1. Info Section
~~~~~~~~~~~~~~~

Provides metadata about the profile.

.. code:: yaml

   info:
     description: hg38 profile using 1000 Genomes GRCh38DH reference
     date: 17/10/2019

**Required fields:**

- ``description``: Clear explanation of profile purpose and use case
- ``date``: Profile creation or last update date

**Optional fields:** You can add custom fields for documentation:

.. code:: yaml

   info:
     description: hg38 profile for cluster environment
     date: 17/10/2019
     genome_build: hg38

2. Files Section
~~~~~~~~~~~~~~~~

Defines paths to reference data, databases, and resources. These become
available to snippets as variables prefixed with ``profile_``.

.. code:: yaml

   files:
     # Genome reference
     genome_build: hg38
     genome_fa: /path/to/reference/GRCh38_full_analysis_set_plus_decoy_hla.fa
     genome_len: /path/to/reference/GRCh38DH.len

     # Variant databases
     dbSNP: /path/to/dbsnp138.vcf.gz
     cosmic: /path/to/Cosmic_v90.vcf.gz
     gnomAD: /path/to/af-only-gnomad.hg38.vcf.gz

     # Calling regions
     wxs_regions: /path/to/exome_calling_regions.v1.interval_list
     wgs_regions: /path/to/wgs_calling_regions.hg38.interval_list

**Requirements:**

- All values must be strings (file paths or identifiers)
- Use absolute paths for portability
- Use underscores in key names (not hyphens)

**Usage in snippets:** Access as ``%(profile_key_name)s``

**Common file types:**

- Reference genomes (FASTA, with indices)
- Variant databases (VCF/BCF files)
- Interval/BED files for regions
- Annotation databases

3. Programs Section
~~~~~~~~~~~~~~~~~~~

Configures software execution environments. Each program specifies how
it should be executed and is referenced by name in snippet ``namespace=`` options.

.. code:: yaml

   programs:
     bwa:
       namespace: env_module@bwa
       version: 0.7.15
       modulepath: /services/tools/modulefiles
       dependencies:
         - tools

     samtools:
       namespace: env_module@samtools
       version: 1.14
       modulepath: /services/tools/modulefiles
       dependencies:
         - tools

     gatk4:
       namespace: docker@broadinstitute/gatk
       version: 4.2.0.0
       extra_args: --bind /data:/data

**Required fields for each program:**

- ``namespace``: Execution environment (see Namespace Types below)
- ``version``: Software version string

**Optional fields:**

- ``modulepath``: Path to module files (for ``env_module`` namespace)
- ``dependencies``: List of modules to load first (for ``env_module``)
- ``extra_args``: Additional runtime arguments (for ``docker`` namespace)

--------------

Namespace Types
---------------

Namespaces define how programs are executed. Bio_pype supports three
main types:

1. Path
~~~~~~~

Uses programs available in system PATH.

.. code:: yaml

   programs:
     fastqc:
       namespace: path
       version: 0.11.9

**Usage in snippet:**

.. code:: markdown

   ​```bash
   @/bin/sh, chunk1, namespace=fastqc

   fastqc -o output/ input.fastq.gz
   ​```

2. Environment Modules
~~~~~~~~~~~~~~~~~~~~~~

Loads software using the Environment Modules system.

**Format:** ``env_module@<module_name>``

.. code:: yaml

   programs:
     bwa:
       namespace: env_module@bwa
       version: 0.7.17
       modulepath: /services/tools/modulefiles
       dependencies:
         - tools
         
     samtools:
       namespace: env_module@samtools
       version: 1.14
       modulepath: /services/tools/modulefiles
       dependencies:
         - tools
         - htslib
         
     gatk4:
       namespace: env_module@gatk
       version: 4.1.9.0
       modulepath: /services/tools/modulefiles
       dependencies:
         - tools
         - java8

**Fields:** - ``namespace``: Format is ``env_module@<module_name>`` -
``modulepath``: Path to the directory containing module files -
``dependencies``: List of modules to load before this one (loaded in
order)

**Usage in snippet:**

.. code:: markdown

   ​```bash
   @/bin/sh, align, namespace=bwa

   bwa mem %(profile_genome_fa)s read1.fq read2.fq > aligned.sam
   ​```

The namespace system will: 1. Load all modules in the ``dependencies``
list in order 2. Load the specified module (e.g., ``bwa``) 3. Execute
the code chunk 4. Unload modules after completion

3. Docker/Singularity/uDocker
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Runs programs inside containers.

**Format:** ``docker@<image_specification>``

.. code:: yaml

   programs:
     gatk4:
       namespace: docker@broadinstitute/gatk
       version: 4.2.0.0
       extra_args: --bind /data:/data,/scratch:/scratch
       
     parabricks:
       namespace: docker@sif/clara-parabricks
       version: 4.5.1
       extra_args: '--nv'

**Fields:** - ``namespace``: Format is ``docker@<image_path>`` or
``docker@<registry>/<img>`` - ``extra_args``: Additional arguments
passed to the container runtime - Volume mounts:
``--bind /host/path:/container/path`` - GPU access: ``--nv`` (for NVIDIA
GPU support with Singularity) - Multiple binds:
``--bind /path1:/path1,/path2:/path2``

**Usage in snippet:**

.. code:: markdown

   ​```bash
   @/bin/sh, variant_call, namespace=gatk4

   gatk HaplotypeCaller \
     -R %(profile_genome_fa)s \
     -I input.bam \
     -O output.vcf
   ​```

**Note:** The system supports Docker, Singularity, and uDocker. The
specific runtime used depends on your Bio_pype configuration.

--------------

Complete Profile Examples
-------------------------

Environment Modules Profile
~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code:: yaml

   info:
     description: hg38 profile using GRCh38DH reference
     date: 17/10/2019

   files:
     genome_fa: /data/genomes/hg38/GRCh38_full_analysis_set_plus_decoy_hla.fa
     genome_len: /data/genomes/hg38/GRCh38DH.len
     dbSNP: /data/genomes/hg38/Homo_sapiens_assembly38.dbsnp138.vcf.gz
     known_indels: /data/genomes/hg38/Homo_sapiens_assembly38.known_indels.vcf.gz
     wgs_regions: /data/genomes/hg38/wgs_calling_regions.hg38.interval_list

   programs:
     bwa:
       namespace: env_module@bwa
       version: 0.7.17
       modulepath: /services/tools/modulefiles
       dependencies:
         - tools

     samtools:
       namespace: env_module@samtools
       version: 1.14
       modulepath: /services/tools/modulefiles
       dependencies:
         - tools

     gatk4:
       namespace: env_module@gatk
       version: 4.2.0.0
       modulepath: /services/tools/modulefiles
       dependencies:
         - tools
         - java11

     tools:
       namespace: env_module@tools
       version: ''
       modulepath: /services/tools/modulefiles

Container-based Profile
~~~~~~~~~~~~~~~~~~~~~~~

.. code:: yaml

   info:
     description: hg38 profile using containers
     date: 17/10/2019

   files:
     genome_fa: /data/genomes/hg38/GRCh38_full_analysis_set.fa
     genome_len: /data/genomes/hg38/GRCh38.len
     dbSNP: /data/genomes/hg38/dbsnp138.vcf.gz

   programs:
     gatk4:
       namespace: docker@broadinstitute/gatk
       version: 4.2.0.0
       extra_args: --bind /data:/data

     parabricks:
       namespace: docker@sif/clara-parabricks
       version: '4.5.1'
       extra_args: '--nv'

--------------

Using Profiles in Snippets
--------------------------

Accessing Profile Variables
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Profile file paths are available in snippets with the ``profile_``
prefix:

.. code:: markdown

   ## snippet

   > _input_: profile_genome_fa profile_dbSNP*

   ​```bash
   @/bin/sh, align, namespace=bwa

   bwa mem %(profile_genome_fa)s reads.fq > aligned.sam
   ​```

   ​```bash
   @/bin/sh, call_variants, namespace=gatk4

   gatk HaplotypeCaller \
     -R %(profile_genome_fa)s \
     --dbsnp %(profile_dbSNP)s \
     -I input.bam -O output.vcf
   ​```

**Key points:** - All keys from the ``files`` section are prefixed with
``profile_`` - Use Python string formatting syntax:
``%(profile_key_name)s`` - In input declarations, suffix with ``*`` to
indicate it’s a profile variable: ``profile_genome_fa*``

Using Program Namespaces
~~~~~~~~~~~~~~~~~~~~~~~~

Reference program namespaces in chunk headers:

.. code:: markdown

   ​```bash
   @/bin/sh, chunk1, namespace=samtools

   samtools view -b input.sam > output.bam
   ​```

   ​```bash
   @/bin/sh, chunk2, namespace=gatk4

   gatk MarkDuplicates -I input.bam -O marked.bam -M metrics.txt
   ​```

The ``namespace`` parameter in the code chunk header must match a
program name defined in the profile’s ``programs`` section.

--------------

Best Practices
--------------

Organization
~~~~~~~~~~~~

-  **One profile per environment**: Create separate profiles for
   different execution environments
-  **Meaningful names**: Use descriptive names like
   ``hg38_cluster.yaml`` or ``hg38_docker.yaml``
-  **Module structure**: Keep profiles in a Python module with
   ``__init__.py``

Portability
~~~~~~~~~~~

-  **Absolute paths**: Use full absolute paths for all files
-  **Document paths**: Comment unusual or system-specific paths
-  **Test across systems**: Verify profiles work on target environments

Reproducibility
~~~~~~~~~~~~~~~

-  **Specify versions**: Always include version numbers for all programs
-  **Update dates**: Change the ``date`` field when modifying profiles
-  **Version control**: Track profiles in git alongside pipelines

Maintenance
~~~~~~~~~~~

-  **Regular updates**: Keep software versions current
-  **Validate paths**: Periodically check that file paths are still
   valid
-  **Comment changes**: Use YAML comments to document modifications

--------------

Troubleshooting
---------------

Common Issues
~~~~~~~~~~~~~

**Problem:** Variables not substituting in snippets

**Solution:** - Ensure the key exists in the ``files`` section - Use
correct prefix: ``%(profile_key_name)s`` - Check spelling of the key
name

**Problem:** Module not found

**Solution:** - Verify ``modulepath`` is correct - Check that the module
exists on your system - Ensure dependencies are listed in correct order

**Problem:** Container not accessible

**Solution:** - Verify the image path or registry is correct - Check
that container runtime (Docker/Singularity) is available - Ensure
``extra_args`` are appropriate for your container system

**Problem:** File not found errors

**Solution:** - Verify paths in profile are correct and absolute - Check
file permissions - Ensure paths are accessible from compute nodes (for
cluster systems)

--------------

Reference
---------

Profile Structure Summary
~~~~~~~~~~~~~~~~~~~~~~~~~

.. code:: yaml

   info:
     description: <string>  # required
     date: <string>         # required

   files:
     <key>: <string>        # all values must be strings

   programs:
     <program_name>:
       namespace: <namespace>  # required
       version: <string>       # required
       modulepath: <path>      # env_module only
       dependencies: [<list>]  # env_module only
       extra_args: <string>    # docker only

Namespace Formats
~~~~~~~~~~~~~~~~~

.. list-table::
   :widths: 25 35 40
   :header-rows: 1

   * - Type
     - Format
     - Example
   * - System PATH
     - ``path``
     - ``path``
   * - Environment Module
     - ``env_module@<module>``
     - ``env_module@bwa``
   * - Container
     - ``docker@<image>``
     - ``docker@broadinstitute/gatk``

Using Profile Values in Snippets
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Profile file values are accessed in snippets using ``%(profile_<key>)s`` syntax.
See :ref:`snippets` for complete variable substitution documentation.

--------------

Profile CLI Commands
--------------------

Bio_pype provides CLI commands for managing and validating profiles.

pype profiles info
~~~~~~~~~~~~~~~~~~

List available profiles or show details of a specific profile::

    # List all available profiles
    pype profiles info --all

    # Show details of a specific profile
    pype profiles info --profile hg38_cluster

pype profiles check
~~~~~~~~~~~~~~~~~~~

Validate a profile's files and programs::

    # Check both files and programs
    pype profiles check my_profile

    # Check only file paths exist
    pype profiles check my_profile --files

    # Check only program namespaces are valid
    pype profiles check my_profile --programs

    # Specify log directory
    pype profiles check my_profile --log /path/to/logs

**Output:** Shows validation results for each file path (exists/missing) and
each program namespace (valid/invalid).

pype profiles pull
~~~~~~~~~~~~~~~~~~

Pull container images for all docker-namespace programs in a profile::

    # Pull all container images
    pype profiles pull my_profile

    # Force re-pull even if images exist
    pype profiles pull my_profile --force

    # Use custom cache directory
    pype profiles pull my_profile --cache /path/to/singularity/cache

**Requires:** ``PYPE_SINGULARITY_CACHE`` configured or ``--cache`` specified.

--------------

Additional Resources
--------------------

-  **Bio_pype Snippets Documentation**: See how to use profile variables
   in snippets
-  **Environment Modules**: http://modules.sourceforge.net
-  **Python String Formatting**:
   https://docs.python.org/3/library/stdtypes.html#printf-style-string-formatting
