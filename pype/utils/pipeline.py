import os
import yaml
import argparse
from pydoc import locate
from pype import __config__
from pype.misc import package_files, get_module_method, generate_uid

PYPE_SNIPPETS = __config__.PYPE_SNIPPETS
PYPE_PIPELINES = __config__.PYPE_PIPELINES
PYPE_QUEUES = __config__.PYPE_QUEUES


def get_pipelines(subparsers, pipes):
    pipelines = package_files(PYPE_PIPELINES, '.yaml')
    for pipeline in pipelines:
        try:
            with open(pipeline, 'rb') as pipe:
                pipe_dict = yaml.load(pipe)
                pipe_name = os.path.basename(os.path.splitext(pipeline)[0])
                if subparsers:
                    subparsers.add_parser(pipe_name, help=pipe_dict['info'][
                                          'description'], add_help=False)
                pipes[pipe_name] = Pipeline(pipeline, pipe_name)
        except AttributeError:
            pass
    return pipes


class PipelineItem:

    def __init__(self, item):
        self.name = item['name']
        self.arguments = item['arguments']
        self.type = item['type']
        self.jobs = []
        self.requirements = {}
        try:
            self.requirements = item['requirements']
        except KeyError:
            if self.type == 'snippets' or self.type == 'batch_snippets':
                requirements = get_module_method(
                    PYPE_SNIPPETS, self.name, 'requirements')
                if requirements is not {}:
                    self.requirements = requirements()
        try:
            self.deps = [PipelineItem(x)
                         for x in item['dependencies']['items']]
        except KeyError:
            pass

    def all_args(self):
        arguments = list(self.arguments.values())
        try:
            for dep in self.deps:
                arguments = arguments + dep.all_args()
        except AttributeError:
            pass
        args = list()
        for arg in arguments:
            if arg not in args:
                args.append(arg)
        return args

    def run(self, argv, queue, profile, log, jobs):
        self.jobs = []
        try:
            for deps in self.deps:
                res = deps.run(argv, queue, profile, log, jobs)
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
                item_run = exec_batch_snippet(self, argv, queue, profile, log)
            return item_run  # '%s_%s' % (self.type, self.name)
        else:
            raise Exception('Type %s is not in the possible types %s' %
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
        self.pipelineitems = [PipelineItem(x) for x in self.items]

    def submit(self, parser, argv, queue, profile, log, jobs=[]):
        types_dict = {'s': 'str', 'i': 'int', 'f': 'float'}
        log.log.info('Prepare argument parser for pipeline')
        parse_snippets = parser.add_parser(self.__name__, help=self.info[
                                           "description"], add_help=False)
        log.log.info(
            'Retrieve all arguments required in the pipeline snippets')
        arguments = list()
        composite_args = list()
        for item in self.pipelineitems:
            arguments_item = item.all_args()
            for arg in arguments_item:
                if type(arg) is str:
                    if arg not in arguments:
                        arguments.append(arg)
                elif type(arg) is list:
                    if arg not in composite_args:
                        composite_args.append(arg)
                else:
                    raise Exception(
                        'Unexpected type %s for argument %s' % (type(arg), arg))
        for arg in composite_args:
            '''
            Arguments tags for composite arguments are located in a dictionary at index 2 of the list
            [snippet_name, key_of_snippet_results, {arg1:{tag1}, artg2:{tag2}}]
            '''
            for sub_arg in arg[2].values():
                if sub_arg not in arguments:
                    raise AttributeError(
                        'Composite attribute %s contains undefined tags' % arg)
        log.log.info(
            'Use unique tags %s with specified type to the pipeline argument parser' % ', '.join(arguments))
        for arg in arguments:
            arg_type = types_dict[arg[arg.find(")") + 1]]
            arg = arg[arg.find("%(") + 2:arg.find(")")]
            parse_snippets.add_argument('--%s' % arg, dest=arg, help='%s type: %s' % (
                arg, arg_type), type=locate(arg_type), required=True)
        log.log.info('Parse arguments %s' % ', '.join(argv))
        args = parse_snippets.parse_args(argv)
        args = vars(args)
        log.log.info('Run all snippets with arguments %s' % args)
        for item in self.pipelineitems:
            self.__results__ += item.run(args, queue, profile, log, jobs)


def exec_batch_snippet(item, argv, queue, profile, log):
    arg_dict = {}
    results = []
    arg_batch = item.arguments['--input_batch']
    arg_batch = arg_batch[arg_batch.find("%(") + 2:arg_batch.find(")")]
    with open(argv[arg_batch], 'rw') as input_list:
        argument_keys = next(input_list).strip().split('\t')
        for line in input_list:
            line = line.rstrip()
            if line:
                tmp_argv = {}
                line = line.strip().split('\t')
                for index in range(len(argument_keys)):
                    tmp_argv[argument_keys[index]] = line[index]
                results += exec_snippet_small(item, tmp_argv, queue, profile, log)
    return(results)


def exec_snippet_small(item, arg_dict, queue, profile, log):
    arg_str = []
    for key in arg_dict:
        arg_str.append(key)
        arg_str.append(arg_dict[key])
    log.log.info('Snippet %s relevant item.arguments: %s' %
                 (item.name, arg_dict))
    try:
        results = get_module_method(
            PYPE_SNIPPETS, item.name, 'results')(arg_dict)
        results = results.values()
        completed = sum([os.path.isfile(x) for x in results]) == len(results)
        log.log.info('Results file(s) for snippet %s: %s' %
                     (item.name, ', '.join(results)))
    except AttributeError:
        completed = False
    if completed:
        log.log.info('Found results file(s) %s: skipping execution of snippet %s' % (
            ', '.join(results), item.name))
        return([])
    else:
        log.log.info('Submit Snippet %s with queue : %s' %
                     (item.name, queue))
        queue_name = '%s_%s_%s' % (generate_uid(), item.name, queue)
        log.add_log(queue_name)
        queuelog = log.programs_logs[queue_name]
        log.log.info('Add log information for snippets %s (for results %s) to folder %s' % (
            item.name, ', '.join(results), queuelog.__path__))
        queuelog.log.info(
            'Execute snippet %s with queue %s' % (item.name, queue))
        queue = get_module_method(PYPE_QUEUES, queue, 'submit')
        if len(item.jobs) > 0:
            log.log.info('Snippets %s on queue %s depends on jobs: %s' %
                         (item.name, queuelog.__name__, ', '.join(map(str, item.jobs))))
        res_queue = queue(
            ' '.join(map(str, [item.name] + arg_str)), item.requirements, item.jobs, queuelog, profile)
        log.log.info('Snippets %s returned %s' % (item.name, res_queue))
        return [res_queue]


def exec_snippet(item, argv, queue, profile, log):
    arg_str = []
    arg_dict = {}
    for key in item.arguments:
        try:
            value = item.arguments[key] % argv
        except TypeError:
            '''
            Composite arguments, WARNING this format might change
            '''
            snippet, res_key, res_arguments = item.arguments[key]
            if res_arguments.keys()[0] == '--input_batch':
                value = ''
                input_batch = res_arguments['--input_batch'] % argv
                with open(input_batch, 'rt') as input_list:
                    argument_keys = next(input_list).strip().split('\t')
                    for line in input_list:
                        line = line.rstrip()
                        if line:
                            tmp_argv = {}
                            line = line.strip().split('\t')
                            for index in range(len(argument_keys)):
                                tmp_argv[argument_keys[index]] = line[index]
                            value = '%s %s' % (value, get_module_method(PYPE_SNIPPETS, snippet, 'results')(tmp_argv)[res_key])
            else:
                for res_arg_key in res_arguments:
                    res_arguments[res_arg_key] = res_arguments[
                        res_arg_key] % argv
                value = get_module_method(
                    PYPE_SNIPPETS, snippet, 'results')(res_arguments)[res_key]
        arg_dict[key] = value
        arg_str.append(key)
        arg_str.append(value)
    log.log.info('Snippet %s relevant item.arguments: %s' %
                 (item.name, arg_dict))
    try:
        results = get_module_method(
            PYPE_SNIPPETS, item.name, 'results')(arg_dict)
        results = results.values()
        completed = sum([os.path.isfile(x) for x in results]) == len(results)
        log.log.info('Results file(s) for snippet %s: %s' %
                     (item.name, ', '.join(results)))
    except AttributeError:
        completed = False
    if completed:
        log.log.info('Found results file(s) %s: skipping execution of snippet %s' % (
            ', '.join(results), item.name))
        return([])
    else:
        log.log.info('Submit Snippet %s with queue : %s' %
                     (item.name, queue))
        queue_name = '%s_%s_%s' % (generate_uid(), item.name, queue)
        log.add_log(queue_name)
        queuelog = log.programs_logs[queue_name]
        log.log.info('Add log information for snippets %s (for results %s) to folder %s' % (
            item.name, ', '.join(results), queuelog.__path__))
        queuelog.log.info(
            'Execute snippet %s with queue %s' % (item.name, queue))
        queue = get_module_method(PYPE_QUEUES, queue, 'submit')
        if len(item.jobs) > 0:
            log.log.info('Snippets %s on queue %s depends on jobs: %s' %
                         (item.name, queuelog.__name__, ', '.join(map(str, item.jobs))))
        res_queue = queue(
            ' '.join(map(str, [item.name] + arg_str)), item.requirements, item.jobs, queuelog, profile)
        log.log.info('Snippets %s returned %s' % (item.name, res_queue))
        return [res_queue]


def exec_pipeline(item, argv, queue, profile, log):
    parser = argparse.ArgumentParser(prog='pype', description='exec_pipeline')
    subparsers = parser.add_subparsers(dest='modules')
    this_pipeline = get_pipelines(subparsers, {})[item.name]
    arg_str = []
    arg_dict = {}
    for key in item.arguments:
        try:
            value = item.arguments[key] % argv
        except TypeError:
            '''
            Composite arguments, WARNING this format might change
            '''
            snippet, res_key, res_arguments = item.arguments[key]
            for res_arg_key in res_arguments:
                res_arguments[res_arg_key] = res_arguments[
                    res_arg_key] % argv
            value = get_module_method(
                PYPE_SNIPPETS, snippet, 'results')(res_arguments)[res_key]
        arg_dict[key] = value
        arg_str.append(key)
        arg_str.append(value)
    log.log.info('Snippet %s relevant item.arguments: %s' %
                 (item.name, arg_dict))
    this_pipeline.submit(subparsers, arg_str, queue, profile, log, item.jobs)
    return this_pipeline.__results__
