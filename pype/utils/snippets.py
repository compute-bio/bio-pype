import os
import re
import yaml
import json
import argparse
from subprocess import PIPE, Popen
from pype.__config__ import PYPE_SNIPPETS, PYPE_TMP
from pype.misc import package_modules, package_files, generate_uid, \
    basename_no_extension, bases_format
from pype.process import Command


def snippets_modules_list(snippets_dict):
    snippets_modules = package_modules(PYPE_SNIPPETS)
    for snippets_module in sorted(snippets_modules):
        snippet_name = snippets_module.split('.')[-1]
        snippet_i = Snippet(
            PYPE_SNIPPETS, snippet_name, snippets_module)
        snippets_dict[snippet_name] = snippet_i
    return snippets_md_list(snippets_dict)


def snippets_md_list(snippets_dict):
    snippets_modules = package_files(PYPE_SNIPPETS, 'md')
    for snippets_module in sorted(snippets_modules):
        snippet_name = os.path.basename(
            os.path.splitext(snippets_module)[0])
        snippet_i = SnippetMd(
            PYPE_SNIPPETS, snippet_name, snippets_module)
        snippets_dict[snippet_name] = snippet_i
    return snippets_dict


class Snippet:

    def __init__(self, parent, module_name, module_def):
        try:
            __import__(module_def)
            self.module_name = module_name
            self.mod = getattr(
                parent, self.module_name)
        except ValueError as e:
            raise e

    def requirements(self):
        return self.mod.requirements()

    def friendly_name(self, args):
        try:
            return self.mod.friendly_name(args)
        except AttributeError:
            return self.module_name

    def results(self, args):
        return self.mod.results(args)

    def add_parser(self, subparsers):
        return self.mod.add_parser(
            subparsers, self.module_name)

    def snippet(self, parser, args, profile, log):
        program = getattr(
            self.mod, self.module_name)
        return program(
            parser, self.module_name, args, profile, log)


class SnippetMd:

    def __init__(self, parent, module_name, module_def):
        try:
            self.module_name = module_name
            self.parse(module_def)
        except ValueError as e:
            raise e
        self.cached_results = None
        self.cached_name = None

    def requirements(self):
        requirements_chunk = self.mod['requirements'].strip().split('\n')
        requirements = None
        if 'yaml' in requirements_chunk[0]:
            requirements = yaml.safe_load(
                '\n'.join(
                    [i for i in requirements_chunk if not i.startswith(
                        '```')]))
        elif 'json' in requirements_chunk[0]:
            requirements = json.load(
                '\n'.join(
                    [i for i in requirements_chunk if not i.startswith(
                        '```')]))
        return requirements

    def friendly_name(self, args):
        if self.cached_name is None:
            args = self.return_args(args)
            try:
                self.parse_name_chunks(PYPE_TMP)
                self.name_chunk.write_code(args)
                self.cached_name = self.name_chunk.run()
            except KeyError:
                self.cached_name = self.module_name
        else:
            pass
        return self.cached_name

    def results(self, args):
        if self.cached_results is None:
            args = self.return_args(args)
            self.parse_results_chunks(PYPE_TMP)
            self.results_chunk.write_code(args)
            self.cached_results = self.results_chunk.run()
        else:
            pass
        return self.cached_results

    def add_parser(self, subparsers):
        description = ' '.join([t.strip() for t in self.mod[
            'description'].strip().split('\n')])
        return subparsers.add_parser(
            self.module_name, help=description, add_help=False)

    def argparse(self, parser):
        arguments = ArgumentList(
            self.module_name, self.mod['arguments'])
        return arguments.add_to_parser(
            self.add_parser(parser))

    def snippet(self, parser, args, profile, log):
        self.parse_snippet_chunks(log.__path__)
        args = self.argparse(parser).parse_args(args)
        args = vars(args)
        commands = ChunksCommands(log, profile)
        commands.add_chunks(
            self.snippet_chunks, args, self.results(args),
            self.requirements())
        commands.run_chunks()

    def parse(self, file_name):
        self.mod = {}
        keywords = (
            'description',  'requirements',  'results',
            'arguments',  'snippet', 'name')
        k_idx = None
        context = None
        context_txt = ''
        with open(file_name, 'rt') as input_md:
            for line in input_md:
                if line.startswith('## '):
                    if context is not None:
                        self.mod[context] = context_txt
                    k_idx = None
                    context = None
                    context_txt = ''
                    line = line.strip().split(' ')
                    if any(k in line for k in keywords):
                        for item in line:
                            try:
                                k_idx = keywords.index(item)
                            except ValueError:
                                pass
                        context = keywords[k_idx]
                else:
                    context_txt += line
            self.mod[context] = context_txt

    def parse_snippet_chunks(self, pwd):
        self.snippet_chunks = []
        chunk_header = []
        open_chunk = False
        lines_splits = (
            line for line in self.mod['snippet'].split('\n'))
        for line in lines_splits:
            if line.startswith('>') and open_chunk is False:
                chunk_header.append(line.lstrip(
                    '>').strip())
            elif line.startswith('```') and open_chunk is False:
                chunk = CodeChunk(
                    self.module_name, next(lines_splits), pwd)
                chunk.io_header = chunk_header
                chunk_header = []
                self.snippet_chunks.append(chunk)
                open_chunk = True
            elif line.startswith('```') and open_chunk is True:
                open_chunk = False
            elif open_chunk is True:
                self.snippet_chunks[
                    len(self.snippet_chunks) - 1].add_code(line)

    def parse_results_chunks(self, pwd):
        self.results_chunk = None
        open_chunk = False
        lines_splits = (
            line for line in self.mod['results'].split('\n'))
        for line in lines_splits:
            if line.startswith('```') and open_chunk is False:
                self.results_chunk = ResultsChunk(
                    self.module_name, next(lines_splits), pwd)
                open_chunk = True
            elif line.startswith('```') and open_chunk is True:
                open_chunk = False
            elif open_chunk is True:
                self.results_chunk.add_code(line)

    def parse_name_chunks(self, pwd):
        self.name_chunk = None
        open_chunk = False
        lines_splits = (
            line for line in self.mod['name'].split('\n'))
        for line in lines_splits:
            if line.startswith('```') and open_chunk is False:
                header = next(lines_splits)
                if header.startswith('@'):
                    self.name_chunk = NameChunk(
                        self.module_name, header, pwd)
                else:
                    self.name_chunk = NameChunk(
                        self.module_name, str(), pwd)
                    self.name_chunk.add_code(header)
                open_chunk = True
            elif line.startswith('```') and open_chunk is True:
                open_chunk = False
            elif open_chunk is True:
                self.name_chunk.add_code(line)

    def return_args(self, args):
        if any(k.startswith('-') for k in args.keys()):
            matching_args = {}
            parser = argparse.ArgumentParser(
                prog='pype', description=self.module_name)
            subparsers = parser.add_subparsers(dest='modules')
            arg_parser = self.argparse(subparsers)
            # FIXME using the internal _actions attribute is an hack
            # future releases of argparse may broke this behavior
            # (hover it's not being the case in the last 5 or so
            # years :)).
            for action in arg_parser._actions:
                options = action.option_strings
                dest = action.dest
                for key in args:
                    if key in options:
                        matching_args[dest] = args[key]
            args = matching_args
        return args

# FIXME Code to implement the SnippetMd class
# it will need to be refactored after a
# final implementation


class CodeChunk:

    def __init__(self, snippet_name, header, code_path):
        self.snippet_name = snippet_name
        self.parse_header(header)
        self.code = []
        self.io_header = str()
        random_id = generate_uid(n=4)
        self.code_file = os.path.join(
            code_path, '%s_%s_%s' % (
                random_id, self.snippet_name, self.id))

    def add_code(self, line):
        self.code.append(line)

    def parse_header(self, header):
        header = [h.strip() for h in header.lstrip('@').split(',')]
        try:
            self.id = header[1]
            self.program = header[0]
            self.attr = {}
            for attr in header[2:]:
                split_attr = attr.split('=')
                self.attr[split_attr[0]] = split_attr[1]
        except IndexError:
            raise(Exception('Unformatted header %s for snippet %s' % (
                ', '.join(header), self.snippet_name)))

    def write_code(self, args, log=None):
        args_replace = {}
        for arg_key in args:
            arg_value = args[arg_key]
            if isinstance(arg_value, list):
                args_replace[arg_key] = ' '.join(arg_value)
            else:
                args_replace[arg_key] = arg_value
        code_main = '\n'.join(self.code) % args_replace
        with open(self.code_file, 'wt') as code_file:
            code_file.write('#!%s\n\n' % self.program)
            code_file.write(code_main)
        os.chmod(self.code_file, 0o760)
        if log is not None:
            log.log.info('Write chunk %s code into %s' % (
                self.id, self.code_file))

    def set_io(self, args):
        self.input = []
        self.output = []
        items = None
        io_switch = None
        for line in self.io_header:
            line = line.split(':')
            if len(line) == 2:
                items = line[1].split()
                io_switch = line[0].strip()
            elif len(line) == 1:
                items = line[0].split()
            for item in items:
                item = item.strip()
                if io_switch == '_input_':
                    wildcard = ''
                    if item.endswith('*'):
                        item = item[:-1]
                        wildcard = '(*)'
                    elif item.endswith('..'):
                        item = item[:-2]
                        wildcard = '(..)'
                    value = args[item]
                    if isinstance(value, list):
                        self.input += value
                    else:
                        self.input.append('%s%s' % (
                            value, wildcard))
                elif io_switch == '_output_':
                    self.output.append(args[item])


class ResultsChunk(CodeChunk):

    def parse_header(self, header):
        header = [h.strip() for h in header.lstrip('@').split(',')]
        try:
            self.parser = header[1]
            self.program = header[0]
            self.id = 'results'
        except IndexError:
            raise Exception('Unformatted header %s for snippet %s' % (
                ', '.join(header), self.snippet_name))

    def run(self):
        parsed_results = None
        command = Popen(
                [self.code_file], stdin=PIPE, stdout=PIPE)
        results = command.communicate()
        if self.parser == 'yaml':
            parsed_results = yaml.safe_load(results[0])
        elif self.parser == 'json':
            parsed_results = json.loads(results[0])
        os.remove(self.code_file)
        return parsed_results


class NameChunk(CodeChunk):

    def parse_header(self, header):
        if header == '':
            self.program = '/bin/bash'
        else:
            header = [h.strip() for h in header.lstrip('@').split(',')]
            self.program = header[0]
        self.id = 'friendly_name'

    def run(self):
        command = Popen(
                [self.code_file], stdin=PIPE, stdout=PIPE)
        results = command.communicate()
        os.remove(self.code_file)
        return results[0].strip().decode("utf-8")


class ArgumentList:
    def __init__(self, snippet_name, text):
        self.snippet_name = snippet_name
        self.text = text
        self.indent = 4
        self.index_re = re.compile(r'\b\d+\b')
        self.arg_re = re.compile(r'^[ ]{0,%d}\d+\.[ ]+(.*)' % (
            self.indent - 1))
        self.opt_re = re.compile(r'-\s*([^\n]+):')
        self.arguments = []
        self.parse_text(text)

    def parse_text(self, text):
        index_list = 0
        last_option = None
        for line in text.split('\n'):
            if self.arg_re.match(line):
                index_list = int(self.index_re.findall(line)[0])
                arg = self.arg_re.findall(line)[0]
                self.arguments.append({})
                self.arguments[index_list - 1]['argument'] = arg
                self.arguments[index_list - 1]['options'] = {}

            elif index_list > 0:
                text = line.strip()
                if self.opt_re.match(text):
                    last_option = self.opt_re.findall(text)[0]
                    text_option = text.split(':', 1)[1].strip()
                    self.arguments[index_list - 1]['options'][
                        last_option] = text_option
                else:
                    if len(text) == 0:
                        pass
                    else:
                        self.arguments[index_list - 1]['options'][
                            last_option] += ' %s' % text

    def add_to_parser(self, parser):
        type_dict = {
            'str': str,
            'int': int,
            'float': float
        }
        for argument in self.arguments:
            arg = argument['argument'].split('/')
            for i in range(len(arg)):
                if len(arg[i]) == 1:
                    arg[i] = '-%s' % arg[i]
                else:
                    arg[i] = '--%s' % arg[i]
            parser_opts = (
                'help', 'default', 'required', 'nargs',
                'type', 'action', 'choices')
            arg_opts = {}
            for opt_key in argument['options']:
                if opt_key in parser_opts:
                    if opt_key == 'required':
                        if argument['options'][opt_key] == 'true':
                            arg_opts[opt_key] = True
                    elif opt_key == 'type':
                        arg_opts[opt_key] = type_dict[
                            argument['options'][opt_key]]
                    elif opt_key == 'choices':
                        if ',' in argument['options'][opt_key]:
                            arg_opts[opt_key] = [
                                choice.strip() for choice in argument[
                                    'options'][opt_key].split(',')]
                        else:
                            arg_opts[opt_key] = [
                                choice.strip() for choice in argument[
                                    'options'][opt_key].split()]
                    else:
                        arg_opts[opt_key] = argument[
                            'options'][opt_key]
            parser.add_argument(
                *arg, **arg_opts)
        return parser


class ChunksCommands:

    def __init__(self, log, profile):
        self.log = log
        self.profile = profile
        self.commands = {}
        self.run_order = []

    def add_chunks(self, chunks, args, results, requirements):
        profile_dict = {
            'profile_%s' % key: val for key, val in self.profile.files.items()}
        results_dict = {
            'results_%s' % key: val for key, val in results.items()}
        requirements_dict = {
            'requirements_%s' % key: val for key, val in requirements.items()}
        try:
            mem_req_mb = int(
                bases_format(
                    requirements_dict['requirements_mem']) / (1000 * 1000))
            requirements_dict['requirements_mem'] = mem_req_mb
        except KeyError:
            pass
        profile_genome_build = {
            'profile_genome_build': self.profile.genome_build}
        tmp_dict = {'pype_tmp': PYPE_TMP}
        extra_args = {
            **args, **profile_dict, **results_dict, **tmp_dict,
            **requirements_dict, **profile_genome_build}
        for chunk in chunks:
            chunk.set_io(extra_args)
            chunk.write_code(extra_args, self.log)
            self.commands[chunk.id] = Command(
                chunk.code_file, self.log, self.profile, chunk.id)
            for input_file in chunk.input:
                if input_file.endswith('(*)'):
                    input_file = input_file[:-3]
                    self.commands[chunk.id].add_input(
                        input_file, match='recursive')
                if input_file.endswith('(..)'):
                    input_file = input_file[:-4]
                    input_file = os.path.join(
                        os.path.dirname(input_file),
                        basename_no_extension(input_file))
                    self.commands[chunk.id].add_input(
                        input_file, match='recursive')
                else:
                    self.commands[chunk.id].add_input(input_file)
            for output in chunk.output:
                self.commands[chunk.id].add_output(output)
            try:
                self.commands[chunk.id].add_namespace(
                    self.profile.programs[chunk.attr['namespace']])
            except KeyError:
                self.log.log.error(
                    'Failed to load a namespace for chunk %s '
                    'in snippet %s' % (chunk.id, chunk.snippet_name))
        for chunk in chunks:
            try:
                stdout_to = chunk.attr['stdout']
                self.commands[stdout_to].pipe_in(
                    self.commands[chunk.id], local_script=True)
            except KeyError:
                self.run_order.append(chunk.id)

    def run_chunks(self):
        for chunk_id in self.run_order:
            self.commands[chunk_id].run(local_script=True)
            self.commands[chunk_id].close()
