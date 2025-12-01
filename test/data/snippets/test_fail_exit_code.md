# Test snippet that fails with non-zero exit code

This snippet is designed to test error propagation when a command fails.

## description

Test snippet that intentionally fails with exit code 1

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

    - help: output file
    - type: str
    - required: true

## snippet

> _input_: input

```bash
@/bin/sh, failing_command

# This command will fail with exit code 1
cat '%(input)s'
exit 1
```
