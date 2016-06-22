import os


def get_module_cmd():
    try:
        modules_home = os.environ.get('MODULESHOME')
        if modules_home:
            modules_path = os.path.join(modules_home, 'init/python.py')
            if os.path.exists(modules_path):
                modules = {}
                execfile(modules_path, modules)
                try:
                    return modules['module']
                except KeyError as e:
                    raise EnvModulesError(e)
            else:
                raise EnvModulesError("No python script %s" % modules_path)
        else:
            raise EnvModulesError(
                "No MODULESHOME variable found in the environment")
    except EnvModulesError as e:
        raise


class EnvModulesError(Exception):

    def __init__(self, message):
        self.message = message

    def __str__(self):
        return repr(self.message)
