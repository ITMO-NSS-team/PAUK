from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, patch

import requests

from pauk.reports.builder import ReportsBuilder
from pauk.reports.osa import OsaRunner
from pauk.reports.settings import ReportsSettings
from pauk.settings import Settings
from pauk.sources.llm import OpenRouterClient, check_providers, llm_client


class CloudRuProviderTest(TestCase):
    def factory(self, provider="cloudru", **kwargs):
        options = dict(
            timeout=5,
            api_key="or-secret",
            openrouter_model="qwen/or-model",
            proxy_url="http://or-proxy:3128",
            cloudru_api_key="cloud-secret",
            cloudru_model="GigaChat/test",
            cloudru_base_url="https://foundation-models.api.cloud.ru/v1",
        )
        return llm_client(provider, **(options | kwargs))

    @staticmethod
    def reply(content='{"ok": true}', status=200):
        response = MagicMock(status_code=status, headers={})
        response.json.return_value = {"choices": [{"message": {"content": content}}], "usage": {"total_tokens": 9}}
        if status >= 400:
            response.raise_for_status.side_effect = requests.HTTPError(response=response)
        return response

    def test_default_and_per_stage_provider_selection(self):
        config = Settings(llm_provider="cloudru", cloudru_model="GigaChat/test")
        for stage in ("author_names", "link_relevance", "person_resolution", "versions", "reports"):
            self.assertEqual(config.provider_for(stage), "cloudru")
        self.assertEqual(
            replace(config, person_resolution_provider="openrouter").provider_for("person_resolution"), "openrouter"
        )
        self.assertEqual(replace(config, reports_provider="cloudru:other").provider_for("reports"), "cloudru:other")
        with patch("pauk.sources.llm.shutil.which", return_value=None):
            check_providers(config)

    def test_cloud_key_model_endpoint_are_not_taken_from_openrouter(self):
        client = self.factory()
        client.session.post = MagicMock(return_value=self.reply())
        self.assertEqual(client.chat_json("prompt", system_prompt="system", max_tokens=260), {"ok": True})
        call = client.session.post.call_args
        self.assertEqual(call.args[0], "https://foundation-models.api.cloud.ru/v1/chat/completions")
        self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer cloud-secret")
        self.assertEqual(call.kwargs["json"]["model"], "GigaChat/test")
        self.assertEqual(call.kwargs["json"]["max_completion_tokens"], 260)
        self.assertNotIn("max_tokens", call.kwargs["json"])
        self.assertIsNone(call.kwargs["proxies"])
        self.assertNotIn("or-secret", repr(call))
        self.assertEqual(client.last_usage, {"total_tokens": 9})
        self.assertFalse(hasattr(client, "usage"))

    def test_completion_limit_keeps_the_exact_value_and_provider_parameter(self):
        for provider, parameter, unused in (
            ("cloudru", "max_completion_tokens", "max_tokens"),
            ("openrouter", "max_tokens", "max_completion_tokens"),
        ):
            for limit in (None, 1, 260, 4096):
                with self.subTest(provider=provider, limit=limit):
                    client = self.factory(provider)
                    client.session.post = MagicMock(return_value=self.reply())
                    self.assertEqual(client.chat_json("prompt", max_tokens=limit), {"ok": True})
                    body = client.session.post.call_args.kwargs["json"]
                    self.assertNotIn(unused, body)
                    if limit is None:
                        self.assertNotIn(parameter, body)
                    else:
                        self.assertEqual(body[parameter], limit)

    def test_length_truncated_response_is_rejected_even_when_json_is_valid(self):
        for provider in ("cloudru", "openrouter"):
            for content in (None, '{"decision":', '{"decision":"merge"}'):
                with self.subTest(provider=provider, content=content):
                    client = self.factory(provider)
                    response = self.reply(content)
                    payload = response.json.return_value
                    payload["choices"][0]["finish_reason"] = "length"
                    payload["choices"][0]["message"]["reasoning"] = "Unfinished reasoning"
                    payload["usage"] = {"prompt_tokens": 100, "completion_tokens": 260, "total_tokens": 360}
                    client.session.post = MagicMock(return_value=response)

                    self.assertIsNone(client.chat_json("prompt", max_tokens=260))
                    self.assertEqual(client.last_error, "model response truncated (finish_reason=length)")
                    self.assertEqual(client.last_response, payload)
                    self.assertEqual(client.last_usage, payload["usage"])
                    self.assertEqual(client.session.post.call_count, 1)

                    client.session.post = MagicMock(return_value=self.reply())
                    self.assertEqual(client.chat_json("prompt", max_tokens=4096), {"ok": True})
                    self.assertIsNone(client.last_error)
                    self.assertEqual(client.last_usage, {"total_tokens": 9})

    def test_explicit_cloud_model_and_endpoint(self):
        client = self.factory("cloudru:GigaChat/small", cloudru_base_url="https://example.test/v1/")
        self.assertEqual(client.model, "GigaChat/small")
        self.assertEqual(client.url, "https://example.test/v1/chat/completions")

    def test_missing_cloud_key_does_not_fall_back_to_openrouter(self):
        client = self.factory(cloudru_api_key="")
        client.session.post = MagicMock()
        self.assertIsNone(client.chat_json("prompt"))
        self.assertEqual(client.last_error, "CLOUDRU_API_KEY not set")
        client.session.post.assert_not_called()

    def test_legacy_openrouter_is_still_available_explicitly(self):
        client = self.factory("openrouter")
        self.assertIsInstance(client, OpenRouterClient)
        self.assertEqual(client.api_key, "or-secret")
        self.assertEqual(client.model, "qwen/or-model")
        self.assertEqual(client.proxies["https"], "http://or-proxy:3128")

    def test_identity_separates_endpoints_and_models_not_key_rotation(self):
        client = self.factory()
        self.assertNotEqual(client.cache_identity, self.factory("cloudru:other").cache_identity)
        self.assertNotEqual(
            client.cache_identity, self.factory(cloudru_base_url="https://example.test/v1").cache_identity
        )
        self.assertEqual(client.cache_identity, self.factory(cloudru_api_key="rotated").cache_identity)

    def test_bad_cloud_urls_fail_before_request(self):
        for base_url in (
            "http://example.test/v1",
            "https://key@example.test/v1",
            "https://example.test/v1?key=x",
            "https://example.test/v1#key",
            "not a URL",
        ):
            with self.subTest(base_url=base_url), self.assertRaises(ValueError):
                self.factory(cloudru_base_url=base_url)

    def test_secrets_are_hidden_in_settings_repr(self):
        config = Settings(cloudru_api_key="cloud-secret", openrouter_api_key="or-secret")
        self.assertNotIn("cloud-secret", repr(config))
        self.assertNotIn("or-secret", repr(config))

    @patch("pauk.sources.base.time.sleep")
    def test_transient_retry_and_invalid_responses(self, sleep):
        client = self.factory()
        client.session.post = MagicMock(side_effect=[requests.Timeout(), self.reply()])
        self.assertEqual(client.chat_json("prompt"), {"ok": True})
        self.assertEqual(client.session.post.call_count, 2)
        for content in ("[]", "", "not json"):
            with self.subTest(content=content):
                client.session.post = MagicMock(return_value=self.reply(content))
                self.assertIsNone(client.chat_json("prompt"))
                self.assertIsNotNone(client.last_error)


class CloudRuReportsTest(TestCase):
    def config(self, **kwargs):
        return replace(Settings(), llm_provider="cloudru", cloudru_api_key="cloud-secret", **kwargs)

    def test_latest_release_is_pinned(self):
        self.assertEqual(ReportsSettings().osa_package, "osa_tool==0.3.5")

    def test_cloud_preflight_checks_models_without_openrouter_billing(self):
        builder = ReportsBuilder(self.config())
        with (
            patch("pauk.reports.builder.shutil.which", return_value="uvx"),
            patch.object(builder.llm, "get_json", return_value={"data": [{"id": builder.llm.model}]}) as get,
        ):
            self.assertIsNone(builder._preflight())
        get.assert_called_once_with("https://foundation-models.api.cloud.ru/v1/models")

    def test_unknown_model_stops_before_osa(self):
        builder = ReportsBuilder(self.config())
        with (
            patch("pauk.reports.builder.shutil.which", return_value="uvx"),
            patch.object(builder.llm, "get_json", return_value={"data": []}),
            self.assertRaisesRegex(RuntimeError, "model is unavailable"),
        ):
            builder._preflight()

    def test_cloud_does_not_receive_openrouter_proxy(self):
        builder = ReportsBuilder(self.config(openrouter_proxy_url="http://or-proxy:3128"))
        with patch("pauk.reports.builder.OsaRunner") as runner:
            builder._run_all([], {}, Path("out"), workers=1)
        self.assertEqual(runner.call_args.args[0], "cloud-secret")
        self.assertEqual(runner.call_args.args[2], "")
        self.assertEqual(runner.call_args.kwargs["base_url"], builder.llm.base_url)

    def test_real_runner_supplies_release_key_endpoint_and_disabled_fallback(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            runner = OsaRunner(
                "cloud-secret",
                root / "osa",
                model="GigaChat/test",
                base_url="https://foundation-models.api.cloud.ru/v1",
            )

            def launch(command, **kwargs):
                self.assertIn("osa_tool==0.3.5", command)
                self.assertEqual(command[command.index("--base-url") + 1], runner.base_url)
                self.assertEqual(command[command.index("--api") + 1], "openai")
                self.assertEqual(command[command.index("--model") + 1], "GigaChat/test")
                self.assertIn("--use-single-model", command)
                self.assertNotIn("cloud-secret", " ".join(command))
                self.assertEqual(kwargs["env"]["OPENAI_KEY"], "cloud-secret")
                self.assertEqual(kwargs["env"]["OPENAI_API_KEY"], "cloud-secret")
                self.assertEqual(kwargs["env"]["PYTHON_DOTENV_DISABLED"], "1")
                import tomllib

                data = tomllib.loads(Path(command[command.index("--config-file") + 1]).read_text())
                self.assertEqual(data["llm"]["fallback_models"], [])
                self.assertEqual(data["llm"]["allowed_providers"], [])
                (kwargs["cwd"] / "test_report.pdf").write_bytes(b"%PDF-test")
                return MagicMock(wait=MagicMock(return_value=0))

            with patch("pauk.reports.osa.subprocess.Popen", side_effect=launch):
                self.assertTrue(runner.run("repo", "https://github.com/a/b", "en", "English", root / "out.pdf"))
            self.assertTrue((root / "out.pdf").exists())

    def test_cloud_cost_is_unknown_not_zero(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            builder = ReportsBuilder(self.config())
            graph = {"repositories": [{"id": "R", "url": "https://github.com/a/b"}]}
            with (
                patch("pauk.reports.builder.read_snapshot", return_value=graph),
                patch.object(builder, "_preflight", return_value=None),
                patch.object(builder, "_run_all", return_value=(2, 0)),
            ):
                self.assertIsNone(builder.build(root / "snapshot", root / "out")["spent_usd"])


class ProviderHealthTest(TestCase):
    def test_cloud_only_setup_never_checks_openrouter(self):
        from pauk.ops.provider_health import provider_checks

        config = Settings(llm_provider="cloudru", cloudru_api_key="cloud-key", openrouter_api_key="")
        checks = provider_checks(config)
        self.assertEqual(len(checks), 1)
        self.assertIn("Cloud.ru", checks[0][0])
        with patch("pauk.ops.provider_health.requests.get") as get:
            checks[0][1]()
        self.assertEqual(get.call_args.args[0], f"{config.cloudru_base_url}/models")
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer cloud-key")
        self.assertIsNone(get.call_args.kwargs["proxies"])

    def test_mixed_setup_checks_both_selected_http_providers(self):
        from pauk.ops.provider_health import provider_checks

        config = Settings(
            llm_provider="cloudru",
            cloudru_api_key="cloud-key",
            openrouter_api_key="or-key",
            versions_provider="openrouter",
            openrouter_proxy_url="http://or-proxy",
        )
        checks = provider_checks(config)
        self.assertEqual(len(checks), 2)
        with patch("pauk.ops.provider_health.requests.get") as get:
            for _, probe in checks:
                probe()
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer or-key")
        self.assertEqual(get.call_args.kwargs["proxies"]["https"], "http://or-proxy")

    def test_missing_and_rejected_key_are_reported_without_secret(self):
        from pauk.ops.provider_health import TokenIssue, provider_checks

        for key in ("", "cloud-secret"):
            with self.subTest(key_present=bool(key)):
                checks = provider_checks(Settings(llm_provider="cloudru", cloudru_api_key=key))
                with (
                    patch("pauk.ops.provider_health.requests.get", return_value=MagicMock(status_code=401)),
                    self.assertRaises(TokenIssue) as error,
                ):
                    checks[0][1]()
                self.assertNotIn("cloud-secret", str(error.exception))

    def test_invalid_selector_becomes_failed_probe(self):
        from pauk.ops.provider_health import provider_checks

        checks = provider_checks(Settings(llm_provider="typo"))
        self.assertEqual(len(checks), 1)
        with self.assertRaisesRegex(ValueError, "Invalid LLM"):
            checks[0][1]()

    def test_cli_only_setup_has_no_http_credentials_requirement(self):
        from pauk.ops.provider_health import provider_checks

        self.assertEqual(provider_checks(Settings(llm_provider="claude:test")), [])
