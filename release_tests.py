"""Run the complete release suite with isolated state and mandatory host coverage."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest

REAL_SAFETY_TEST = 'test_plugin_api.PluginApiTests.test_local_images_with_real_agent_file_safety'
MANDATORY_TESTS = frozenset({
    REAL_SAFETY_TEST,
    'test_plugin_declaration.PluginDeclarationTests.test_real_hermes_plugin_declaration_has_no_package_or_python_gate',
    'test_renderer_bootstrap.BootstrapBuildAndApiTests.test_real_hermes_mount_auth',
})


class ReleaseResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.passed_mandatory = set()

    def addSuccess(self, test):
        super().addSuccess(test)
        if test.id() in MANDATORY_TESTS:
            self.passed_mandatory.add(test.id())

    def wasSuccessful(self):
        return super().wasSuccessful() and MANDATORY_TESTS <= self.passed_mandatory


def main():
    root = Path(__file__).resolve().parent
    os.chdir(root)
    with tempfile.TemporaryDirectory(prefix='imark-release-') as tmp:
        os.environ['HERMES_HOME'] = str(Path(tmp) / 'hermes')
        os.environ['IMARK_PENDING_DIR'] = str(Path(tmp) / 'pending')
        os.environ.pop('IMARK_SKIP_REPRO_BUILD', None)
        suite = unittest.defaultTestLoader.discover(str(root / 'tests'))
        result = unittest.TextTestRunner(verbosity=2, resultclass=ReleaseResult).run(suite)
        missing = MANDATORY_TESTS - result.passed_mandatory
        if missing:
            print('RELEASE GATE FAILED: mandatory tests did not pass: ' + ', '.join(sorted(missing)), file=sys.stderr)
        return 0 if result.wasSuccessful() else 1


if __name__ == '__main__':
    sys.exit(main())
