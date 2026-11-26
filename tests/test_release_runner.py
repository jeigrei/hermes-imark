"""Release gate regression tests."""
import io
import unittest

from release_tests import ReleaseResult


class ReleaseResultTests(unittest.TestCase):
    def test_skipped_real_hermes_safety_fails_gate(self):
        result = ReleaseResult(io.StringIO(), False, 0)
        test = unittest.FunctionTestCase(lambda: None)
        test.id = lambda: 'test_plugin_api.PluginApiTests.test_local_images_with_real_agent_file_safety'
        result.addSkip(test, 'host unavailable')
        self.assertFalse(result.wasSuccessful())

    def test_unrelated_platform_skip_does_not_fail_gate(self):
        result = ReleaseResult(io.StringIO(), False, 0)
        test = unittest.FunctionTestCase(lambda: None)
        result.addSkip(test, 'filesystem behavior')
        result.real_safety_passed = True
        self.assertTrue(result.wasSuccessful())

    def test_missing_real_safety_test_fails_gate(self):
        result = ReleaseResult(io.StringIO(), False, 0)
        self.assertFalse(result.wasSuccessful())


if __name__ == '__main__':
    unittest.main()
