from pype import __config__
from pype.misc import get_module_method, generate_uid

PYPE_SNIPPETS = __config__.PYPE_SNIPPETS
PYPE_QUEUES = __config__.PYPE_QUEUES

# def exec_snippet(item, argv, queue, profile, log):
#    return  ('run_pipeline', item.type, item.name)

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
        completed = sum(map(os.path.isfile, results)) == len(results)
        log.log.info('Results file(s) for snippet %s: %s' %
                     (item.name, ', '.join(results)))
    except AttributeError:
        completed = False
    if completed:
        log.log.info('Found results file(s) %s: skipping execution of snippet %s' % (
            ', '.join(results), item.name))
        pass
    else:
        log.log.info('Submit Snippet %s with queue : %s' %
                     (item.name, queue))
        print(completed)
        print(results)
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
                         (item.name, queuelog.__name__, ', '.join(item.jobs)))
        res_queue = queue(
            ' '.join(map(str, [item.name] + arg_str)), item.requirements, item.jobs, queuelog, profile)
        log.log.info('Snippets %s returned %s' % (item.name, res_queue))
        return(res_queue)
    return ('run_snippet', item.type, item.name)


def exec_pipeline(item, argv, queue, profile, log):
    return ('run_pipeline', item.type, item.name)
