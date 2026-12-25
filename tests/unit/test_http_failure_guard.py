import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest import TestCase
from unittest.mock import MagicMock, patch

import mongomock
import requests

from pauk.graph.person_resolution import PairEvidence, ResearcherContext, SecondStageContext
from pauk.pipeline.person_resolution import CACHE_COLLECTION, LOG_COLLECTION, ResolutionModels
from pauk.settings import Settings
from pauk.sources.llm import CloudRuClient, LlmConfigurationError, OpenRouterClient


def response(status, payload=None):
    reply = MagicMock(status_code=status, headers={})
    reply.json.return_value = payload if payload is not None else {"error": {"message": "Rejected"}}
    if status >= 400:
        reply.raise_for_status.side_effect = requests.HTTPError(response=reply)
    return reply


def success():
    return response(200, {"choices": [{"message": {"content": json.dumps({"ok": True})}}]})


class HttpFailureGuardTest(TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.config = Settings(
            llm_provider="cloudru", person_resolution_provider="", cloudru_api_key="synthetic-cloud-key",
            openrouter_api_key="synthetic-router-key", person_resolution_concurrency=1,
            person_resolution_batch_size=1,
        )

    @staticmethod
    def items(numbers):
        return [
            (
                SecondStageContext(
                    number, ResearcherContext(f"A{number}", "Nikolay Nikitin"),
                    ResearcherContext(f"B{number}", "Nikolay Nikitin"), "both_missing", "both_missing",
                ),
                PairEvidence(f"A{number}", "Nikolay Nikitin", f"B{number}", "Nikolay Nikitin"),
            )
            for number in numbers
        ]

    def test_bad_request_limit_survives_pool_recreation_for_single_and_batch_calls(self):
        for provider in ("cloudru", "openrouter"):
            for batch_size in (1, 2):
                with self.subTest(provider=provider, batch_size=batch_size):
                    self.db = mongomock.MongoClient().db
                    config = replace(self.config, person_resolution_provider=provider,
                                     person_resolution_batch_size=batch_size)
                    models = ResolutionModels(config, self.db, "test")
                    with (
                        patch("requests.Session.post", return_value=response(422)) as post,
                        self.assertRaisesRegex(LlmConfigurationError, "20 consecutive"),
                    ):
                        models.single_many(self.items(range(24 * batch_size)))
                    self.assertEqual(post.call_count, 20)
                    self.assertEqual(self.db[CACHE_COLLECTION].count_documents({}), 0)
                    fatal = self.db[LOG_COLLECTION].find_one({"error": {"$regex": "20 consecutive"},
                                                              "raw_response": {"$ne": None}})
                    self.assertIsNotNone(fatal)
                    self.assertEqual(fatal["raw_response"], {"error": {"message": "Rejected"}})

    def test_bad_request_limit_survives_separate_calls_on_same_resolver(self):
        models = ResolutionModels(self.config, self.db, "test")
        with patch("requests.Session.post", return_value=response(400)) as post:
            self.assertEqual(models.single_many(self.items(range(8))), dict.fromkeys(range(8)))
            with self.assertRaisesRegex(LlmConfigurationError, "20 consecutive"):
                models.single_many(self.items(range(8, 16)))
            self.assertEqual(post.call_count, 20)
            with self.assertRaisesRegex(LlmConfigurationError, "20 consecutive"):
                models.single_many(self.items([99]))
            self.assertEqual(post.call_count, 20)
            independent = ResolutionModels(self.config, mongomock.MongoClient().db, "other")
            self.assertEqual(independent.single_many(self.items([99])), {99: None})
            self.assertEqual(post.call_count, 22)

    def test_success_resets_the_streak_before_threshold(self):
        client = CloudRuClient(5, "synthetic-key", "model")
        with patch.object(client.session, "post", side_effect=[*[response(422)] * 19, success(),
                                                               *[response(400)] * 20]) as post:
            for _ in range(19):
                self.assertIsNone(client.chat_json("prompt"))
            self.assertEqual(client.chat_json("prompt"), {"ok": True})
            for _ in range(19):
                self.assertIsNone(client.chat_json("prompt"))
            with self.assertRaisesRegex(LlmConfigurationError, "20 consecutive"):
                client.chat_json("prompt")
        self.assertEqual(post.call_count, 40)

    def test_inflight_success_does_not_reopen_a_tripped_shared_guard(self):
        models = ResolutionModels(self.config, self.db, "test")
        bad_client = models._client()
        started = threading.Event()
        release = threading.Event()

        def respond(url, **kwargs):
            if kwargs["json"]["messages"][-1]["content"] == "slow":
                started.set()
                if not release.wait(5):
                    raise AssertionError("Slow request was not released")
                return success()
            return response(422)

        def slow_request():
            client = models._client()
            result = client.chat_json("slow")
            with self.assertRaisesRegex(LlmConfigurationError, "20 consecutive"):
                client.chat_json("must not be sent")
            return result

        with patch("requests.Session.post", side_effect=respond) as post, ThreadPoolExecutor(max_workers=1) as pool:
            for _ in range(19):
                self.assertIsNone(bad_client.chat_json("bad"))
            future = pool.submit(slow_request)
            try:
                self.assertTrue(started.wait(5))
                with self.assertRaisesRegex(LlmConfigurationError, "20 consecutive"):
                    bad_client.chat_json("bad")
            finally:
                release.set()
            self.assertEqual(future.result(timeout=5), {"ok": True})
            with self.assertRaisesRegex(LlmConfigurationError, "20 consecutive"):
                bad_client.chat_json("must not be sent")
        self.assertEqual(post.call_count, 21)

    def test_intermediate_retry_response_resets_the_streak(self):
        for status in (429, 503):
            with self.subTest(status=status):
                client = CloudRuClient(5, "synthetic-key", "model")
                replies = [*[response(422)] * 19, response(status), *[response(422)] * 20]
                with patch.object(client.session, "post", side_effect=replies) as post, patch.object(client, "_wait"):
                    for _ in range(20):
                        self.assertIsNone(client.chat_json("prompt"))
                    for _ in range(18):
                        self.assertIsNone(client.chat_json("prompt"))
                    with self.assertRaisesRegex(LlmConfigurationError, "20 consecutive"):
                        client.chat_json("prompt")
                self.assertEqual(post.call_count, 40)

    def test_network_failure_does_not_reset_a_response_streak(self):
        client = CloudRuClient(5, "synthetic-key", "model")
        replies = [*[response(422)] * 19, *[requests.Timeout()] * 3, response(422)]
        with patch.object(client.session, "post", side_effect=replies) as post, patch.object(client, "_wait"):
            for _ in range(20):
                self.assertIsNone(client.chat_json("prompt"))
            with self.assertRaisesRegex(LlmConfigurationError, "20 consecutive"):
                client.chat_json("prompt")
        self.assertEqual(post.call_count, 23)

    def test_shared_guard_prevents_unsent_transient_retries(self):
        models = ResolutionModels(self.config, self.db, "test")
        client = models._client()

        def another_worker_trips_guard(*args, **kwargs):
            for _ in range(20):
                models._bad_request_guard.record(422)

        with (
            patch.object(client.session, "post", return_value=response(503)) as post,
            patch.object(client, "_wait", side_effect=another_worker_trips_guard),
            self.assertRaisesRegex(LlmConfigurationError, "20 consecutive"),
        ):
            client.chat_json("prompt")
        post.assert_called_once()

    def test_openrouter_structured_moderation_is_a_record_failure(self):
        metadata = {"reasons": ["category"], "flagged_input": "input", "provider_name": "provider",
                    "model_slug": "model"}
        client = OpenRouterClient(5, "synthetic-key", "model")
        payload = {"error": {"code": 403, "message": "Rejected", "metadata": metadata}}
        with patch.object(client.session, "post", side_effect=[response(403, payload), success()]) as post:
            self.assertIsNone(client.chat_json("prompt"))
            self.assertEqual(client.last_response, payload)
            self.assertEqual(client.last_error, "HTTP 403")
            self.assertEqual(client.chat_json("next prompt"), {"ok": True})
        self.assertEqual(post.call_count, 2)

    def test_provider_metadata_does_not_hide_access_errors(self):
        for metadata in ({"provider_name": "provider", "model_slug": "model"},
                         {"reasons": "access denied", "flagged_input": "input"},
                         {"reasons": [False], "flagged_input": "input", "provider_name": "provider",
                          "model_slug": "model"},
                         {"reasons": [], "flagged_input": False, "provider_name": "provider", "model_slug": "model"}):
            with self.subTest(metadata=metadata):
                client = OpenRouterClient(5, "synthetic-key", "model")
                payload = {"error": {"code": 403, "message": "Rejected", "metadata": metadata}}
                with (
                    patch.object(client.session, "post", return_value=response(403, payload)),
                    self.assertRaises(LlmConfigurationError),
                ):
                    client.chat_json("prompt")

    def test_moderation_metadata_does_not_hide_cloud_access_errors(self):
        client = CloudRuClient(5, "synthetic-key", "model")
        payload = {"error": {"message": "Rejected", "metadata": {
            "reasons": ["category"], "flagged_input": "input", "provider_name": "provider", "model_slug": "model",
        }}}
        with (
            patch.object(client.session, "post", return_value=response(403, payload)),
            self.assertRaises(LlmConfigurationError),
        ):
            client.chat_json("prompt")
