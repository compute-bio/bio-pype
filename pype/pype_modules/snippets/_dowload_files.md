# Dowload files

Dowload a list of files to a given path
## description

Dowload a list of files to a given path



## requirements

```yaml
ncpu: 1
time: '8:00:00'
mem: 2gb
```

## results

```python
@/usr/bin/env python3, json

import json
import os

outdir = '%(output)s'
urls = '%(urls)s'
res = {}
for url in urls.strip().split():
    res["file_%%i" %% len(
        res.keys())] = os.path.join(
            outdir, os.path.basename(url.strip()))
print(json.dumps(res))
```

## name

```python
@/bin/env python3
import os
urls = '%(urls)s'
n = len(urls.strip().split()):

print('dowload_'+ n)
```

## arguments

1. urls/u
    - help: urls do dowload
    - type: str
    - required: true
    - nargs: *
2. output/o
    - help: Output directory
    - type: str
    - required: true
3. tmp/t
    - help: Temporary folder
    - type: str
    - default: /scratch


## snippet


> _output_: output tmp

```bash
@/bin/sh, download

set -e

out_dir="%(output)s"
urls="%(urls)s"
tmp_dir="%(tmp)s"

for url in  ${urls}; do
    url_basename="$(basename ${url})"
    URL_TEMP=$(mktemp -p ${tmp_dir} ${url_basename}.XXXXX)
    echo "Saving ${url} to a temporary file ${URL_TEMP}"
    curl -fL -A "Mozilla/5.0" -o  ${URL_TEMP} ${url} \
        && mv ${URL_TEMP} ${out_dir}/${url_basename}
done

```
