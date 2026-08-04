import datetime
import os

from pype.utils.queues import SnippetRuntime


def register(command, snippet_name, requirements, dependencies, log, profile):
    runtime = SnippetRuntime(command, log, profile)
    runtime.get_runtime(requirements, dependencies)
    queue_dependencies = runtime.queue_depends()
    stdout = os.path.join(log.__path__, "stdout")
    stderr = os.path.join(log.__path__, "stderr")
    stdout_pbs = os.path.join(log.__path__, "stdout.pbs")
    stderr_pbs = os.path.join(log.__path__, "stderr.pbs")

    now = datetime.datetime.now()
    now_plus_10 = now + datetime.timedelta(minutes=10)
    startime_str = now_plus_10.strftime("%H%M.%S")

    log.log.info("Execution qsub into working directory %s" % os.getcwd())
    log.log.info("Redirect stdin/stderr to folder %s" % log.__path__)
    command = """#!/bin/bash
    exec 1>%s
    exec 2>%s
    exec %s""" % (stdout, stderr, runtime.command)
    log.log.info("Retrive custom group environment variable")
    largs = []

    if len(queue_dependencies) > 0:
        cmd_dependencies = ["afterok:%s" % dep for dep in queue_dependencies]
        depend = ["-W", "depend=%s" % ",".join(cmd_dependencies)]
        largs += depend
    if "time" in requirements.keys():
        time = ["-l", "walltime=%s" % requirements["time"]]
        largs += time
    if "mem" in requirements.keys():
        mem = ["-l", "mem=%s" % requirements["mem"]]
        largs += mem
    if "type" in requirements.keys():
        if requirements["type"] == "exclusive":
            exclusive = ["-l", "naccesspolicy=singlejob"]
            largs += exclusive
    if "ncpu" in requirements.keys():
        try:
            nodes = int(requirements["nodes"])
        except KeyError:
            nodes = 1
        cpus = ["-l", "nodes=%i:ppn=%i" % (nodes, int(requirements["ncpu"]))]
        largs += cpus
    qsub_group = os.environ.get("PYPE_QUEUE_GROUP")
    if qsub_group:
        log.log.info("Custom qsub group set to %s" % qsub_group)
        largs += ["-W", "group_list=%s" % qsub_group, "-A", qsub_group]
    else:
        log.log.info("Custom qsub group not set")
    echo = "echo '%s'" % command
    qsub = [
        "qsub",
        "-V",
        "-o",
        stdout_pbs,
        "-e",
        stderr_pbs,
        "-d",
        os.getcwd(),
        "-a",
        startime_str,
        "-N",
        snippet_name,
    ] + largs
    runtime.add_queue_commands([echo, " ".join(qsub)])
    runtime.submit_queue(5)
    runtime.commit_runtime()
    return runtime.run_id


def execute(log):
    log.log.info("Done")
