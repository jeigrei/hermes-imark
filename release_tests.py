"""Run the complete release suite with isolated state and mandatory host coverage."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest

REAL_SAFETY_TEST = 'test_plugin_api.PluginApiTests.test_local_images_with_real_agent_file_safety'


class ReleaseResult(unittest.TextTestResult):
    real_safety_passed = False

    def addSuccess(self, test):
        super().addSuccess(test)
        if test.id() == REAL_SAFETY_TEST:
            self.real_safety_passed = True

    def wasSuccessful(self):
        return super().wasSuccessful() and self.real_safety_passed


def main():
    root = Path(__file__).resolve().parent
    os.chdir(root)
    with tempfile.TemporaryDirectory(prefix='imark-release-') as tmp:
        os.environ['HERMES_HOME'] = str(Path(tmp) / 'hermes')
        os.environ['IMARK_PENDING_DIR'] = str(Path(tmp) / 'pending')
        os.environ.pop('IMARK_SKIP_REPRO_BUILD', None)
        suite = unittest.defaultTestLoader.discover(str(root / 'tests'))
        result = unittest.TextTestRunner(verbosity=2, resultclass=ReleaseResult).run(suite)
        if not result.real_safety_passed:
            print('RELEASE GATE FAILED: real Hermes file safety test did not pass', file=sys.stderr)
        return 0 if result.wasSuccessful() else 1


if __name__ == '__main__':
    sys.exit(main())
