.. index:: Overview

In a nutshell:
==============

The framework is heavily based on the python :py:mod:`argparse` module
aiming for a self explanatory use of the main command line
interface: **pype**.

The management of tools version and sources (assembly/organisms)
is organized in *profiles* files.

.. code-block:: bash

   $ pype profiles
        default:          Default profile b37 from 1kg project
        hg19:             Profile for the UCSC hg19 assembly
        hg38:             Profile for the hg38 assembly human genome

Which are basically YAML files, an extract:

.. code-block:: yaml

    info:
        description: HG19 default profile
        date:        10/03/2016
    genome_build: 'hg19'
     files:
        genome_fa:    /path/to/b37/genome.fa
        genome_fa_gz: /path/to/b37//genome.fa.gz
        exons_list:   /path/to/exome_hg37_interval_list.txt
        db_snp:       /path/to/dbSNP/dbsnp_138.b37.vcf.gz
        cosmic:       /path/to/cosmic/CosmicCodingMuts.vcf.gz

     programs:
        samtools_1:
           - samtools
           - 1.2
        bwa:
           - bwa
           - 0.7.10
        mutect:
           - mutect
           - 1.1.7

Each tools is wrapped into a python function (*snippets*), which
is designed to load program specified in the selected profile, and
usually execute the tools using the :py:mod:`subprocess` module.

.. code-block:: bash

    $ pype snippets
    error: too few arguments
    usage: pype snippets [--log LOG]
                    {biobambam_merge,mutect,bwa_mem,freebayes}
                    ...

    positional arguments:
    {biobambam_merge,mutect,bwa_mem,freebayes}
    biobambam_merge     Mark duplicates and merge BAMs with biobambam
    mutect              Call germline and somatic variants with mutect
    bwa_mem             Align fastQ file with the BWA mem algorithm
    freebayes           A haplotype-based variant detector



The tools can be chained and combined together via YAML files
(*pipelines*)

.. code-block:: bash

    $ pype pipelines
    error: too few arguments
    usage: pype pipelines [--queue {msub,echo,none}] [--log LOG]
                     {bwa,freebayes,mutect,bwa_mem}
                     ...

    positional arguments:
    {bwa,delly,freebayes,mutect,bwa_mem}
    bwa                 Align with bwa mem, merge different lanes and
                        performs various QC stats
    freebayes           Freebayes pipeline from Fastq to VCF
    mutect              Mutect from fastq files
    bwa_mem             Align with bwa mem and performs QC stats

    optional arguments:
    --queue {msub,echo,none}
                       Select the queuing system to run the pipeline
    --log LOG          Path used to write the pipeline logs. Default
                       working directory.



A typical case study for demonstrate the advantages offered by this
package is to align two NGS samples and compare them to find somatic
mutations. In the command line this task require
for each sample a command for the alignment, a command for sorting and
a command for indexing. After the two samples are precessed
the results need to be compared by a *mutation caller*, usually
specifying some database such as `COSMIC`_ or `dbSNP`_.

The easiest and fastest way to implement the tasks is by wrapping
the command  line into bash script and submit them to a queuing
system, or run it directly in a shell.
However bash scripts, in the long run, are difficult to manage.

with the package each step can be launched separately, example of
usage of the alignment snippet:

.. code-block:: bash

    pype snippets bwa_mem
    usage:
    pype snippets bwa_mem -h HEADER -1 F1 -2 F2 [-t TMP] [-o OUT]

    optional arguments:
      -h HEADER          Header file containing the @RG groups,
                         or the comma separated header line
      -1 F1              First mate fastQ file
      -2 F2              Second mate fastQ file
      -t TMP, --tmp TMP  Temporary folder
      -o OUT, --out OUT  Output name for the bam file

or use the pipeline:

.. code-block:: bash

    pype pipelines mutect
    usage: pype pipelines mutect --tumor_bam TUMOR_BAM --out_dir OUT_DIR
                             --sample_name SAMPLE_NAME --normal_bam NORMAL_BAM
                             --normal_f1 NORMAL_F1 --normal_f2 NORMAL_F2
                             --header_normal HEADER_NORMAL --tumor_f1 TUMOR_F1
                             --tumor_f2 TUMOR_F2 --header_tumor HEADER_TUMOR

    optional arguments:
    --tumor_bam TUMOR_BAM
                        tumor_bam, type: str
    --out_dir OUT_DIR     out_dir, type: str
    --sample_name SAMPLE_NAME
                        sample_name, type: str
    --normal_bam NORMAL_BAM
                        normal_bam, type: str
    --normal_f1 NORMAL_F1
                        normal_f1, type: str
    --normal_f2 NORMAL_F2
                        normal_f2, type: str
    --header_normal HEADER_NORMAL
                        header_normal, type: str
    --tumor_f1 TUMOR_F1   tumor_f1, type: str
    --tumor_f2 TUMOR_F2   tumor_f2, type: str
    --header_tumor HEADER_TUMOR
                        header_tumor, type: str



Few more details:
_________________

example of loading the hg37 profile in the python prompt:
   .. code-block:: python
      :emphasize-lines: 4,6,7

      from pype.modules.profiles import get_profiles
      from pype.env_modules import get_module_cmd

      profile       = get_profiles({})['hg37']
      module = get_module_cmd()
      module('add', '/'.join(map(str, profile.programs['samtools_1'])))
      genome = profile.files['genome_fa_gz']



.. _CBS : http://cbs.dtu.dk
.. _COSMIC: http://cancer.sanger.ac.uk
.. _dbSNP: http://www.ncbi.nlm.nih.gov/SNP
