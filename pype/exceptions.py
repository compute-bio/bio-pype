

class PipelineError(Exception):

    '''Error executing the pipeline'''

    pass


class PipelineItemError(Exception):

    '''Error executing the PipelineItem'''

    pass


class SnippetError(Exception):

    '''Error Executing the Snippet'''

    pass


class ProfileError(Exception):

    '''Error Parsing The profile file'''

    pass


class CommandNamespaceError(Exception):

    '''Error Parsing The Command Namespace file'''

    pass


class EnvModulesError(Exception):

    '''Error loading Environment Modules'''

    pass

