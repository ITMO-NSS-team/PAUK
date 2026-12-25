import re
from dataclasses import replace
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from pauk.ops.provider_health import TokenIssue, provider_checks
from pauk.settings import Settings
from pauk.sources.llm import CloudRuClient


def configured(**changes):
    return replace(
        Settings(
            llm_provider="cloudru",
            cloudru_api_key="cloud-test",
            openrouter_api_key="",
            author_names_provider="",
            link_relevance_provider="",
            person_resolution_provider="openrouter",
            versions_provider="",
            reports_provider="",
            person_resolution_enabled=False,
        ),
        **changes,
    )


class DisabledProviderHealthTest(TestCase):
    def test_disabled_dedup_needs_no_openrouter_key_or_request(self):
        checks = provider_checks(configured())
        self.assertEqual([label for label, _ in checks], ["Cloud.ru · соединение"])
        with patch.object(CloudRuClient, "check_access", autospec=True) as check:
            checks[0][1]()
        check.assert_called_once()
        client, models = check.call_args.args
        self.assertEqual(models, {configured().cloudru_model})
        self.assertEqual(client.session.headers["Authorization"], "Bearer cloud-test")

    def test_invalid_disabled_dedup_selector_does_not_fail_active_providers(self):
        checks = provider_checks(configured(person_resolution_provider="misspelled"))
        self.assertEqual([label for label, _ in checks], ["Cloud.ru · соединение"])

    def test_enabling_dedup_restores_its_provider_check(self):
        checks = provider_checks(configured(person_resolution_enabled=True))
        self.assertEqual([label for label, _ in checks], ["Cloud.ru · соединение", "OpenRouter · соединение"])
        with patch("pauk.ops.provider_health.requests.get") as get, self.assertRaises(TokenIssue):
            checks[1][1]()
        get.assert_not_called()

    def test_other_active_stage_keeps_openrouter_check_when_dedup_is_disabled(self):
        for stage in ("author_names", "link_relevance", "versions", "reports"):
            with self.subTest(stage=stage):
                checks = provider_checks(configured(**{f"{stage}_provider": "openrouter"}))
                self.assertEqual([label for label, _ in checks], ["Cloud.ru · соединение", "OpenRouter · соединение"])
                with patch("pauk.ops.provider_health.requests.get") as get, self.assertRaises(TokenIssue):
                    checks[1][1]()
                get.assert_not_called()

    def test_invalid_enabled_dedup_selector_is_not_silently_ignored(self):
        checks = provider_checks(configured(person_resolution_enabled=True, person_resolution_provider="misspelled"))
        self.assertEqual(len(checks), 1)
        with self.assertRaisesRegex(ValueError, "Invalid LLM provider configuration"):
            checks[0][1]()

    def test_whitespace_http_key_is_missing_without_network_access(self):
        for provider in ("cloudru", "openrouter"):
            for key in ("", " ", "\t\n"):
                with self.subTest(provider=provider, key=repr(key)):
                    checks = provider_checks(configured(llm_provider=provider, **{f"{provider}_api_key": key}))
                    self.assertEqual(len(checks), 1)
                    with patch("pauk.ops.provider_health.requests.get") as get, self.assertRaisesRegex(
                        TokenIssue, "API key is not configured"
                    ):
                        checks[0][1]()
                    get.assert_not_called()


class ProviderHealthComposeTest(TestCase):
    def test_worker_and_ops_share_the_dedup_enable_flag(self):
        compose = (Path(__file__).resolve().parents[2] / "deploy" / "compose.yml").read_text(encoding="utf-8")
        shared = re.search(r"(?ms)^x-llm-env: &llm-env\n(.*?)(?=^services:)", compose)
        self.assertIsNotNone(shared)
        self.assertIn("  PAUK_PERSON_RESOLUTION_ENABLED: ${PAUK_PERSON_RESOLUTION_ENABLED:-true}", shared.group(1))
        self.assertEqual(len(re.findall(r"(?m)^ +PAUK_PERSON_RESOLUTION_ENABLED:", compose)), 1)
        for service in ("worker", "ops"):
            with self.subTest(service=service):
                block = re.search(rf"(?ms)^  {service}:\n(.*?)(?=^  [a-z][a-z-]*:|^volumes:|\Z)", compose)
                self.assertIsNotNone(block)
                self.assertRegex(block.group(1), r"(?m)^    environment:\n      <<: \[\*app-env, \*llm-env\]")
