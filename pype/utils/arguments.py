
##
# cSpell:word pype, xopen

from pype import __config__
from pype.misc import xopen, get_module_method

PYPE_SNIPPETS = __config__.PYPE_SNIPPETS


def batch_arguments(batch_info, keys_dict={}):
    if type(batch_info) is str:
        with xopen(batch_info, 'rt') as input_list:
            argument_keys = next(input_list).strip().split('\t')
            for key in keys_dict:
                if key in argument_keys:
                    pos_k = argument_keys.index(key)
                    argument_keys[pos_k] = keys_dict[key]
            for line in input_list:
                line = line.rstrip()
                if line:
                    tmp_argv = {}
                    line = line.strip().split('\t')
                    for index in range(len(argument_keys)):
                        tmp_argv[argument_keys[index]] = line[index]
                    yield tmp_argv
    elif type(batch_info) is list:
        for args in batch_info:
            yield args


def is_composite_argument(argument):
    try:
        snippet = argument['snippet_name']
        res_key = argument['result_key']
        res_arguments = argument['result_arguments']
        if type(snippet) is str and type(res_key) is str \
                and type(res_arguments) is dict:
            return True
        else:
            return False
    except KeyError:
        return False
    except TypeError:
        return False


def composite_argument(argument, argv):
    snippet = argument['snippet_name']
    res_key = argument['result_key']
    res_arguments = argument['result_arguments']
    try:
        keys_dict = argument['args_synonyms']
    except KeyError:
        keys_dict = {}
    res_args_tmp = {}
    for res_arg_key in res_arguments:
        if is_composite_argument(res_arguments[res_arg_key]):
            res_arguments[res_arg_key] = composite_argument(
                res_arguments[res_arg_key], argv)
        if res_arg_key != '--input_batch':
            res_args_tmp[res_arg_key] = res_arguments[
                res_arg_key] % argv
    if '--input_batch' in res_arguments.keys():
        values = []
        input_batch = res_arguments['--input_batch']
        if type(input_batch) is str:
            input_batch = input_batch % argv
        elif type(input_batch) is list:
            pass
        for tmp_argv in batch_arguments(input_batch, keys_dict):
            tmp_argv.update(res_args_tmp)
            values.append(get_module_method(
                PYPE_SNIPPETS, snippet,
                'results')(tmp_argv)[res_key])
        value = ' '.join(map(str, values))
    else:
        value = get_module_method(
            PYPE_SNIPPETS, snippet, 'results')(res_args_tmp)[res_key]
    return(value)


def compose_batch_description(batch_descritpion, str_description):
    columns_names = batch_descritpion['required']
    try:
        optional_columns_names = batch_descritpion['optional']
    except KeyError:
        optional_columns_names = None
    snippet = batch_descritpion['snippet']
    if optional_columns_names:
        description = (
            'A tab separated text file that needs to have %i column '
            'headers:\n  %s\nAnd optionally the column headers:\n  %s\n'
            'Each row in the batch file will be independently \nrun '
            'by the ''snippet %s') % (
                len(columns_names), '\n  '.join(columns_names),
                '\n '.join(optional_columns_names), snippet
            )
    else:
        description = (
            'A tab separated text file that needs to have %i column '
            'headers:\n  %s\nEach row in the batch file will be '
            'independently \nrun by the ''snippet %s') % (
                len(columns_names), '\n  '.join(columns_names), snippet
            )
    description = ('%s\nFor more details on the batch file column names '
                   'see the help message at:\n    pype snippets %s\n'
                   'Where each argument corresponds to a column in the '
                   'batch file' % (description, snippet))
    return '%s\n%s' % (str_description, description)


class PipelineItemArguments:
    '''
    Lists for ArgumentValue, with some method to parse and
    append or not if an argument was already added
    '''

    def __init__(self):
        self.arguments = list()

    def add_argument(self, argument, argument_type):
        self.arguments.append(
            self.__add_argument_by_type__(argument_type)(
                argument))

    def __add_argument_by_type__(self, argument_type):
        arg_type_fn_dict = {
            'composite_arg': CompositeArgument,
            'batch_list_arg': BatchArgument,
            'batch_file_arg': BatchArgument,
            'constant_arg': str,
            'argv_arg': Argument}
        try:
            return arg_type_fn_dict[argument_type]
        except KeyError:
            raise Exception(
                'Wrong argument type %s' % argument_type)

    def to_dict(self, args_dict=None):
        res_args = dict()
        batch_argv = list()
        for argument in self.arguments:
            arg_argv = argument.to_argv(args_dict)
            if not argument.type.startswith('batch_'): 
                if arg_argv[0] in res_args:
                    arg_val = res_args[arg_argv[0]]
                    if type(arg_val) == 'list':
                        res_args[arg_argv[0]] = arg_val + [arg_argv[1]]
                    else:
                        res_args[arg_argv[0]] = [arg_val, arg_argv[1]]
                else:
                    res_args[arg_argv[0]] = arg_argv[1]
            else:
                batch_argv = arg_argv
        if len(batch_argv) > 0:
            res_args_batch = list()
            for item in batch_argv:
                temp_item = item.copy()
                temp_item.update(res_args)
                res_args_batch.append(temp_item)
            res_args = res_args_batch
        else:
            res_args = [res_args]

        return(res_args)


class Argument:
    def __init__(self, argument):
        self.argument = argument
        self.type = 'argv_arg'
        self.value = argument['pipeline_arg']
        self.key = argument['prefix']

    def values(self):
        return [self.value]

    def to_argv(self, args_dict=None):

        if args_dict is None:
            return [self.key, self.value]
        else:
            return [self.key, self.value % args_dict]


class CompositeArgument(Argument):
    '''
    A CompositeArgument retrieve the results from the results method
    of the specified snippet. It will not appear listed in the
    arguments help message so it's value is None.
    In itself it contains a PipelineItemArguments object, defining the
    argument to pass to the results methos of the snippets
    '''

    def __init__(self, argument):
        super().__init__(argument)
        self.arguments = PipelineItemArguments()
        for argument in self.argument['pipeline_arg']['result_arguments']:
            try:
                arg_type = argument['type']
            except KeyError:
                arg_type = 'argv_arg'
            arg_main = {
                key: argument[key] for key in [
                    'prefix', 'pipeline_arg']}
            self.arguments.add_argument(arg_main, arg_type)
        self.type = 'composite_arg'
        self.value = None

    def to_argv(self, args_dict=None):
        snippet = self.argument['pipeline_arg']['snippet_name']
        res_key = self.argument['pipeline_arg']['result_key']
        try:
            keys_dict = self.argument['pipeline_arg']['args_synonyms']
        except KeyError:
            keys_dict = dict()
        if args_dict is None:
            value = self.value
        else:
            res_args = self.arguments.to_dict(args_dict)
            value = list()
            for res_arg in res_args:
                value.append(get_module_method(
                    PYPE_SNIPPETS, snippet, 'results')(res_arg)[res_key])
        return(self.key, value)

    def values(self):
        return [a.value for a in self.arguments.arguments]


class BatchArgument(Argument):
    '''
    BatchArgument read the arguments from a file and return the list of
    arguments.
    It is required for the execution of a batch snippet or batch pipeline.
    '''
    def __init__(self, argument):
        super().__init__(argument)
        self.type = 'batch_file_arg'

    def to_argv(self, args_dict=None, keys_dict={}):
        if args_dict is None:
            value = self.value
        else:
            batch_file = self.value % args_dict
            batch_values = list()
            with xopen(batch_file, 'rt') as input_list:
                argument_keys = next(input_list).strip().split('\t')
                for key in keys_dict:
                    if key in argument_keys:
                        pos_k = argument_keys.index(key)
                        argument_keys[pos_k] = keys_dict[key]
                for line in input_list:
                    line_args = dict()
                    line = line.strip().split('\t')
                    for index in range(len(argument_keys)):
                        line_args[argument_keys[index]] = line[index]
                    batch_values.append(line_args)
        return(batch_values)

def batch_arguments(batch_info, keys_dict={}):
    if type(batch_info) is str:
        with xopen(batch_info, 'rt') as input_list:
            argument_keys = next(input_list).strip().split('\t')
            for key in keys_dict:
                if key in argument_keys:
                    pos_k = argument_keys.index(key)
                    argument_keys[pos_k] = keys_dict[key]
            for line in input_list:
                line = line.rstrip()
                if line:
                    tmp_argv = {}
                    line = line.strip().split('\t')
                    for index in range(len(argument_keys)):
                        tmp_argv[argument_keys[index]] = line[index]
                    yield tmp_argv
    elif type(batch_info) is list:
        for args in batch_info:
            yield args