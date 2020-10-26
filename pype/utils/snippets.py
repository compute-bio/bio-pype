##
# cSpell:word pype, struct, pydoc

import os
from pydoc import locate
from pype import __config__, __version__
from pype.misc import package_files

try:
    xrange = range
except NameError:
    pass

PYPE_SNIPPETS = __config__.PYPE_SNIPPETS
PYPE_PIPELINES = __config__.PYPE_PIPELINES
PYPE_QUEUES = __config__.PYPE_QUEUES
PIPELINES_API = __version__.PIPELINES_API


def get_snippets_md(subparsers, snippets={}):
    snippets_list = package_files(PYPE_SNIPPETS, '.md')
    for snippet in sorted(snippets_list):
        try:
            with open(snippet, 'rb') as pipe:
                snippet_dict = yaml.safe_load(snippet)
                snippet_name = os.path.basename(os.path.splitext(snippet)[0])
                snippets[snippet_name] = SnippetMd(snippet, snippet_name)
        except AttributeError:
            pass
    return snippets


def parse_code_chunk(text):
    chunks = list()
    temp_chunk = list()
    open_chunk = False
    for line in text.split('\n'):
        if line.startswith('```') and open_chunk is False:
            # metaline = line.strip()
            temp_chunk.append(line)
            open_chunk = True
        elif line.startswith('```') and open_chunk is True:
            temp_chunk.append(line)
            chunks.append('\n'.join(temp_chunk))
            open_chunk = False
            temp_chunk = list()
        elif open_chunk is True:
            temp_chunk.append(line)
        else:
            pass
    return chunks


def tentative_parse_smd(file_name):
    keywords = ('title', 'requirements', 'results', 'arguments', 'snippet')

    k_idx = None
    context = None
    context_txt = ''
    md_struct = dict()
    with open(file_name, 'rt') as input_md:
        for line in input_md:
            if line.startswith('#'):
                if context is not None:
                    md_struct[context] = context_txt
                k_idx = None
                context = None
                context_txt = ''
                line = line.strip().split(' ')
                if any([k in line for k in keywords]):
                    for item in line:
                        try:
                            k_idx = keywords.index(item)
                        except ValueError:
                            pass
                    context = keywords[k_idx]
            else:
                context_txt += line
        md_struct[context] = context_txt


class Snippet():
    def __init__(self):
        pass
