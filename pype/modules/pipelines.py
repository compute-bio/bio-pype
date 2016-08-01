import os
import yaml
from pydoc import locate
from pype import __config__
from pype.misc import package_files, get_module_method, get_modules_names, generate_uid
from pype.modules.profiles import get_profiles
from pype.logger import PypeLogger


PYPE_SNIPPETS = __config__.PYPE_SNIPPETS
PYPE_PIPELINES = __config__.PYPE_PIPELINES
PYPE_QUEUES = __config__.PYPE_QUEUES


def add_parser(subparsers, module_name):
    return subparsers.add_parser(module_name, help='List the available pipelines', add_help=False)


def pipelines_args(parser, subparsers, argv, profile):
    queues = get_modules_names(PYPE_QUEUES)
    lastparsers = parser.add_subparsers(dest='pipeline')
    parser.add_argument('--queue', dest='queue', action='store', choices=queues, default=queues[0],
                        help='Select the queuing system to run the pipeline')
    parser.add_argument('--log', dest='log', type=str, default=os.getcwd(),
                        help='Path used to write the pipeline logs. Default  working directory.')
    pipelines = get_pipelines({}, lastparsers)
    args, extra = parser.parse_known_args(argv)
    try:
        used_pipeline = args.pipeline
        if used_pipeline in pipelines.keys():
            profile = get_profiles({})[profile]
            log = PypeLogger('%s_%s' %
                             (generate_uid(), used_pipeline), args.log, profile)
            pipelines[used_pipeline].submit(
                lastparsers, extra, args.queue, profile.__name__, log)
            log.log.info('Pipeline %s terminated' % log.__name__)
        else:
            if args.snippet == None:
                return parser.print_help()
            else:
                return parser.parse_args(args)
    except IndexError:
        return parser.print_help()


def pipelines(parser, subparsers, module_name, argv, profile):
    args = pipelines_args(add_parser(
        subparsers, module_name), subparsers, argv, profile)


def get_pipelines(pipes, subparsers=None):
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


class Pipeline:

    def __init__(self, path, name):
        self.__path__ = path
        self.__name__ = name
        self.__results__ = None
        with open(self.__path__, 'rb') as file:
            pipeline = yaml.safe_load(file)
            for key in pipeline:
                setattr(self, key, pipeline[key])

    def submit(self, parser, argv, queue, profile, log):
        types_dict = {'s': 'str', 'i': 'int', 'f': 'float'}
        log.log.info('Prepare argument parser for pipeline')
        snippet_group = PipelineItem(self.snippet)
        parse_snippets = parser.add_parser(self.__name__, help=self.info[
                                           "description"], add_help=False)
        log.log.info(
            'Retrieve all arguments required in the pipeline snippets')
        arguments = snippet_group.all_argumets()
        unique_args = []
        unique_comp_args = []
        for argument in arguments:
            arg = argument.values()[0]
            if type(arg) is str:
                if arg not in unique_args:
                    unique_args.append(arg)
            else:
                if arg not in unique_comp_args:
                    unique_comp_args.append(arg)
        log.log.info(
            'Use unique tags %s with specified type to the pipeline argument parser' % ', '.join(unique_args))
        for arg in unique_args:
            arg_type = types_dict[arg[arg.find(")") + 1]]
            arg = arg[arg.find("%(") + 2:arg.find(")")]
            parse_snippets.add_argument('--%s' % arg, dest=arg, help='%s type: %s' % (
                arg, arg_type), type=locate(arg_type), required=True)
        log.log.info('Parse arguments %s' % ', '.join(argv))
        args = parse_snippets.parse_args(argv)
        for composite_arg in unique_comp_args:
            for key in composite_arg[2]:
                if composite_arg[2][key] in unique_args:
                    pass
                else:
                    raise AttributeError(
                        "Attribute %s contains tags not defined before" % composite_arg)
        args = vars(args)
        log.log.info('Run all snippets with arguments %s' % args)
        self.__results__ = snippet_group.run(args, queue, profile, log)


class PipelineItem:

    def __init__(self, snippet):
        self.name = snippet['name']
        self.arguments = snippet['arguments']
        self.jobs = []
        try:
            self.requirements = snippet['requirements']
        except KeyError:
            requirements = get_module_method(
                PYPE_SNIPPETS, self.name, 'requirements')
            if requirements:
                self.requirements = requirements()
            else:
                self.requirements = {}
        try:
            self.deps = map(PipelineItem, snippet['dependencies']['snippets'])
        except KeyError:
            try:
                self.parallel = map(PipelineItem, snippet['parallel']['snippets'])
                self.deps = [dep for deps in [
                    par.deps for par in self.parallel] for dep in deps]
            except KeyError:
                pass

    def all_argumets(self):
        arguments = self.arguments
        try:
            for parallel in self.parallel:
                arguments = arguments + parallel.all_argumets()
        except AttributeError:
            pass
        try:
            for dep in self.deps:
                arguments = arguments + dep.all_argumets()
        except AttributeError:
            pass
        return arguments

    def run(self, argv, queue, profile, log):
        log.log.info('Snippet %s submitted arguments: %s' % (self.name, argv))
        try:
            for parallel in self.parallel:
                self.jobs = parallel.jobs
                parallel.run(argv, queue, profile, log)
        except AttributeError:
            try:
                for deps in self.deps:
                    res = deps.run(argv, queue, profile, log)
                    if res:
                        self.jobs.append(res)
            except AttributeError:
                pass
        arg_str = []
        arg_dict = {}
        for argument in self.arguments:
            key = argument.keys()[0]
            try:
                value = argument[key] % argv
            except TypeError:
                snippet, res_key, res_arguments = argument[key]
                for res_arg_key in res_arguments:
                    res_arguments[res_arg_key] = res_arguments[
                        res_arg_key] % argv
                value = get_module_method(
                    PYPE_SNIPPETS, snippet, 'results')(res_arguments)[res_key]
            arg_dict[key] = value
            arg_str.append(key)
            arg_str.append(value)
        log.log.info('Snippet %s relevant arguments: %s' %
                     (self.name, arg_dict))
        try:
            results = get_module_method(
                PYPE_SNIPPETS, self.name, 'results')(arg_dict)
            results = results.values()
            completed = sum(map(os.path.isfile, results)) == len(results)
            log.log.info('Results file(s) for snippet %s: %s' %
                         (self.name, ', '.join(results)))
        # except AttributeError:
        except AttributeError:
            completed = False
        if completed:
            log.log.info('Found results file(s) %s: skipping execution of snippet %s' % (
                ', '.join(results), self.name))
            pass
        else:
            log.log.info('Submit Snippet %s with queue : %s' %
                         (self.name, queue))
            print(completed)
            print(results)
            queue_name = '%s_%s_%s' % (generate_uid(), self.name, queue)
            log.add_log(queue_name)
            queuelog = log.programs_logs[queue_name]
            log.log.info('Add log information for snippets %s (for results %s) to folder %s' % (
                self.name, ', '.join(results), queuelog.__path__))
            queuelog.log.info(
                'Execute snippet %s with queue %s' % (self.name, queue))
            queue = get_module_method(PYPE_QUEUES, queue, 'submit')
            if len(self.jobs) > 0:
                log.log.info('Snippets %s on queue %s depends on jobs: %s' %
                             (self.name, queuelog.__name__, ', '.join(self.jobs)))
            res_queue = queue(
                ' '.join(map(str, [self.name] + arg_str)), self.requirements, self.jobs, queuelog, profile)
            log.log.info('Snippets %s returned %s' % (self.name, res_queue))
            return(res_queue)
