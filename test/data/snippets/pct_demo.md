# Percent demo

## description

Demonstrates an unescaped percent sign

## requirements

```yaml
ncpu: 1
time: '00:01:00'
mem: 1gb
```

## results

```bash
@/bin/sh, yaml

printf 'out: %(output)s'
```

## arguments

1. output/o
    - help: output file
    - type: str
    - default: out.txt

## snippet

```bash
@/bin/sh, chk1

stamp=$(date +%Y%m%d)
echo "$stamp" > '%(output)s'
```
