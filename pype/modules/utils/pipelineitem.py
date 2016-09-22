import os
from pype import __config__
from pype.misc import get_module_method
from pype.modules.utils.exec_item import exec_snippet, exec_pipeline


PYPE_SNIPPETS = __config__.PYPE_SNIPPETS
PYPE_QUEUES = __config__.PYPE_QUEUES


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
            if self.type == 'snippets':
                requirements = get_module_method(
                    PYPE_SNIPPETS, self.name, 'requirements')
                if requirements is not {}:
                    self.requirements = requirements()
        try:
            self.deps = map(PipelineItem, item['dependencies']['items'])
        except KeyError:
            pass

    def all_args(self):
        arguments = self.arguments.values()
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

    def run(self, argv, queue, profile, log):
        self.jobs = []
        try:
            for deps in self.deps:
                res = deps.run(argv, queue, profile, log)
                if res:
                    self.jobs.append(res)
        except AttributeError:
            pass
        possible_types = ('snippet', 'pipeline',
                          'batch_snippet', 'batch_pipeline')
        if self.type in possible_types:
            print(self.type, self.name, self.jobs)
            if self.type == 'snippet':
                item_run = exec_snippet(self, argv, queue, profile, log)
            elif self.type == 'pipeline':
                item_run = exec_pipeline(self, argv, queue, profile, log)
            return item_run  # '%s_%s' % (self.type, self.name)
        else:
            raise Exception('Type %s is not in the possible types %s' %
                            (self.type, possible_types))
