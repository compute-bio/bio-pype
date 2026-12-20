from pype.utils.queues import register  # noqa: F401 — queue module entry point


def execute(log):
    print(log.__path__)
