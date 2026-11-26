"""Release gate regression tests."""
import io
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import release_tests


class ReleaseResultTests(unittest.TestCase):
    def setUp(self):
        self.result = release_tests.ReleaseResult(io.StringIO(), False, 0)

    def success(self, test_id):
        test = unittest.FunctionTestCase(lambda: None)
        test.id = lambda: test_id
        self.result.addSuccess(test)

    def test_unrelated_success_cannot_satisfy_gate(self):
        self.success('test_plugin_declaration.PluginDeclarationTests.test_real_hermes_plugin_declaration_has_no_package_or_python_gate')
        self.success('unrelated.test')
        self.assertFalse(self.result.wasSuccessful())

    def test_safety_success_alone_does_not_satisfy_declaration_gate(self):
        self.success(release_tests.REAL_SAFETY_TEST)
        self.assertFalse(self.result.wasSuccessful())

    def test_all_mandatory_successes_satisfy_gate(self):
        for test_id in release_tests.MANDATORY_TESTS:
            self.success(test_id)
        self.assertTrue(self.result.wasSuccessful())

    def test_skipped_mandatory_test_fails_gate(self):
        for test_id in release_tests.MANDATORY_TESTS:
            if test_id != release_tests.REAL_SAFETY_TEST:
                self.success(test_id)
        test = unittest.FunctionTestCase(lambda: None)
        test.id = lambda: release_tests.REAL_SAFETY_TEST
        self.result.addSkip(test, 'host unavailable')
        self.assertFalse(self.result.wasSuccessful())

    def test_unrelated_skip_does_not_fail_gate(self):
        for test_id in release_tests.MANDATORY_TESTS:
            self.success(test_id)
        self.result.addSkip(unittest.FunctionTestCase(lambda: None), 'platform')
        self.assertTrue(self.result.wasSuccessful())


class ReleaseMainTests(unittest.TestCase):
    def test_main_isolates_before_discovery_and_returns_result(self):
        original_cwd = os.getcwd()
        try:
            for success in (True, False):
                with self.subTest(success=success), patch.dict(os.environ, {
                    'HERMES_HOME': '/live/hermes', 'IMARK_PENDING_DIR': '/live/pending',
                    'IMARK_SKIP_REPRO_BUILD': '1',
                }):
                    def discover(_):
                        self.assertNotEqual(os.environ['HERMES_HOME'], '/live/hermes')
                        self.assertNotEqual(os.environ['IMARK_PENDING_DIR'], '/live/pending')
                        self.assertTrue(Path(os.environ['HERMES_HOME']).parent.is_dir())
                        self.assertEqual(Path(os.environ['HERMES_HOME']).parent, Path(os.environ['IMARK_PENDING_DIR']).parent)
                        self.assertNotIn('IMARK_SKIP_REPRO_BUILD', os.environ)
                        return unittest.TestSuite()

                    result = release_tests.ReleaseResult(io.StringIO(), False, 0)
                    if success:
                        for test_id in release_tests.MANDATORY_TESTS:
                            test = unittest.FunctionTestCase(lambda: None)
                            test.id = lambda test_id=test_id: test_id
                            result.addSuccess(test)
                    with patch.object(unittest.defaultTestLoader, 'discover', side_effect=discover), patch.object(unittest.TextTestRunner, 'run', return_value=result):
                        self.assertEqual(release_tests.main(), 0 if success else 1)
        finally:
            os.chdir(original_cwd)


if __name__ == '__main__':
    unittest.main()
