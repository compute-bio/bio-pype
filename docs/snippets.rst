.. index:: Snippets

.. _snippets:

Snippets
========


A snippet is the basic execution unit of Bio_pype. Snippets define
reusable computational tasks and can be written in two formats:

1. **Markdown format** (recommended): Structured markdown file with
   embedded code chunks
2. **Python module format** (advanced): Python file with specific
   required functions

Both formats produce the same functionality but offer different levels
of control and portability.

--------------

Markdown Snippets (Recommended)
-------------------------------

Complete Example
~~~~~~~~~~~~~~~~

.. code:: markdown

   # Example Test Snippet

   ## description

   Converts text files to uppercase, then to lowercase

   ## requirements

   ​```yaml
   ncpu: 1
   time: '00:01:00'
   mem: 1gb
   ​```

   ## results

   ​```bash
   @/bin/sh, yaml

   printf 'file_out: %(output)s'
   ​```

   ## arguments

   1. input/i
       - help: input(s) text file
       - type: str
       - required: true
       - nargs: *

   2. output/o
       - help: output file
       - type: str
       - default: output.txt

   ## snippet

   &gt; _input_: input profile_dummy_file*

   ​```bash
   @/bin/sh, chk1, stdout=chk2, namespace=alpine_3

   files_input='%(input)s'
   dummy_file='%(profile_dummy_file)s'

   cat $files_input $dummy_file | awk '{ print toupper($0) }'
   ​```

   &gt; _output_: results_file_out

   ​```bash
   @/bin/sh, chk2, namespace=alpine_3

   awk '{ print tolower($0) }' &gt; '%(output)s'
   ​```

Section Breakdown
~~~~~~~~~~~~~~~~~

1. Title (Required)
^^^^^^^^^^^^^^^^^^^

.. code:: markdown

   # Snippet Title

The snippet name is determined by the **filename** (without ``.md``
extension), not the title. The title is for documentation only.

2. Description (Required)
^^^^^^^^^^^^^^^^^^^^^^^^^

.. code:: markdown

   ## description

   Brief explanation of the snippet's purpose and functionality

3. Requirements (Required)
^^^^^^^^^^^^^^^^^^^^^^^^^^

Specifies computational resources for job schedulers.

.. code:: markdown

   ## requirements

   ​```yaml
   ncpu: 4          # Number of CPU cores
   time: '02:00:00' # Max runtime (HH:MM:SS)
   mem: 8gb         # Memory allocation
   ​```

4. Results (Required)
^^^^^^^^^^^^^^^^^^^^^

Defines output files as a YAML dictionary. Must return key-value pairs
mapping result names to file paths.

.. code:: markdown

   ## results

   ​```bash
   @/bin/sh, yaml

   printf 'output_bam: %(output_dir)s/alignment.bam\n'
   printf 'output_index: %(output_dir)s/alignment.bam.bai'
   ​```

**Key points:** - Must include ``yaml`` format specifier in code chunk
header - Use ``%(variable)s`` syntax to reference arguments - Output
keys are prefixed with ``results_`` when used in snippet chunks

5. Arguments (Required)
^^^^^^^^^^^^^^^^^^^^^^^

Defines command-line interface using numbered list format (parsed by
``argparse``).

.. code:: markdown

   ## arguments

   1. input/i
       - help: Input file description
       - type: str
       - required: true
       - nargs: *

   2. output/o
       - help: Output file path
       - type: str
       - default: output.txt

   3. threads/t
       - help: Number of threads
       - type: int
       - default: 4

**Argument format:** - ``argument_name/short_flag`` (e.g., ``input/i``
creates ``--input`` and ``-i``) - Standard ``argparse`` parameters:
``help``, ``type``, ``required``, ``default``, ``nargs``, ``choices``,
etc.

6. Name (Optional)
^^^^^^^^^^^^^^^^^^

Override the default snippet name with a custom friendly name.

.. code:: markdown

   ## name

   ​```python
   @python

   print('analysis_%(sample_id)s_%(timestamp)s')
   ​```

7. Snippet (Required)
^^^^^^^^^^^^^^^^^^^^^

Contains the execution code, organized as code chunks with optional
input/output declarations.

.. code:: markdown

   ## snippet

   &gt; _input_: input_arg1 profile_config_file

   ​```bash
   @/bin/sh, chunk1, stdout=chunk2, namespace=docker_image

   # Your code here
   # Variables available: %(input_arg1)s, %(profile_config_file)s
   ​```

   &gt; _output_: results_output_file

   ​```bash
   @/bin/sh, chunk2

   # Process and write to %(results_output_file)s
   ​```

Code Chunk Syntax
~~~~~~~~~~~~~~~~~

Code chunks use the following header format:

::

   @interpreter, chunk_name, [options]

**Components:** - ``@interpreter``: Execution environment (e.g.,
``/bin/sh``, ``python``, ``Rscript``) - ``chunk_name``: Unique
identifier for the chunk - ``stdout=next_chunk``: Pipe output to another
chunk - ``stderr=file``: Redirect stderr - ``namespace=env``: Execution
namespace (see Namespaces section)

Variable Substitution
~~~~~~~~~~~~~~~~~~~~~

Variables are substituted using Python string formatting:
``%(variable_name)s``

**Variable sources:**

1. **Arguments**: Use argument name directly

   -  ``--input`` → ``%(input)s``

2. **Profile files**: Prefixed with ``profile_``

   -  Profile key ``genome_fa`` → ``%(profile_genome_fa)s``

3. **Results**: Prefixed with ``results_``

   -  Results key ``output_bam`` → ``%(results_output_bam)s``

Input/Output Declarations
~~~~~~~~~~~~~~~~~~~~~~~~~

Use blockquotes to declare dependencies:

.. code:: markdown

   &gt; _input_: var1 var2 var3*

   ​```bash
   # Code chunk
   ​```

   &gt; _output_: results_key1 results_key2

**Input declaration:** - Lists variables required by the chunk -
Variables with ``*`` indicate profile or results variables (e.g.,
``profile_*`` or ``results_*``)

**Output declaration:** - Lists which results keys this chunk produces -
Used for dependency tracking

--------------

Namespaces
----------

Namespaces define the execution environment for code chunks. Set in
profile files or chunk headers.

Supported Namespaces
~~~~~~~~~~~~~~~~~~~~

1. Path (Default)
^^^^^^^^^^^^^^^^^

Executes commands from system PATH.

.. code:: markdown

   ​```bash
   @/bin/sh, chunk1, namespace=path

   samtools view -h alignment.bam
   ​```

2. Environment Modules
^^^^^^^^^^^^^^^^^^^^^^

Loads modules before execution (requires Environment Modules system).

.. code:: yaml

   # In profile
   namespace:
     samtools_env:
       type: modules
       modules:
         - samtools/1.15
         - htslib/1.15

.. code:: markdown

   ​```bash
   @/bin/sh, chunk1, namespace=samtools_env

   samtools view -h alignment.bam
   ​```

3. Docker/Singularity/uDocker
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Executes chunk inside a container.

.. code:: yaml

   # In profile
   namespace:
     biocontainer:
       type: docker
       image: quay.io/biocontainers/samtools:1.15

.. code:: markdown

   ​```bash
   @/bin/sh, chunk1, namespace=biocontainer

   samtools view -h alignment.bam
   ​```

--------------

Python Snippets (Advanced)
--------------------------

Python snippets provide more control and are useful for complex logic or
when direct Python execution is needed.

File Structure
~~~~~~~~~~~~~~

Python snippets must be in a proper Python module:

::

   my_snippets/
   ├── __init__.py          # Required for module
   ├── align_reads.py       # Snippet file
   └── process_variants.py  # Another snippet

The snippet name is the **filename without ``.py`` extension**.

Required Functions
~~~~~~~~~~~~~~~~~~

Every Python snippet must implement these four functions:

1. ``requirements()``
^^^^^^^^^^^^^^^^^^^^^

Returns resource requirements dictionary.

.. code:: python

   def requirements():
       return {
           'ncpu': 4,
           'time': '02:00:00',
           'mem': '8gb'
       }

2. ``results(argv)``
^^^^^^^^^^^^^^^^^^^^

Returns dictionary of output files. Receives parsed arguments.

.. code:: python

   def results(argv):
       """Define output files based on arguments"""
       try:
           output_file = argv['--output']
       except KeyError:
           output_file = argv['-o']
       
       return {
           'output_fasta': output_file,
           'output_log': output_file + '.log'
       }

**Note:** Access arguments using both long and short forms for
robustness.

3. ``add_parser(subparsers, module_name)``
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Creates argument parser (without adding arguments).

.. code:: python

   def add_parser(subparsers, module_name):
       """Create the argument parser"""
       return subparsers.add_parser(
           module_name,
           help='Brief description of snippet',
           add_help=False
       )

4. ``<snippet_name>(subparsers, module_name, argv, profile, log)``
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Main execution function. Function name must match the filename (without
``.py``).

.. code:: python

   def reverse_fa(subparsers, module_name, argv, profile, log):
       """Main execution function"""
       # Parse arguments
       parser = add_parser(subparsers, module_name)
       parser.add_argument('-i', '--input', required=True,
                          help='Input fasta file')
       parser.add_argument('-o', '--output', required=True,
                          help='Output fasta file')
       args = parser.parse_args(argv)
       
       # Your implementation here
       with open(args.input, 'rt') as infile, \
            open(args.output, 'wt') as outfile:
           # Process data
           pass

**Parameters:** - ``subparsers``: argparse subparsers object -
``module_name``: Name of the snippet - ``argv``: Command-line arguments
list - ``profile``: Profile configuration dictionary - ``log``: Logger
object

Optional: ``friendly_name(argv)``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Override default snippet name for logs and job IDs.

.. code:: python

   def friendly_name(argv):
       """Generate custom name for this execution"""
       try:
           input_file = argv['--input']
       except KeyError:
           input_file = argv['-i']
       
       # Clean up filename
       base_name = os.path.basename(input_file)
       base_name = base_name.replace('.gz', '').replace('.txt', '')
       
       return f'reverse_fa_{base_name}'

Complete Python Example
~~~~~~~~~~~~~~~~~~~~~~~

.. code:: python

   import os


   def requirements():
       """Define computational resources"""
       return {
           'ncpu': 1,
           'time': '00:01:00',
           'mem': '1gb'
       }


   def results(argv):
       """Define output files"""
       try:
           file = argv['--output']
       except KeyError:
           file = argv['-o']
       return {'out': file}


   def friendly_name(argv):
       """Generate friendly name for job tracking"""
       try:
           input_file = argv['--input']
       except KeyError:
           input_file = argv['-i']
       
       input_file = input_file.replace('.gz', '').replace('.txt', '')
       return f'reverse_fa_{os.path.basename(input_file)}'


   def add_parser(subparsers, module_name):
       """Create argument parser"""
       return subparsers.add_parser(
           module_name,
           help='Reverse a fasta sequence',
           add_help=False
       )


   def reverse_fa(subparsers, module_name, argv, profile, log):
       """Main execution: reverse FASTA sequences"""
       # Setup parser
       parser = add_parser(subparsers, module_name)
       parser.add_argument('-i', '--input', dest='input',
                          help='Input fasta file', required=True)
       parser.add_argument('-o', '--output', dest='output',
                          help='Output fasta file', required=True)
       args = parser.parse_args(argv)
       
       # Process FASTA file
       with open(args.input, 'rt') as input_file, \
            open(args.output, 'wt') as output:
           
           fasta_parser = parse_fasta(input_file)
           for header, sequence in fasta_parser:
               output.write(f'&gt;{header} reverse\n')
               
               # Write reversed sequence in 60-char lines
               rev_seq = sequence[::-1]
               for i in range(0, len(rev_seq), 60):
                   output.write(rev_seq[i:i+60] + '\n')


   def parse_fasta(file):
       """Parse FASTA format file"""
       header, sequence = '', ''
       for line in file:
           if line.startswith('&gt;'):
               if sequence:
                   yield (header, sequence)
               header = line[1:].strip()
               sequence = ''
           else:
               sequence += line.strip()
       if sequence:
           yield (header, sequence)

--------------

Choosing Between Markdown and Python
------------------------------------

Use Markdown when:
~~~~~~~~~~~~~~~~~~

-  Wrapping existing command-line tools
-  Running bash/shell scripts
-  Need portability across different execution environments
-  Want simpler, more declarative syntax
-  Working with bioinformatics pipelines

Use Python when:
~~~~~~~~~~~~~~~~

-  Need complex control flow or logic
-  Require direct Python library access
-  Have intricate data processing needs
-  Want better IDE support and debugging
-  Building reusable helper functions

--------------

Best Practices
--------------

1. **Use descriptive names**: Snippet filenames should clearly indicate
   their purpose
2. **Document thoroughly**: Include helpful descriptions and argument
   help text
3. **Handle errors gracefully**: Validate inputs and provide informative
   error messages
4. **Make snippets modular**: Each snippet should do one thing well
5. **Use namespaces**: Make snippets portable by leveraging namespace
   configuration
6. **Test with different arguments**: Ensure default values work and
   required arguments are validated
7. **Version control profiles**: Keep execution environments
   reproducible via profiles

--------------

Common Patterns
---------------

Chaining chunks with pipes
~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code:: markdown

   ​```bash
   @/bin/sh, step1, stdout=step2

   cat input.txt | awk '{print $1}'
   ​```

   ​```bash
   @/bin/sh, step2, stdout=step3

   sort -u
   ​```

   ​```bash
   @/bin/sh, step3

   grep "pattern" &gt; output.txt
   ​```

Using multiple inputs
~~~~~~~~~~~~~~~~~~~~~

.. code:: markdown

   ## arguments

   1. forward_reads/1
       - help: Forward reads
       - type: str
       - required: true

   2. reverse_reads/2
       - help: Reverse reads
       - type: str
       - required: true

   ## snippet

   &gt; _input_: forward_reads reverse_reads

   ​```bash
   @/bin/sh, align

   bwa mem reference.fa %(forward_reads)s %(reverse_reads)s &gt; aligned.sam
   ​```

Accessing profile variables
~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code:: markdown

   &gt; _input_: profile_reference_genome profile_dbsnp*

   ​```bash
   @/bin/sh, variant_call

   gatk HaplotypeCaller \
     -R %(profile_reference_genome)s \
     --dbsnp %(profile_dbsnp)s \
     -I input.bam -O output.vcf
   ​```

--------------

Additional Resources
--------------------

-  Profile configuration: See Bio_pype profiles documentation
-  Variable substitution: `Python string
   formatting <https: docs.python.org="" 3="" library="" stdtypes.html#printf-style-string-formatting="">`__
-  Environment Modules: `Environment Modules
   Project <http: modules.sourceforge.net="">`__

--------------

Quick Reference
---------------

Markdown Section Headers
~~~~~~~~~~~~~~~~~~~~~~~~

-  ``## description`` - Snippet description
-  ``## requirements`` - Resource requirements (YAML)
-  ``## results`` - Output file definitions (returns YAML dict)
-  ``## arguments`` - Command-line arguments (numbered list)
-  ``## name`` - Optional friendly name
-  ``## snippet`` - Execution code chunks

Variable Prefixes
~~~~~~~~~~~~~~~~~

-  Arguments: ``%(arg_name)s``
-  Profile: ``%(profile_key)s``
-  Results: ``%(results_key)s``

Python Required Functions
~~~~~~~~~~~~~~~~~~~~~~~~~

-  ``requirements()`` - Return resource dict
-  ``results(argv)`` - Return output files dict
-  ``add_parser(subparsers, module_name)`` - Create parser
-  ``<snippet_name>(...)`` - Main execution function
-  ``friendly_name(argv)`` - Optional custom name
</snippet_name></http:></https:></snippet_name>
