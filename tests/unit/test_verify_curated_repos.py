import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import verify_curated_repos


class VerifyCuratedReposTest(unittest.TestCase):
    def test_csv_reports_reused_address_as_ambiguous_in_either_graph_order(self):
        cited, moved = "https://github.com/lab/tool", "https://github.com/lab/moved"
        repos = [
            {"id": "github-id:2", "url": cited, "cited": []},
            {"id": "github_lab_tool", "url": moved, "cited": [cited]},
        ]
        paper = {"id": "W1", "title": "Article", "year": 2025}
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source, report = root / "input.csv", root / "report.csv"
        source.write_text(
            "title,repo_url,confidence,note\n"
            "Article,http://github.com/Lab/Tool.git/,high,\n"
            f"Article,{moved},high,\n",
            encoding="utf-8",
        )
        argv = ["verify_curated_repos.py", "--csv", str(source), "--out", str(report)]
        for records in (repos, repos[::-1]):
            with self.subTest(records=records):
                with patch("sys.argv", argv), patch.object(verify_curated_repos.GraphDatabase, "driver") as driver:
                    session = driver.return_value.session.return_value.__enter__.return_value
                    session.run.side_effect = [records, [paper], [{"repo": "github_lab_tool", "pub": "W1"}], []]
                    verify_curated_repos.main()

                with report.open(encoding="utf-8-sig", newline="") as stream:
                    ambiguous, unambiguous = csv.DictReader(stream)
                self.assertEqual(ambiguous["статус"], "неоднозначный адрес")
                self.assertEqual(ambiguous["id_узла_репозитория"], "")
                self.assertEqual(ambiguous["связь_IMPLEMENTS"], "нет")
                self.assertEqual(unambiguous["статус"], "связан")
                self.assertEqual(unambiguous["id_узла_репозитория"], "github_lab_tool")
