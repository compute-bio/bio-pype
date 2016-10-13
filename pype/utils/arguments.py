from pype import __config__
from pype.misc import get_module_method

PYPE_SNIPPETS = __config__.PYPE_SNIPPETS


def batch_arguments(batch_file):
    with open(batch_file, 'rt') as input_list:
        argument_keys = next(input_list).strip().split('\t')
        for line in input_list:
            line = line.rstrip()
            if line:
                tmp_argv = {}
                line = line.strip().split('\t')
                for index in range(len(argument_keys)):
                    tmp_argv[argument_keys[index]] = line[index]
                yield tmp_argv


def composite_argument(argument, argv):
    snippet, res_key, res_arguments = argument
    if '--input_batch' in res_arguments.keys():
        values = []
        input_batch = res_arguments['--input_batch'] % argv
        for tmp_argv in batch_arguments(input_batch):
            values.append(get_module_method(
                PYPE_SNIPPETS, snippet,
                'results')(tmp_argv)[res_key])
        value = ' '.join(map(str, values))
    else:
        for res_arg_key in res_arguments:
            res_arguments[res_arg_key] = res_arguments[
                res_arg_key] % argv
        value = get_module_method(
            PYPE_SNIPPETS, snippet, 'results')(res_arguments)[res_key]
    return(value)
