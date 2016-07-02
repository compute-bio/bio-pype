from pype import __config__
from pype.misc import package_files
import os
import yaml
import argparse

PYPE_PIPELINES = __config__.PYPE_PIPELINES


def add_parser(subparsers, module_name):
    return subparsers.add_parser(module_name, help='List the available pipelines', add_help=False)


def pipelines_args(parser, subparsers, argv):
    lastparsers = parser.add_subparsers(dest='pipeline')
    pipelines = get_pipelines({}, lastparsers)
    args, extra = parser.parse_known_args(argv)
    try:
        used_pipeline = args.pipeline
        if used_pipeline in pipelines.keys():
            pipelines[used_pipeline].execute()
        else:
            if args.snippet == None:
                return parser.print_help()
            else:
                return parser.parse_args(args)
    except IndexError:
        return parser.print_help()


def pipelines(parser, subparsers, module_name, argv, pipelines):
    args = pipelines_args(add_parser(
        subparsers, module_name), subparsers, argv)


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
                pipes[pipe_name] = pipelineFile(pipeline, pipe_name)
        except AttributeError:
            pass
    return pipes


class pipelineFile:

    def __init__(self, path, name):
        self.__path__ = path
        self.__name__ = name
        with open(self.__path__, 'rb') as file:
            pipeline = yaml.safe_load(file)
            for key in pipeline:
                setattr(self, key, pipeline[key])

    def execute(self):
        snippet_group = Snippet(self.snippet)
        print("Name       : %s" % self.__name__)
        print("Date       : %s" % self.info["date"])
        arguments = snippet_group.all_argumets()
        unique_args = []
        for argument in arguments:
            arg = argument.values()[0]
            if arg not in unique_args:
                unique_args.append(arg[arg.find("%(")+2:arg.find(")")])
        pipeline_parser =  argparse.ArgumentParser(description=self.info["description"], add_help=False)
        #print(unique_args)
        for arg in unique_args:
           pipeline_parser.add_argument(arg)        
        args = pipeline_parser.parse_args()


class Snippet:
    '''
    This class generates a nested series of objects of class Snippets, which
    confusingly it is a pipeline: so we don't have a Pipeline class per-se. 
    '''

    def __init__(self, snippet):
        self.name = snippet['name']
        self.arguments = snippet['arguments']
        try:
            self.deps = map(Snippet, snippet['dependencies']['snippets'])
        except KeyError:
            pass
    def all_argumets(self):
        arguments = self.arguments
        try:
            for dep in self.deps:
                arguments =  arguments + dep.all_argumets()
        except AttributeError:
            pass
        return arguments
