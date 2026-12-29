import unittest
from unittest.mock import Mock

from pauk.sources.github import Readme
from tests.bench.mocks import MockGitHubClient


class BenchReadmeMockTests(unittest.TestCase):
    def setUp(self):
        self.client = MockGitHubClient({"github": {("org", "new"): {"description": "Analyses generated graphs."}},
                                       "renamed": {("org", "old"): ("org", "new")}})

    def test_callback_receives_readme_for_existing_and_renamed_repositories(self):
        for name in ("new", "old"):
            callback = Mock()
            self.assertTrue(self.client.has_readme("ORG", name, on_result=callback))
            readme = callback.call_args.args[0]
            self.assertIsInstance(readme, Readme)
            self.assertEqual(readme.status, "available")
            self.assertIn(b"Analyses generated graphs.", readme.body)
            self.assertEqual(len(readme.sha), 40)
        self.assertEqual(self.client.calls, [])

    def test_missing_readme_and_optional_callback_match_client_contract(self):
        callback = Mock()
        self.assertFalse(self.client.has_readme("org", "absent", on_result=callback))
        self.assertEqual(callback.call_args.args[0].status, "missing")
        self.assertTrue(self.client.has_readme("org", "new"))

    def test_cache_write_failure_does_not_change_readme_presence(self):
        self.assertTrue(self.client.has_readme("org", "new", on_result=Mock(side_effect=OSError("disk full"))))
