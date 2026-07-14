# Test choice snippet

## description

Regression test snippet: verifies that an integer-typed argument combined
with `choices:` accepts a value present in those choices. Before the fix,
`choices:` was always parsed as raw strings while `type: int` converted
the CLI value to an int before the argparse choices check, so any valid
choice was rejected as "invalid choice".

## requirements

```yaml
ncpu: 1
time: '00:01:00'
mem: 1gb
```

## results

```bash
@/bin/sh, yaml

printf 'file_out: %(output)s'
```

## arguments

1. bin_size/n

    - help: bin size choice
    - type: int
    - choices: 100 500 1000
    - required: true

2. output/o

    - help: output file
    - type: str
    - required: true

## snippet

> _output_: results_file_out

```bash
@/bin/sh, write_choice

echo %(bin_size)i > '%(output)s'

```
