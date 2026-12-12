import json
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import mongomock
import requests

from pauk.models import Person
from pauk.pipeline.stages.author_names import AuthorNamesStage
from pauk.settings import Settings
from pauk.sources.llm import LlmConfigurationError
from pauk.storage import PreparedStore, RawStore


def reply(status):
    response = requests.Response()
    response.status_code = status
    payload = {"error": {"message": "Rejected"}}
    if status == 200:
        verdict = {
            "surname_ru": "Никитин", "first_name_ru": "Николай", "second_name_ru": None,
            "surname_en": "Nikitin", "first_name_en": "Nikolay", "second_name_en": None,
            "matched_candidate": None, "reason": "Full source name",
        }
        payload = {"choices": [{"message": {"content": json.dumps(verdict)}}]}
    response._content = json.dumps(payload).encode()
    return response


class AuthorNamesHttpGuardTest(TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.config = Settings(
            data_dir=Path(temporary.name), llm_provider="cloudru", author_names_provider="",
            cloudru_api_key="synthetic-test", openrouter_api_key="synthetic-test", author_names_concurrency=8,
        )
        self.config.static_dir.mkdir(parents=True)
        (self.config.static_dir / "russian_names.csv").write_text(
            "name_ru,surname,name,patronymic,degree\n", encoding="utf-8",
        )
        self.db = mongomock.MongoClient().pauk_test
        self.prepared = PreparedStore(self.db, "test")
        self.raw = RawStore(self.db, "test")
        self.prepared.write_models("persons", [
            Person(id=f"P{number}", name_raw="Nikolay Nikitin", is_itmo=False) for number in range(128)
        ])

    def test_default_worker_count_stops_a_systemic_failure_before_all_authors(self):
        for provider in ("cloudru", "openrouter"):
            with self.subTest(provider=provider):
                config = replace(self.config, author_names_provider=provider)
                with (
                    patch("requests.Session.post", side_effect=lambda *args, **kwargs: reply(422)) as post,
                    self.assertRaisesRegex(LlmConfigurationError, "20 consecutive"),
                ):
                    AuthorNamesStage(self.prepared, self.raw, config=config, force=True).run()
                self.assertGreaterEqual(post.call_count, 20)
                self.assertLessEqual(post.call_count, 27)
                fatal = self.db.llm_logs_author_names.find_one({
                    "error": {"$regex": "20 consecutive"}, "raw_response": {"$ne": None},
                })
                self.assertIsNotNone(fatal)
                self.assertEqual(fatal["raw_response"]["error"]["message"], "Rejected")

    def test_failure_streak_crosses_the_boundary_between_worker_pools(self):
        success_done = threading.Event()
        lock = threading.Lock()
        completed = 0
        local = threading.local()
        original = AuthorNamesStage._request_name_split

        def request(stage, client, log, person, candidates, prompt):
            nonlocal completed
            number = int(person.id[1:])
            local.status = 200 if number < 55 else 400
            if number >= 55:
                self.assertTrue(success_done.wait(5))
            result = original(stage, client, log, person, candidates, prompt)
            if number < 55:
                with lock:
                    completed += 1
                    if completed == 55:
                        success_done.set()
            return result

        with (
            patch.object(AuthorNamesStage, "_request_name_split", request),
            patch("requests.Session.post", side_effect=lambda *args, **kwargs: reply(local.status)) as post,
            self.assertRaisesRegex(LlmConfigurationError, "20 consecutive"),
        ):
            AuthorNamesStage(self.prepared, self.raw, config=self.config).run()
        self.assertGreaterEqual(post.call_count, 75)
        self.assertLessEqual(post.call_count, 82)
        people = list(self.prepared.read_models("persons", Person))
        self.assertEqual(sum(p.processing.get("author_names") is not None
                             and p.processing["author_names"].status == "completed" for p in people), 55)

    def test_next_stage_run_has_an_independent_guard_and_retries_failed_names(self):
        config = replace(self.config, author_names_concurrency=1)
        with (
            patch("requests.Session.post", side_effect=lambda *args, **kwargs: reply(422)),
            self.assertRaises(LlmConfigurationError),
        ):
            AuthorNamesStage(self.prepared, self.raw, config=config).run()
        with patch("requests.Session.post", side_effect=lambda *args, **kwargs: reply(200)) as post:
            result = AuthorNamesStage(self.prepared, self.raw, config=config).run()
        self.assertEqual(result["names_failed"], 0)
        self.assertEqual(result["author_names"], 128)
        self.assertEqual(post.call_count, 128)

    def test_missing_key_does_not_checkpoint_empty_names_before_failure(self):
        self.prepared.write_models("persons", [
            Person(id="empty", name_raw="", is_itmo=False),
            Person(id="named", name_raw="Nikolay Nikitin", is_itmo=False),
        ])
        before = list(self.prepared.read_models("persons", Person))
        with (
            patch("requests.Session.post") as post,
            self.assertRaisesRegex(LlmConfigurationError, "CLOUDRU_API_KEY"),
        ):
            AuthorNamesStage(self.prepared, self.raw, config=replace(self.config, cloudru_api_key="")).run()
        post.assert_not_called()
        self.assertEqual(list(self.prepared.read_models("persons", Person)), before)
