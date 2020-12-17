

class PipelineError(Exception):
    '''Error executing the pipeline'''


class PipelineItemError(Exception):
    '''Error executing the PipelineItem'''


class SnippetError(Exception):
    '''Error Executing the Snippet'''


class ProfileError(Exception):
    '''Error Parsing The profile file'''


class CommandNamespaceError(Exception):
    '''Error Parsing The Command Namespace file'''


class EnvModulesError(Exception):
    def __init__(self, message):
        self.message = message

    def __str__(self):
        return repr(self.message)
