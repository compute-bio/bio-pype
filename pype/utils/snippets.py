##
# cSpell:word pype, struct, pydoc

import os
from pydoc import locate
from pype.__config__ import PYPE_SNIPPETS
from pype.misc import package_files

try:
    xrange = range
except NameError:
    pass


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


class Snippet:

    def __init__(self, module_def):
        try:
            __import__(module_def)
            self.module_name = mode_def.split('.')[-1]
            self.mod = getattr(
                parent, module_name)
       except ValueError as e:
           raise()

    def requirements(self):
        return self.mod.requirements

    def friendly_name(self, args):
        return self.mod.friendly_name(args)

    def add_parser(self, subparsers):
        return self.mod.add_parser(
            subparsers, self.module_name)
    
    def snippet(self, parser, args, profile, logs):
        program = getattr(
            self.mod, self.module_name)
        return program()
    
    


def get_modules(parent, subparsers, progs):
    mods = package_modules(parent)
    for mod in sorted(mods):
        try:
            __import__(mod)
            mod_name = mod.split('.')[-1]
            m = getattr(parent, mod_name)
            
            m.add_parser(subparsers, mod_name)
            progs[mod_name] = getattr(m, mod_name)
        except AttributeError:
            pass
    return progs
