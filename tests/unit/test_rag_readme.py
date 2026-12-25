import base64
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pauk.rag.readme import fetch, load_readme
from pauk.settings import Settings
from pauk.sources.base import HttpRequestError
from pauk.sources.github import GitHubClient


class RagReadmeFetchTest(unittest.TestCase):
    def test_shared_github_client_preserves_readme_cache_and_fetch_counts(self):
        with TemporaryDirectory() as folder:
            config = Settings(data_dir=Path(folder))
            client = GitHubClient(5)
            self.addCleanup(client.session.close)
            readme = "Анализирует графы."
            body = readme.encode()
            responses = [
                {"encoding": "base64", "content": base64.b64encode(body).decode(), "size": len(body)},
                {"encoding": "base64", "content": "", "size": 0},
                HttpRequestError("GET", "readme", status_code=404),
                {"encoding": "none", "content": "", "size": 15},
                HttpRequestError("GET", "readme", status_code=503),
            ]
            ids = ("ready", "empty", "absent", "omitted", "retry")
            repos = [{"id": rid, "url": f"https://github.com/lab/{rid}"} for rid in ids]
            with (patch("pauk.rag.readme.GitHubClient", return_value=client),
                  patch.object(client, "get_json", side_effect=responses) as request,
                  self.assertLogs("pauk.rag.readme", level="WARNING")):
                stats = fetch(config, repos)
            self.assertEqual(stats, {"cached": 0, "seeded": 0, "fetched": 2, "missing": 2, "failed": 1})
            self.assertEqual(request.call_count, len(repos))
            self.assertEqual(load_readme(config, "ready"), readme)
            self.assertEqual(load_readme(config, "empty"), "")
            for rid in ("absent", "omitted", "retry"):
                self.assertIsNone(load_readme(config, rid))
