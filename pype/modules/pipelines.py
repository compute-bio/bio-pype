import os
import yaml
from pydoc import locate
from pype import __config__
from pype.misc import package_files, get_module_method, get_modules_names, generate_uid
from pype.modules.profiles import get_profiles
from pype.modules.utils.pipelineitem import PipelineItem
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
        self.pipelineitems = map(PipelineItem, self.items)

    def submit(self, parser, argv, queue, profile, log):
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
            print arg
            arg_type = types_dict[arg[arg.find(")") + 1]]
            arg = arg[arg.find("%(") + 2:arg.find(")")]
            parse_snippets.add_argument('--%s' % arg, dest=arg, help='%s type: %s' % (
                arg, arg_type), type=locate(arg_type), required=True)
        log.log.info('Parse arguments %s' % ', '.join(argv))
        args = parse_snippets.parse_args(argv)
        args = vars(args)
        log.log.info('Run all snippets with arguments %s' % args)
        for item in self.pipelineitems:
            if self.__results__ is not None:
                self.__results__ = self.__results__ + \
                    item.run(args, queue, profile, log)
            else:
                self.__results__ = item.run(
                    args, queue, profile, log)
