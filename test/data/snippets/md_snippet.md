# Example of writing a Markdown Snippet

This is a functional, albeit not very useful,
snippet written in a markdown document.

The markdown-snippet is parsed looking for the h2(\#\#)
headers, so the titles of the various sections need
to be exactly the same as in this example.

Comments around the functional parts (code chunks, ordered list
and block quote) are allowed, but please limit to basic
markdown, without using list and code chunks which
could interfere with the functionality of the snippet

## description

Test snippet from markdown-like syntax
with possibly multi-line text

## requirements

```yaml
ncpu: 1
time: '24:00:00'
mem: 2gb
```

## results

The *results* chunk uses the arguments specified
in *arguments* to produce a json or yaml code,
consisting in `keys` => `values` pairs describing the
final output file of the snippet.

The `keys` are used in the to connect the
tools in pipelines, passing the specified output
as input of another snippet/pipeline

The header starting with `@` specify the language/program
used to execute the code in the chunk and the parsing
method (json vs yaml) of the resulting output


```bash
@/bin/sh, yaml


printf  'file_out: %(output)s'
```


## arguments

An ordered list in markdown is parsed to create the help menu
in the snippet command line.

The structure will be passed to [python.argparse](https://docs.python.org/3/library/argparse.html).
The first line of the item is the argument option, and it will
be represented with the trailing `--` (or `-` if the variable has
only 1 character).
All the child items of the list (indented below the numbered line)
will be passed to the [`add_argument`](https://docs.python.org/3/library/argparse.html#the-add-argument-method)
method.

1. input/i
    - help: input file from the script
            from item list
    - type: str
    - required: true
    - nargs: *
  
2. output/o
    - help: output file from the script
            from item list
    - type: str
    - default: output.txt

## snippet

Before a snippet chunk it is possible to
add input and output tags; this will allow
to bind the necessary volumes in case of
execution of the snippet using containerized
applications.

the declaration it's done in a **blockquote** 
before the corresponding chunk.
the statement if _input_ or _output_ type it's
done right after the ">" sign of the block,
followed by the list of tags.

The _input_ and the _output_ tags are comprised by
the tags from the **arguments** paragraph (the longer
option, eg if the options i/input are provided, the tag
would be named input)

Additionally, tags from the **profiles** yaml and from
the **results** chunk can be used, by prefixing the name
with `profile_` or `results_`, respectively.

eg if in `profile.files` a file genome is defined by the
key `genome_fa` the tag in this paragraph will be
`profile_genome_fa`.
Similarly, if the results chunk returns a key `vcf`,
the corresponding tag used in this section will be ’results_vcf)s`.


> _input_: input

```bash
@/bin/sh, chk1, stdout=chk2, namespace=alpine_3

files_input='%(input)s'

cat $files_input | awk '{ print toupper($0) }'

```

Possible some comments or explanation here about 
the second chunk


> _output_: results_file_out



```bash
@/bin/sh, chk2, namespace=alpine_3

awk '{ print tolower($0) }' > '%(output)s'

```

## raw code example

The following section shows the raw code (not interpreted by
markdown) of the various sections.


````md

### Code for the requirements chunk

```yaml
ncpu: 1
time: '24:00:00'
mem: 2gb
```

### Code for the arguments lists

1. input/i
    - help: input file from the script
            from item list
    - type: str
    - required: true
    - nargs: *
  
2. output/o
    - help: output file from the script
            from item list
    - type: str
    - default: output.txt

### Code for the results chunk

```bash
@/bin/sh, yaml


printf  'file_out: %(output)s'
```

### Code for the snippet chunks and headers

> _input_: input

```bash
@/bin/sh, chk1, stdout=chk2, namespace=alpine_3

files_input='%(input)s'

cat $files_input | awk '{ print toupper($0) }'

```

> _output_: results_file_out


```bash
@/bin/sh, chk2, namespace=alpine_3

awk '{ print tolower($0) }' > '%(output)s'

```
````