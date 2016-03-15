In a nutshell:
==============

This tool uses the xmsub wrapper (a perl script that wrap around the msub command to allow arguments on programs submitted in queue) from `CBS`_.

An example use of this package: align two NGS samples and compare them to find somatic mutations. In the command line this task require for each sample a command for the alignment, a command for sorting and a command for indexing. After the two samples are precessed the results need to be compared by a *mutation caller*, usually specifying some database such as `COSMIC`_ or `dbSNP`_.

To perform the same operations in this framework, first we need to state the tools and sources in a profile file, then we need to write the small python *snippets* that correspond to each task (or pipe some tasks together when possible using, for instance, the python :py:mod:`subprocess` module). This enable to perform the same operation, without worrying of genomes paths or software version. The snippets can be executed in an interactive shell (msub -I in moab.), or we can use another category of scripts, the *pipelines*, aimed to handle multiple jobs involving series of snippets and able to manage job dependencies in the queuing system.

As an illustrative example, let's take the relevant lines from a profile, saved in a file names hg37.yaml:

   .. code-block:: yaml

        files:
           genome_fa:    /path/to/b37/genome.fa
           genome_fa_gz: /path/to/b37//genome.fa.gz
           exons_list:   /path/to/Broad.human.exome.b37.interval_list_coord.interval_list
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

And let's assume we have the *snippets* and the *pipelines* that handle the above mentioned tasks. The available options are accessible by the main command line interface: **pype**.

   .. code-block:: bash

      $ pype profiles
           default:          Default profile
           hg37:             Profile for the hg37 genome
           hg38:             Profile with the new assembly hg38
  
      $ pype snippets
           bwa_mem:          Align paired end fastQ files with the
                             bwa mem algorithm
           bam_sort:         Sort and index bam files with samtools
           mutect:           Call somatic mutation with mutect

      $ pype pipelines
           fastq_to_mutect:  Align and call mutations with mutect in
                             the queuing system

      $ pype -p hg37 snippets bwa_mem
           too few arguments:

           -1:               First mate fastQ
           -2:               Second mate fastQ
           -O:               Output BAM file (- for STDOUT)


      

Few more details:
_________________

The package is taking advantage of the :py:mod:`argparse` module capability to hierarchically parse arguments offering a convenient listing of the available programs and profiles, meanwhile document all the options of each executables. The system is meant to be easily extendibles by adding files (python scripts or yaml files for the profiles) to specific folders.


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

