import unittest
import os
from pype.logger import PypeLogger
from pype.misc import generate_uid
from pype.modules import profiles


class TestLogger(unittest.TestCase):

    def test_PypeLogger(self):
        profile = profs = profiles.get_profiles({})
        log_name = generate_uid()
        test = PypeLogger(log_name, 'test/data/tmp/', profile['test'])
        test.log.info('Info 1 for main log!')
        test.log.info('Info 2 for main log!')
        self.assertEqual(test.programs_logs.keys(), [])
        prog_x = generate_uid()
        test.add_log(prog_x)
        self.assertEqual(test.programs_logs.keys()[0], prog_x)
        test.programs_logs[prog_x].info('Info 1 for %s log!' % prog_x)
        n = 0
        # with open(os.path.join(test.__path__, 'pype_%s.log' % log_name), 'rt') as log_main:
        #    for line in log_main:
        #        n +=1
        #self.assertEqual(n, 1)

        with open(os.path.join(test.__path__, prog_x, '%s.log' % prog_x), 'rt') as log_x:
            for line in log_x:
                n += 1
        self.assertEqual(n, 1)


if __name__ == '__main__':
    unittest.main()
