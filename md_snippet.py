import os

os.environ['PYPE_SNIPPETS'] = 'test/data/md_snippets/snippets'


from pype.utils.snippets import  snippets_md_list
from pype.utils.snippets import parse_code_chunk
md = snippets_md_list(dict())

print(md['test'].requirements())
for chunk in parse_code_chunk('test', md['test'].mod['snippet']):
    chunk.print()


#print(md['test'].mod)
