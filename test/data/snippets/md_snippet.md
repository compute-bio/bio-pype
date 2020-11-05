## title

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
in*arguments* to produce a json or yaml code,
consisting in `keys` => `values` pairs describing the
final output file f the snippet.

The `keys` are used in the to connect the
tools in pipelines, passing the specified output
as input of another snippet/pipeline

The header starting with `@` specify the parsing
method (json vs yaml) of the output produced by
the chunk, and the language used to process
the code in the chunk


```bash
@yaml, /bin/sh


printf  'file_out: %(output)s}'
```

## arguments

An ordered list in markdown is parsed to create the help menu
in the snippet command line.

The parsed structure will be parsed by [python.argparse](https://docs.python.org/3/library/argparse.html).
the first line of the item is the argument option, and it will
be represented with the trailing `--` (or `-` is the variable has
only 1 character).
All the child items of the list (indented below the numbered line)
will be passed to the argparse method.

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

The _input_ takes tags from the **arguments**
paragraph

The _output_ from the **results** paragraph



> _input_: %(input)s


```bash
@/bin/sh, chk1, stdout=chk2, namespace=alpine_3

files_input='%(input)s'

cat $files_input | awk '{ print toupper($0) }'

```

Possible some comments or explanation here about 
the second chunk


> _output_: %(file_out)s



```bash
@/bin/sh, chk2, namespace=alpine_3

awk '{ print tolower($0) }' > '%(output)s'

```