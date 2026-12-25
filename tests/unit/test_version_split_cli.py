"""The packaged versions split command and its source-validation preview."""

import io
import json
import runpy
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import mongomock

from pauk import cli
from pauk.graph import version_split as split
from pauk.settings import Settings
from pauk.storage import RawStore
from tests.support.recording_graph import RecordingNeo4jClient


class SplitCliTest(unittest.TestCase):
    @staticmethod
    def parse(*arguments):
        return cli._build_parser().parse_args(["versions", "split", *arguments])

    def test_defaults_to_preview_and_accepts_report_and_resume_paths(self):
        args = self.parse()
        self.assertFalse(args.apply)
        self.assertIsNone(args.from_report)
        self.assertIsNone(args.report)
        args = self.parse("--apply", "--from-report", "plan.json", "--report", "repair.json")
        self.assertTrue(args.apply)
        self.assertEqual(args.from_report, Path("plan.json"))
        self.assertEqual(args.report, Path("repair.json"))
        self.assertFalse(self.parse("--dry-run").apply)

    def test_preview_and_apply_are_mutually_exclusive(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            self.parse("--apply", "--dry-run")
        self.assertEqual(error.exception.code, 2)

    def test_help_needs_neither_database(self):
        with (
            patch.object(cli, "_mongo_db") as mongo,
            patch.object(split, "audited_client") as graph,
            redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit) as error,
        ):
            cli.main(["versions", "split", "--help"])
        self.assertEqual(error.exception.code, 0)
        mongo.assert_not_called()
        graph.assert_not_called()

    def test_dispatch_passes_settings_and_paths_to_the_packaged_runner(self):
        args = self.parse("--apply", "--from-report", "plan.json", "--report", "repair.json")
        with patch.object(cli, "_mongo_db") as mongo, patch.object(split, "run_version_split") as run:
            run.return_value = {"split_failed": 0}
            cli._cmd_versions(args)
        run.assert_called_once_with(
            cli.settings,
            mongo.return_value.__enter__.return_value,
            apply=True,
            from_report=Path("plan.json"),
            report_path=Path("repair.json"),
        )
        mongo.return_value.__exit__.assert_called_once()

    def test_blocked_or_failed_families_make_the_command_fail(self):
        with patch.object(cli, "_mongo_db"), patch.object(split, "run_version_split") as run:
            run.return_value = {"split_pairs": 1, "split_failed": 1}
            with self.assertRaisesRegex(SystemExit, "see the split report"):
                cli._cmd_versions(self.parse())

    def test_source_validation_errors_are_reported_without_a_traceback(self):
        with patch.object(cli, "_mongo_db"), patch.object(split, "run_version_split") as run:
            run.side_effect = split.CannotRebuild("missing raw OpenAlex source for W1")
            with self.assertRaisesRegex(SystemExit, "missing raw OpenAlex source for W1"):
                cli._cmd_versions(self.parse("--apply"))

    def test_only_apply_installs_termination_cleanup(self):
        for arguments, expected in (([], 0), (["--apply"], 1)):
            with (
                self.subTest(arguments=arguments),
                patch.object(cli, "_mongo_db"),
                patch.object(split, "run_version_split", return_value={"split_failed": 0}),
                patch.object(cli, "_interrupt_on_termination") as guard,
            ):
                cli.main(["versions", "split", *arguments])
                self.assertEqual(guard.call_count, expected)

    def test_the_old_script_delegates_to_the_same_command(self):
        script = Path(__file__).resolve().parents[2] / "scripts" / "split_publication_versions.py"
        with (
            patch.object(sys, "argv", [str(script), "--dry-run", "--report", "plan.json"]),
            patch.object(cli, "main") as main,
        ):
            runpy.run_path(str(script), run_name="__main__")
        main.assert_called_once_with(["versions", "split", "--dry-run", "--report", "plan.json"])


class SplitPreviewTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = Settings(data_dir=Path(folder.name))
        self.db = mongomock.MongoClient().preview
        self.graph = RecordingNeo4jClient()
        self.report_path = self.config.data_dir / "reports" / "split-publication-versions.json"
        self.client_patch = patch.object(split, "audited_client", return_value=self.graph)
        self.client_patch.start()
        self.addCleanup(self.client_patch.stop)
        self.ledger = [
            {"openalex_id": "W2", "doi": "10.1/article", "title": "A scientific publication"},
            {"openalex_id": "W1", "doi": "10.1/preprint", "title": "Introduction"},
        ]
        props = {
            "doi": "10.1/article",
            "title": "A scientific publication",
            "merged_ids": ["W1"],
            "versions": json.dumps(self.ledger),
        }
        self.graph.nodes["Publication"]["W2"] = props
        self.db.publications.insert_one({"_id": "W2", **props, "versions": self.ledger})

    def sources(self, *, include_version=True):
        raw = RawStore(self.db, "original-run")
        for entry in self.ledger:
            if not include_version and entry["openalex_id"] == "W1":
                continue
            raw.append(
                "openalex_works",
                {
                    "id": "https://openalex.org/" + entry["openalex_id"],
                    "doi": entry["doi"],
                    "title": entry["title"],
                    "type": "article",
                },
                {},
            )

    def test_preview_reports_all_distinct_dois_without_external_calls_or_entity_writes(self):
        self.sources()
        before = self.db.publications.find_one("W2")
        with patch.object(split, "stage_repair") as stage:
            result = split.run_version_split(self.config, self.db)
        stage.assert_not_called()
        self.assertEqual(
            result,
            {
                "split_pairs": 1,
                "split_families": 1,
                "split_completed": 0,
                "split_failed": 0,
            },
        )
        report = json.loads(self.report_path.read_text())
        self.assertIsNone(report["graph"][0]["bucket"])
        self.assertEqual(report["dry_run_errors"], {})
        self.assertEqual(self.db.publications.find_one("W2"), before)
        self.assertNotIn("W1", self.graph.nodes["Publication"])
        self.assertEqual(self.graph.nodes["Publication"]["W2"]["merged_ids"], ["W1"])

    def test_missing_raw_is_a_visible_failure_not_a_successful_empty_plan(self):
        self.sources(include_version=False)
        with self.assertLogs(split.logger, level="WARNING"), patch.object(split, "stage_repair") as stage:
            result = split.run_version_split(self.config, self.db)
        stage.assert_not_called()
        self.assertEqual(result["split_pairs"], 1)
        self.assertEqual(result["split_failed"], 1)
        report = json.loads(self.report_path.read_text())
        self.assertIn("missing raw OpenAlex source for W1", report["dry_run_errors"]["W2"])
        self.assertNotIn("W1", self.graph.nodes["Publication"])

    def test_report_input_is_preserved_and_has_a_separate_progress_output(self):
        self.sources()
        source = self.config.data_dir / "selected.json"
        text = json.dumps({"graph": [{"survivor": "W2", "id": "W1"}]})
        source.write_text(text)
        result = split.run_version_split(self.config, self.db, from_report=source)
        self.assertEqual(result["split_failed"], 0)
        self.assertEqual(source.read_text(), text)
        self.assertTrue(source.with_name("selected.repair.json").exists())

    def test_malformed_reports_fail_before_reconstruction(self):
        for report in (
            [],
            {},
            {"graph": {}},
            {"graph": [None]},
            {"graph": [{"id": "W1"}]},
            {"graph": [], "progress": []},
        ):
            with self.subTest(report=report), self.assertRaises(split.CannotRebuild):
                split._report_pairs(report)

    def test_serialized_prepared_aliases_are_not_silently_skipped(self):
        self.db.publications.update_one({"_id": "W2"}, {"$set": {"merged_ids": "['W1']"}})
        with self.assertRaisesRegex(split.CannotRebuild, "W2: merged_ids must be an array"):
            split.run_version_split(self.config, self.db)
        self.assertFalse(self.report_path.exists())

    def test_input_and_output_cannot_be_the_same_file(self):
        source = self.config.data_dir / "plan.json"
        with self.assertRaisesRegex(split.CannotRebuild, "--report must differ"):
            split.run_version_split(self.config, self.db, from_report=source, report_path=source)

    def test_a_report_for_another_database_is_rejected_and_the_driver_is_closed(self):
        source = self.config.data_dir / "plan.json"
        source.write_text(json.dumps({"graph": [], "source_db": "other-database"}))
        with (
            patch.object(self.graph, "close") as close,
            self.assertRaisesRegex(split.CannotRebuild, "another source database"),
        ):
            split.run_version_split(self.config, self.db, from_report=source)
        close.assert_called_once()
        self.assertFalse(source.with_name("plan.repair.json").exists())


if __name__ == "__main__":
    unittest.main()
