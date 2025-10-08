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

Profiles are written in YAML format with these sections:

.. code:: yaml

   info:
     description: Brief description of the profile
     date: Creation or last update date

   files:
     # Reference data and resource paths
     
   programs:
     # Software and execution environment configuration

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

**Fields:** - ``description`` (required): Clear explanation of profile
purpose and use case - ``date`` (required): Profile creation or last
update date

**Additional optional fields:** You can add any custom fields needed for
documentation:

.. code:: yaml

   info:
     description: hg38 profile for cluster environment
     date: 17/10/2019
     genome_build: hg38
     programs_load: env_modules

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
     known_indels: /path/to/Homo_sapiens_assembly38.known_indels.vcf.gz
     mills_indels: /path/to/Mills_and_1000G_gold_standard.indels.hg38.vcf.gz
     
     # Calling regions
     wxs_regions: /path/to/exome_calling_regions.v1.interval_list
     wgs_regions: /path/to/wgs_calling_regions.hg38.interval_list
     
     # Other resources
     funcotator_germline: /path/to/funcotator/funcotator_dataSources.v1.7.20200521g
     funcotator_somatic: /path/to/funcotator/funcotator_dataSources.v1.7.20200521s
     somalier_sites: /path/to/databases/somalier/sites.hg38.vcf.gz

**Key Points:** - Use absolute paths for portability - Keys can be any
valid YAML identifier - Access in snippets as ``%(profile_key_name)s`` -
Use underscores in key names (not hyphens)

**Common file types:** - Reference genomes (FASTA, with indices) -
Variant databases (VCF/BCF files) - Interval/BED files for regions -
Annotation databases - Known sites for recalibration - Panel of normals
for variant calling

3. Programs Section
~~~~~~~~~~~~~~~~~~~

Configures software execution environments. Each program specifies how
it should be executed.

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
       namespace: env_module@gatk
       version: 4.1.9.0
       modulepath: /services/tools/modulefiles
       dependencies:
         - tools
         - java8

**Program Configuration Fields:**

-  ``namespace`` (required): Execution environment specification (see
   Namespaces section)
-  ``version`` (required): Software version
-  ``modulepath`` (for environment modules): Path to module files
-  ``dependencies`` (for environment modules): List of modules to load
   first
-  ``extra_args`` (for containers): Additional runtime arguments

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

   bwa mem %(profile_genome_fa)s read1.fq read2.fq &gt; aligned.sam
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

Example 1: HPC Cluster with Environment Modules
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code:: yaml

   info:
     description: hg38 profile using 1000 genome project human reference GRCh38DH
     date: 17/10/2019

   genome_build: 'hg38'
   programs_load: env_modules

   files:
     genome_build: hg38
     genome_fa: /home/projects/cu_10027/data/genomes/hg38/1000genomes/GRCh38DH/GRCh38_full_analysis_set_plus_decoy_hla.fa
     genome_len: /home/projects/cu_10027/data/genomes/hg38/1000genomes/GRCh38DH/GRCh38DH.len
     cosmic: /home/projects/cu_10027/data/genomes/hg38/1000genomes/GRCh38DH/Cosmic_v90.dictsorted.vcf.gz
     dbSNP: /home/projects/cu_10027/data/genomes/hg38/1000genomes/GRCh38DH/Homo_sapiens_assembly38.dbsnp138.vcf.gz
     known_indels: /home/projects/cu_10027/data/genomes/hg38/1000genomes/GRCh38DH/Homo_sapiens_assembly38.known_indels.vcf.gz
     mills_indels: /home/projects/cu_10027/data/genomes/hg38/1000genomes/GRCh38DH/Mills_and_1000G_gold_standard.indels.hg38.vcf.gz
     ExAC: /home/projects/cu_10027/data/genomes/exac/hg38/ExAC.r1.hg38.sites.vep.vcf.gz
     gnomAD: /home/projects/cu_10027/data/genomes/hg38/1000genomes/GRCh38DH/af-only-gnomad.hg38.vcf.gz
     common_ExAC: /home/projects/cu_10027/data/genomes/hg38/1000genomes/GRCh38DH/small_exac_common_3.hg38.vcf.gz
     mutect_pon: /home/projects/cu_10027/data/genomes/hg38/1000genomes/GRCh38DH/1000g_pon.hg38.vcf.gz
     wxs_regions: /home/projects/cu_10027/data/genomes/hg38/1000genomes/GRCh38DH/exome_calling_regions.v1.interval_list
     wgs_regions: /home/projects/cu_10027/data/genomes/hg38/1000genomes/GRCh38DH/wgs_calling_regions.hg38.interval_list
     gencode_bed: /home/projects/cu_10027/data/genomes/hg38/gencode/gencode.v30.delly.bed.gz
     gencode_excl: /home/projects/cu_10027/data/genomes/hg38/gencode/human.hg38.excl.tsv
     snpEff_db: /home/projects/cu_10027/data/databases/snpEff/v4.2/GRCh38.82
     funcotator_germline: /home/projects/cu_10027/data/databases/funcotator/funcotator_dataSources.v1.7.20200521g
     funcotator_somatic: /home/projects/cu_10027/data/databases/funcotator/funcotator_dataSources.v1.7.20200521s
     somalier_sites: /home/projects/cu_10027/data/databases/somalier/sites.hg38.vcf.gz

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
       namespace: env_module@gatk
       version: 4.1.9.0
       modulepath: /services/tools/modulefiles
       dependencies:
         - tools
         - java8
         
     picard:
       namespace: env_module@gatk
       version: 4.1.9.0
       modulepath: /services/tools/modulefiles
       dependencies:
         - java8
         - R
         - tools
         
     fastqc:
       namespace: env_module@fastqc
       version: 0.11.8
       modulepath: /services/tools/modulefiles
       dependencies:
         - perl
         - java8
         
     java8:
       namespace: env_module@java
       version: 1.8.0
       modulepath: /services/tools/modulefiles
       dependencies:
         - tools
         
     perl:
       namespace: env_module@perl
       version: 5.20.2
       modulepath: /services/tools/modulefiles
       dependencies:
         - tools
         
     tabix:
       namespace: env_module@tabix
       version: 1.2.1
       modulepath: /services/tools/modulefiles
       dependencies:
         - tools
         
     htslib:
       namespace: env_module@htslib
       version: 1.9
       modulepath: /services/tools/modulefiles
       dependencies:
         - tools
         
     mosdepth:
       namespace: env_module@mosdepth
       version: 0.3.1
       modulepath: /services/tools/modulefiles
       dependencies:
         - htslib
         - tools
         
     multiqc:
       namespace: env_module@multiqc
       version: 1.9
       modulepath: /services/tools/modulefiles
       dependencies:
         - anaconda3
         
     anaconda3:
       namespace: env_module@anaconda3
       version: 2020.07
       modulepath: /services/tools/modulefiles
       dependencies:
         - tools
         
     cov_tool:
       namespace: env_module@cov_tool
       version: '0.5.6'
       modulepath: /home/projects/cu_10027/apps/modulefiles
       dependencies:
         - R
         
     R:
       namespace: env_module@R
       version: '3.6.1'
       modulepath: /services/tools/modulefiles
       dependencies:
         - gcc
         - intel
         - tools
         
     intel:
       namespace: env_module@intel
       version: perflibs
       modulepath: /services/tools/modulefiles
       dependencies:
         - tools
         
     gcc:
       namespace: env_module@gcc
       version: 8.2.0
       modulepath: /services/tools/modulefiles
       dependencies:
         - tools
         
     somalier:
       namespace: env_module@somalier
       version: 0.2.11
       modulepath: /services/tools/modulefiles
       dependencies:
         - tools
         
     tools:
       namespace: env_module@tools
       version: ''
       modulepath: /services/tools/modulefiles
       
     torque:
       namespace: env_module@torque
       version: 6.1.0
       modulepath: /cm/shared/modulefiles

Example 2: Container-based Profile
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code:: yaml

   info:
     description: hg38 profile using 1000 genome project human reference GRCh38DH
     date: 17/10/2019

   genome_build: 'hg38'
   programs_load: env_modules

   files:
     genome_build: 'hg38'
     genome_build_vep: 'GRCh38'
     genome_build_vep_version: '104'
     genome_fa: /projects/bricsoftware/data/genome_reference/ref/hg38/GRCh38DH/GRCh38_full_analysis_set_plus_decoy_hla.fa
     genome_len: /projects/bricsoftware/data/genome_reference/ref/hg38/GRCh38DH/GRCh38DH.len
     gc_wig: /projects/bricsoftware/data/genome_reference/ref/hg38/GRCh38DH/GRCh38DH.gc50.wig.gz
     cosmic: /projects/bricsoftware/data/genome_reference/ref/hg38/GRCh38DH/Cosmic_v90.dictsorted.vcf.gz
     dbSNP: /projects/bricsoftware/data/genome_reference/ref/hg38/GRCh38DH/Homo_sapiens_assembly38.dbsnp138.vcf.gz
     known_indels: /projects/bricsoftware/data/genome_reference/ref/hg38/GRCh38DH/Homo_sapiens_assembly38.known_indels.vcf.gz
     mills_indels: /projects/bricsoftware/data/genome_reference/ref/hg38/GRCh38DH/Mills_and_1000G_gold_standard.indels.hg38.vcf.gz
     gnomAD: /projects/bricsoftware/data/genome_reference/ref/hg38/GRCh38DH/af-only-gnomad.hg38.vcf.gz
     common_ExAC: /projects/bricsoftware/data/genome_reference/ref/hg38/GRCh38DH/small_exac_common_3.hg38.vcf.gz
     mutect_pon: /projects/bricsoftware/data/genome_reference/ref/hg38/GRCh38DH/1000g_pon.hg38.vcf.gz
     wxs_regions: /projects/bricsoftware/data/genome_reference/ref/hg38/GRCh38DH/exome_calling_regions.v1.interval_list
     wxs_regions_bed: /projects/bricsoftware/data/genome_reference/ref/hg38/GRCh38DH/wgs_calling_regions.hg38.bed.gz
     wgs_regions: /projects/bricsoftware/data/genome_reference/ref/hg38/GRCh38DH/wgs_calling_regions.hg38.interval_list
     wgs_regions_bed: /projects/bricsoftware/data/genome_reference/ref/hg38/GRCh38DH/wgs_calling_regions.hg38.bed.gz
     somalier_sites: /projects/weischenfeldt_lab-AUDIT/data/genome_reference/variants/hg38/somalier.sites.hg38.wgs.vcf.gz

   programs:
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

   &gt; _input_: profile_genome_fa profile_dbSNP*

   ​```bash
   @/bin/sh, align, namespace=bwa

   bwa mem %(profile_genome_fa)s reads.fq &gt; aligned.sam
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

   samtools view -b input.sam &gt; output.bam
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
     description: <string>  # Required
     date: <string>         # Required
     # Any additional custom fields

   files:
     <key>: <absolute_path>  # Accessible as %(profile_<key>)s

   programs:
     <program_name>:
       namespace: <namespace_specification>  # Required
       version: <version_string>             # Required
       modulepath: <path>                    # For env_module only
       dependencies: [<list>]                # For env_module only
       extra_args: <string>                  # For docker only

Namespace Format Reference
~~~~~~~~~~~~~~~~~~~~~~~~~~

================== ============================
============================
Type               Format                       Example
================== ============================
============================
Path               ``path``                     ``path``
Environment Module ``env_module@<module_name>`` ``env_module@bwa``
Docker/Singularity ``docker@<img>``           ``docker@biocontainers/bwa``
================== ============================
============================

Variable Access in Snippets
~~~~~~~~~~~~~~~~~~~~~~~~~~~

-  **Profile files**: ``%(profile_<key_name>)s``
-  **Arguments**: ``%(argument_name)s``
-  **Results**: ``%(results_<key_name>)s``

--------------

Additional Resources
--------------------

-  **Bio_pype Snippets Documentation**: See how to use profile variables
   in snippets
-  **Environment Modules**: http://modules.sourceforge.net
-  **Python String Formatting**:
   https://docs.python.org/3/library/stdtypes.html#printf-style-string-formatting
