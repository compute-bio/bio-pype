# Test snippet with check_results disabled

This snippet tests that result file validation can be skipped by setting check_results=False.

## description

Test snippet that exits successfully but doesn't create output files, validation is skipped

## requirements

```yaml
ncpu: 1
time: '00:01:00'
mem: 100mb
```

## results

```bash
@/bin/sh, yaml, check_results=False

printf 'output_file: %(output)s'
```

## arguments

1. input/i

    - help: input text file
    - type: str
    - required: true

2. output/o

    - help: output file (will NOT be created, but check is disabled)
    - type: str
    - required: true

## snippet

> _input_: input

```bash
@/bin/sh, skips_check

# Read input but intentionally don't create output
# With check_results=False, this will succeed
cat '%(input)s' > /dev/null

# Exit successfully (exit code 0)
exit 0
```
