# title

Test snippet from markdown-like syntax
with possibly multi-line text

## requirements

```yaml
ncpu: 1
time: '24:00:00'
mem: 2gb
```

## results

`results` function  take a dictionary as input.
The dictionary keys are replaced in the code chunk below, which will 
produce a dictionary-like result wit the  expected snippet output files 

eg expected argv as input `{'-o': 'sample_name.fa'}`

```bash
keys='-o','--output'
my_file='%(-o)s'
echo '{output: $my_file}'
```

## arguments

input arguments

1. input/i
    - help: input file from the script
            from item list
    - type: string
    - nargs: *
  
2. output/o
    - help: output file from the script
            from item list
    - type: string

## snippet

```bash
@/bin/bash, chk1, stdout=chk2, namespace=alpine_3

files_input='%(input)s'

cat $files_input | awk '{ print toupper($0) }'

```

second cunk


```bash
@/bin/bash, chk2, namespace=alpine_3

awk '{ print tolower($0) }' > '%(output)s'

```