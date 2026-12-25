import json
from dataclasses import replace
from unittest import TestCase
from unittest.mock import MagicMock, patch

import mongomock

from pauk.graph.person_resolution import (
    FIRST_STAGE_SYSTEM_PROMPT,
    SECOND_STAGE_SYSTEM_PROMPT,
    PairEvidence,
    ResearcherContext,
    SecondStageContext,
)
from pauk.pipeline.person_resolution import (
    CACHE_COLLECTION,
    LOG_COLLECTION,
    PersonResolutionLimitExceeded,
    ResolutionModels,
)
from pauk.settings import Settings


class CloudRuResolutionBudgetTest(TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.calls = []
        self.timeouts = []
        self.finish_reason = "stop"
        self.config = Settings(
            llm_provider="cloudru", person_resolution_provider="", cloudru_api_key="synthetic-cloud-key",
            openrouter_api_key="synthetic-router-key", cloudru_person_resolution_max_tokens=3072,
            person_resolution_concurrency=1, person_resolution_batch_size=1,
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

    def respond(self, url, **kwargs):
        body = kwargs["json"]
        self.calls.append(body)
        self.timeouts.append(kwargs["timeout"])
        system = body["messages"][0]["content"]
        payload = json.loads(body["messages"][-1]["content"])

        def answer(pair):
            base = {"id": pair["id"], "confidence": 0.9, "reason": "compatible evidence"}
            if system == FIRST_STAGE_SYSTEM_PROMPT:
                return base | {"duplicate": True}
            if system == SECOND_STAGE_SYSTEM_PROMPT:
                return base | {"same_person": True, "support": [], "risk": []}
            return base | {"decision": "merge"}

        parsed = {"results": [answer(pair) for pair in payload["pairs"]]} if "pairs" in payload else answer(payload)
        response = MagicMock(status_code=200, headers={})
        response.json.return_value = {
            "choices": [{"finish_reason": self.finish_reason, "message": {"content": json.dumps(parsed)}}],
            "usage": {"completion_tokens": 30},
        }
        return response

    def test_selected_cloud_provider_applies_budget_to_single_and_legacy_requests(self):
        for provider in ("", "cloudru", "cloudru:another-model", "openrouter"):
            with self.subTest(provider=provider), patch("requests.Session.post", side_effect=self.respond):
                self.db = mongomock.MongoClient().db
                self.calls.clear()
                models = ResolutionModels(replace(self.config, person_resolution_provider=provider), self.db, "test")
                context, evidence = self.items([7])[0]
                self.assertIsNotNone(models.single_many([(context, evidence)])[7])
                self.assertIsNotNone(models.first_many([(7, evidence)])[7])
                self.assertIsNotNone(models.second_many([context])[7])
                parameter = "max_tokens" if provider == "openrouter" else "max_completion_tokens"
                expected = [260, 160, 220] if provider == "openrouter" else [3072] * 3
                self.assertEqual([body[parameter] for body in self.calls], expected)
                unused = "max_completion_tokens" if provider == "openrouter" else "max_tokens"
                self.assertTrue(all(unused not in body for body in self.calls))

    def test_batch_budget_scales_with_actual_pair_count(self):
        with patch("requests.Session.post", side_effect=self.respond):
            models = ResolutionModels(replace(self.config, person_resolution_batch_size=3), self.db, "test")
            verdicts = models.single_many(self.items([1, 2, 3, 4]))
        self.assertTrue(all(verdict is not None for verdict in verdicts.values()))
        self.assertEqual([body["max_completion_tokens"] for body in self.calls], [3 * 3072, 3072])

    def test_cloud_timeout_preserves_larger_values_and_scales_before_batches(self):
        for provider, configured, batch_size, expected in (
            ("cloudru", 30, 1, 180),
            ("cloudru:another-model", 120, 1, 180),
            ("cloudru", 240, 1, 240),
            ("cloudru", 30, 3, 540),
            ("openrouter", 30, 1, 30),
        ):
            with self.subTest(provider=provider, configured=configured, batch=batch_size):
                self.db = mongomock.MongoClient().db
                self.timeouts.clear()
                config = replace(
                    self.config, person_resolution_provider=provider,
                    request_timeout=configured, person_resolution_batch_size=batch_size,
                )
                with patch("requests.Session.post", side_effect=self.respond):
                    models = ResolutionModels(config, self.db, "test")
                    verdicts = models.single_many(self.items(range(1, batch_size + 1)))
                self.assertTrue(all(verdict is not None for verdict in verdicts.values()))
                self.assertEqual([timeout.total for timeout in self.timeouts], [expected])

    def test_truncated_valid_json_is_neither_a_verdict_nor_a_cache_entry(self):
        self.finish_reason = "length"
        with patch("requests.Session.post", side_effect=self.respond):
            models = ResolutionModels(self.config, self.db, "test")
            self.assertEqual(models.single_many(self.items([7])), {7: None})
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.db[CACHE_COLLECTION].count_documents({}), 0)
        row = self.db[LOG_COLLECTION].find_one({})
        self.assertIn("finish_reason=length", row["error"])
        self.assertEqual(row["raw_response"]["choices"][0]["finish_reason"], "length")

    def test_truncated_cached_reply_is_replaced_by_a_fresh_complete_reply(self):
        with patch("requests.Session.post", side_effect=self.respond):
            models = ResolutionModels(self.config, self.db, "test")
            models.single_many(self.items([7]))
            entry = self.db[CACHE_COLLECTION].find_one({})
            entry["raw_response"]["choices"][0]["finish_reason"] = "length"
            self.db[CACHE_COLLECTION].replace_one({"_id": entry["_id"]}, entry)
            self.assertIsNotNone(models.single_many(self.items([7]))[7])
        self.assertEqual(len(self.calls), 2)
        saved = self.db[CACHE_COLLECTION].find_one({})
        self.assertEqual(saved["raw_response"]["choices"][0]["finish_reason"], "stop")

    def test_truncated_cached_pair_counts_towards_limit_before_batching(self):
        config = replace(self.config, person_resolution_max_pairs=1, person_resolution_batch_size=2)
        with patch("requests.Session.post", side_effect=self.respond):
            ResolutionModels(self.config, self.db, "test").single_many(self.items([1]))
            update = self.db[CACHE_COLLECTION].update_one(
                {}, {"$set": {"raw_response.choices.0.finish_reason": "length"}}
            )
            self.assertEqual(update.modified_count, 1)
            self.calls.clear()
            models = ResolutionModels(config, self.db, "test")
            with self.assertRaises(PersonResolutionLimitExceeded) as error:
                models.single_many(self.items([1, 2]))
        self.assertEqual((error.exception.pending, error.exception.cached), (2, 0))
        self.assertEqual(self.calls, [])

    def test_complete_cache_survives_budget_change_and_legacy_missing_raw_response(self):
        for missing_raw in (False, True):
            with self.subTest(missing_raw=missing_raw), patch("requests.Session.post", side_effect=self.respond):
                self.db = mongomock.MongoClient().db
                self.calls.clear()
                models = ResolutionModels(self.config, self.db, "test")
                original = models.single_many(self.items([7]))
                if missing_raw:
                    self.db[CACHE_COLLECTION].update_many({}, {"$unset": {"raw_response": ""}})
                changed = ResolutionModels(replace(self.config, cloudru_person_resolution_max_tokens=8192), self.db, "test")
                self.assertEqual(changed.single_many(self.items([7])), original)
                self.assertEqual(len(self.calls), 1)

    def test_cloud_budget_requires_a_positive_integer_without_affecting_other_providers(self):
        for value in (0, -1, True, 1.5, "2048", None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "must be a positive integer"):
                ResolutionModels(replace(self.config, cloudru_person_resolution_max_tokens=value), self.db, "test")
        models = ResolutionModels(
            replace(self.config, person_resolution_provider="openrouter", cloudru_person_resolution_max_tokens=0),
            self.db, "test",
        )
        self.assertEqual(models._request_tokens(260), 260)
