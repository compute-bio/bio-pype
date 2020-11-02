import os

os.environ['PYPE_SNIPPETS'] = 'test/data/md_snippets/snippets'


from pype.utils.snippets import  ArgumentList, snippets_md_list
from pype.utils.snippets import parse_code_chunk
md = snippets_md_list(dict())

print(md['test'].requirements())
for chunk in parse_code_chunk('test', md['test'].mod['snippet']):
    chunk.print()

al = ArgumentList('test', md['test'].mod['arguments'])

al.print()

print(' '.join([t.strip() for t in md['test'].mod['title'].strip().split('\n')]))