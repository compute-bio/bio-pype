# Test snippet that completes but doesn't create expected output

This snippet tests detection of missing output files even when the process exits successfully.

## description

Test snippet that exits with 0 but doesn't create the expected output file

## requirements

```yaml
ncpu: 1
time: '00:01:00'
mem: 100mb
```

## results

```bash
@/bin/sh, yaml

printf 'output_file: %(output)s'
```

## arguments

1. input/i

    - help: input text file
    - type: str
    - required: true

2. output/o

    - help: output file (will NOT be created)
    - type: str
    - required: true

## snippet

> _input_: input

```bash
@/bin/sh, succeeds_but_no_output

# Read input but intentionally don't create output
# This simulates a silent failure where the process succeeds but produces no output
cat '%(input)s' > /dev/null

# Exit successfully (exit code 0)
exit 0
```
