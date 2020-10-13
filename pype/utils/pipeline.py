##
# cSpell:word pype, pydoc, deps

import os
import re
import yaml
import argparse
from pydoc import locate
from pype import __config__, __version__
from pype.misc import package_files, get_module_method, generate_uid
from pype.utils.arguments import compose_batch_description, \
    PipelineItemArguments

try:
    xrange = range
except NameError:
    pass

PYPE_SNIPPETS = __config__.PYPE_SNIPPETS
PYPE_PIPELINES = __config__.PYPE_PIPELINES
PYPE_QUEUES = __config__.PYPE_QUEUES
PIPELINES_API = __version__.PIPELINES_API


def get_visible_pipelines():
    visible_pipelines = list()
    pipelines = package_files(PYPE_PIPELINES, '.yaml')
    for pipeline in sorted(pipelines):
        pipe_name = os.path.basename(os.path.splitext(pipeline)[0])
        if pipe_name.startswith('__'):
            pass
        else:
            visible_pipelines.append(pipe_name)
    return visible_pipelines


def get_pipelines(subparsers, pipes):
    pipelines = package_files(PYPE_PIPELINES, '.yaml')
    for pipeline in sorted(pipelines):
        try:
            with open(pipeline, 'rb') as pipe:
                pipe_dict = yaml.safe_load(pipe)
                pipe_name = os.path.basename(os.path.splitext(pipeline)[0])
                if subparsers:
                    if pipe_name.startswith('__'):
                        subparsers.add_parser(
                            pipe_name, add_help=False)
                    else:
                        help_parser = pipe_dict['info']['description']
                        subparsers.add_parser(
                            pipe_name, help=help_parser, add_help=False)
                pipes[pipe_name] = Pipeline(pipeline, pipe_name)
        except AttributeError:
            pass
    return pipes


def cmp(a, b):
    return (a > b) - (a < b)


def compare_version(version1, version2):
    def normalize(v):
        return [int(x) for x in re.sub(r'(\.0+)*$', '', v).split('.')]
    return cmp(normalize(version1), normalize(version2))


def dump_arguments(item_arguments, pipeline_item=None):

    arguments = list()
    for argument in item_arguments.arguments:
        try:
            arguments += dump_arguments(argument.arguments)
        except AttributeError:
            arguments.append(argument)
        if pipeline_item is not None:
            try:
                for dep in pipeline_item.deps:
                    arguments += dump_arguments(dep.arguments, dep)
            except AttributeError:
                pass
    return arguments


class PipelineItem:

    def __init__(self, item):
        self.name = item['name']
        self.arguments = PipelineItemArguments()
        for argument in item['arguments']:
            try:
                arg_type = argument['type']
            except KeyError:
                arg_type = 'argv_arg'
            self.arguments.add_argument(argument, arg_type)

        self.type = item['type']
        self.jobs = []
        self.requirements = {}
        try:
            self.requirements = item['requirements']
        except KeyError:
            if self.type == 'snippet' or self.type == 'batch_snippet':
                requirements = get_module_method(
                    PYPE_SNIPPETS, self.name, 'requirements')
                if requirements is not {}:
                    # At least print the missing snippet to
                    # be fixed within issue #3
                    try:
                        self.requirements = requirements()
                    except TypeError:
                        raise TypeError(
                            'Could not find a snippet named '
                            '%s' % self.name)
        try:
            self.deps = [PipelineItem(x)
                         for x in item['dependencies']['items']]
        except KeyError:
            pass
        try:
            self.mute = item['mute']
            if self.mute is True:
                pass
            else:
                self.mute = False
        except KeyError:
            self.mute = False

    def run(self, argv, queue, profile, log, jobs):
        self.jobs = []
        item_run = None
        try:
            for dep in self.deps:
                res = dep.run(argv, queue, profile, log, jobs)
                if res:
                    self.jobs += res

        except AttributeError:
            pass
        self.jobs += jobs
        possible_types = ('snippet', 'pipeline',
                          'batch_snippet', 'batch_pipeline')
        if self.type in possible_types:
            if self.type == 'snippet':
                item_run = exec_snippet(self, argv, queue, profile, log)
            elif self.type == 'pipeline':
                item_run = exec_pipeline(self, argv, queue, profile, log)
            elif self.type == 'batch_snippet':
                item_run = batch_exec_unit(self, argv, queue, profile,
                                           log, exec_snippet_unit)
            elif self.type == 'batch_pipeline':
                item_run = batch_exec_unit(self, argv, queue, profile,
                                           log, exec_pipeline_unit)
            if self.mute is True:
                return self.jobs
            else:
                return item_run
        else:
            raise Exception('PipelineItem %s is not in the possible types %s' %
                            (self.type, possible_types))


class Pipeline:

    def __init__(self, path, name):
        self.__path__ = path
        self.__name__ = name
        self.__results__ = []
        with open(self.__path__, 'rb') as file:
            pipeline = yaml.safe_load(file)
            for key in pipeline:
                setattr(self, key, pipeline[key])

        self.pipelineitems = list()
        for x in self.items:
            self.pipelineitems.append(PipelineItem(x))
        try:
            api_version = self.info['api']
        except KeyError:
            raise Exception('Can\'t find the pipeline API '
                            'version for pipeline %s' % self.__name__)
        version_diff = compare_version(api_version, PIPELINES_API)
        if version_diff != 0:
            raise Exception(('%s pipeline API version - %s - differs from '
                            'the supported API version - %s -') % (
                                self.__name__, api_version, PIPELINES_API))

    def submit(self, parser, argv, queue, profile, log, jobs=[]):
        types_dict = {'s': 'str', 'i': 'int', 'f': 'float'}
        arg_tag_regex = re.compile(r'\%\(.+\)[s,i,f]$')
        log.log.info('Prepare argument parser for pipeline')
        parse_snippets = parser.add_parser(
            self.__name__, help=self.info['description'], add_help=False,
            formatter_class=argparse.RawTextHelpFormatter)
        log.log.info(
            'Retrieve all arguments required in the pipeline snippets')
        arguments = list()
        arguments_items = list()
        arguments_values = list()
        parser_batch = None
        parser_opt = None
        for item in self.pipelineitems:
            arguments_items += dump_arguments(item.arguments)
            try:
                for dep in item.deps:
                    arguments_items += dump_arguments(dep.arguments, dep)
            except AttributeError:
                pass
        for arg in arguments_items:
            if arg.value not in arguments_values:
                arguments_values.append(arg.value)
                arguments.append(arg)
        log.log.info(
            ('Use unique tags %s with specified '
             'type to the pipeline argument parser')
            % ', '.join([a.value for a in arguments]))
        parser_req = parse_snippets.add_argument_group(
            title='Required', description='Required pipeline arguments')
        try:
            batch_args = len(self.info['batches'].keys())
            if batch_args >= 1:
                parser_batch = parse_snippets.add_argument_group(
                    title='Batches', description=(
                        'Arguments requiring a batch file'))
        except KeyError:
            pass
        try:
            default_args = len(self.info['defaults'].keys())
            if default_args >= 1:
                parser_opt = parse_snippets.add_argument_group(
                    title='Optional', description=(
                        'Optional pipeline arguments'))
        except KeyError:
            pass
        store_false_args = list()
        for arg_obj in arguments:
            arg = arg_obj.value
            if re.match(arg_tag_regex, arg):
                arg_type = types_dict[arg[arg.find(')') + 1]]
                arg = arg[arg.find('%(') + 2:arg.find(')')]
                try:
                    description = '%s, type: %s' % (
                        self.info['arguments'][arg], arg_type)
                except KeyError:
                    description = '%s, type: %s' % (arg, arg_type)
                try:
                    default_val = self.info['defaults'][arg]
                    description = '%s. Default: %s' % (
                        description, default_val)
                except KeyError:
                    default_val = False
                try:
                    batch_description = self.info['batches'][arg]
                    description = compose_batch_description(
                        batch_description, description)
                except KeyError:
                    batch_description = False
                if arg_obj.action in ['store_true', 'store_false']:
                    print(arg_obj.action, arg)
                    if arg_obj.action == 'store_false':
                        print("QQQQ")
                        print(arg)
                        store_false_args.append(arg)
                    parser_req.add_argument(
                        '--%s' % arg, dest=arg, help=description,
                        action=arg_obj.action)
                elif default_val is False:
                    if batch_description is False:
                        parser_req.add_argument(
                            '--%s' % arg, dest=arg, help=description,
                            type=locate(arg_type), required=True)
                    else:
                        parser_batch.add_argument(
                            '--%s' % arg, dest=arg, help=description,
                            type=locate(arg_type), required=True)
                else:
                    parser_opt.add_argument(
                        '--%s' % arg, dest=arg, help=description,
                        type=locate(arg_type), default=default_val)
        log.log.info('Parse arguments %s' % ', '.join(argv))
        args = parse_snippets.parse_args(argv)
        args = vars(args)
        for arg in store_false_args:
            print("ZZZZ")
            print(arg)
            print("UUUU")
            args[arg] = not args[arg]
        log.log.info('Run all snippets with arguments %s' % args)
        for item in self.pipelineitems:
            self.__results__ += item.run(args, queue, profile, log, jobs)


def exec_snippet_unit(item, arg_dict, queue, profile, log):
    arg_str = []
    results = None

    if len(arg_dict) > 1:
        raise(Exception('More then one set of argument %ss' % arg_dict))
    arg_dict = arg_dict[0]
    for key in arg_dict:
        if isinstance(arg_dict[key], list):
            arg_dict[key] = ' '.join(arg_dict[key])

    for key in arg_dict:
        if arg_dict[key] is not False:
            arg_str.append(key)
            if arg_dict[key] is not True:
                arg_str.append(arg_dict[key])
    log.log.info('Snippet %s relevant item.arguments: %s' %
                 (item.name, arg_dict))
    try:
        results = get_module_method(
            PYPE_SNIPPETS, item.name, 'results')(arg_dict)
        results = results.values()
        completed = all([os.path.isfile(x) for x in results])
        log.log.info('Results file(s) for snippet %s: %s' %
                     (item.name, ', '.join(results)))
    except AttributeError:
        completed = False
    if completed:
        log.log.info(('Found results file(s) %s: '
                      'skipping execution of snippet %s')
                     % (', '.join(results), item.name))
        return([])
    else:
        log.log.info('Submit Snippet %s with queue : %s' %
                     (item.name, queue))
        queue_name = '%s_%s_%s' % (generate_uid(), item.name, queue)
        log.add_log(queue_name)
        queuelog = log.programs_logs[queue_name]
        log.log.info(('Add log information for snippets %s '
                      '(for results %s) to folder %s')
                     % (item.name, ', '.join(results), queuelog.__path__))
        queuelog.log.info(
            'Execute snippet %s with queue %s' % (item.name, queue))
        queue = get_module_method(PYPE_QUEUES, queue, 'submit')
        if len(item.jobs) > 0:
            log.log.info('Snippets %s on queue %s depends on jobs: %s' %
                         (item.name, queuelog.__name__,
                          ', '.join(map(str, item.jobs))))
        res_queue = queue(
            ' '.join(map(str, [item.name] + arg_str)), item.requirements,
            item.jobs, queuelog, profile)
        log.log.info('Snippets %s returned %s' % (item.name, res_queue))
        return [res_queue]


def exec_pipeline_unit(item, arg_dict, queue, profile, log):
    parser = argparse.ArgumentParser(prog='pype', description='exec_pipeline')
    subparsers = parser.add_subparsers(dest='modules')
    this_pipeline = get_pipelines(subparsers, {})[item.name]
    arg_str = []
    arg_str = []

    if len(arg_dict) > 1:
        raise(Exception('More then one set of argument %ss' % arg_dict))

    arg_dict = arg_dict[0]
    for key in arg_dict:
        if isinstance(arg_dict[key], list):
            arg_dict[key] = ' '.join(arg_dict[key])
    for key in arg_dict:
        arg_str.append(key)
        arg_str.append(arg_dict[key])
    log.log.info('Pipeline %s relevant item.arguments: %s' %
                 (item.name, arg_dict))
    this_pipeline.submit(subparsers, arg_str, queue, profile, log, item.jobs)
    return this_pipeline.__results__


def exec_snippet(item, argv, queue, profile, log):
    arg_dict = item.arguments.to_dict(argv)
    results = exec_snippet_unit(item, arg_dict, queue, profile, log)
    return(results)


def exec_pipeline(item, argv, queue, profile, log):
    arg_dict = item.arguments.to_dict(argv)
    results = exec_pipeline_unit(item, arg_dict, queue,
                                 profile, log)
    return results


def batch_exec_unit(item, argv, queue, profile, log, exec_unit):
    results = list()
    arg_dict = item.arguments.to_dict(argv)
    for tmp_argv in arg_dict:
        results += exec_unit(item, [tmp_argv], queue, profile, log)
    return(results)
