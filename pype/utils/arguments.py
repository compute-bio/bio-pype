

def batch_arguments(batch_file):
    argument_keys = next(batch_file).strip().split('\t')
    for line in batch_file:
        line = line.rstrip()
        if line:
            tmp_argv = {}
            line = line.strip().split('\t')
            for index in range(len(argument_keys)):
                tmp_argv[argument_keys[index]] = line[index]
            yield tmp_argv
