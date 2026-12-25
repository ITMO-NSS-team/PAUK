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
from pauk.sources.llm import CloudRuClient, LlmConfigurationError, OpenRouterClient, check_providers, llm_client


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

    def test_openrouter_reasoning_is_independent_of_the_provider_token_limit(self):
        for provider in ("cloudru", "openrouter"):
            client = self.factory(provider)
            client.session.post = MagicMock(return_value=self.reply())
            for limit in (None, 512):
                with self.subTest(provider=provider, limit=limit):
                    client.chat_json("prompt", max_tokens=limit, reasoning={"effort": "minimal"})
                    body = client.session.post.call_args.kwargs["json"]
                    if provider == "openrouter":
                        self.assertEqual(body["reasoning"], {"effort": "minimal"})
                        self.assertEqual(body.get("max_tokens"), limit)
                    else:
                        self.assertNotIn("reasoning", body)
                        self.assertEqual(body.get("max_completion_tokens"), limit)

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

    def test_probe_rejects_malformed_and_failed_completions_without_disclosing_details(self):
        client = self.factory("cloudru")
        for status, payload in (
            (200, {"error": {"message": "cloud-secret"}}), (200, {"choices": []}),
            (200, {"choices": [None]}), (200, {"choices": [{"message": {}}]}),
            (200, None), (200, ValueError("cloud-secret")),
            (302, {}), (429, {}), (503, {}),
        ):
            response = MagicMock(status_code=status)
            response.json.side_effect = [payload]
            with (
                self.subTest(status=status, payload=payload),
                patch.object(client.session, "post", return_value=response) as post,
                self.assertRaises(LlmConfigurationError) as error,
            ):
                client._probe_model(client.model)
            self.assertNotIn("cloud-secret", str(error.exception))
            post.assert_called_once()
            self.assertFalse(post.call_args.kwargs["allow_redirects"])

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
            patch.object(builder.llm.session, "post", return_value=CloudRuProviderTest.reply()) as post,
        ):
            self.assertIsNone(builder._preflight())
        get.assert_called_once_with("https://foundation-models.api.cloud.ru/v1/models", retries=0)
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["json"]["model"], builder.llm.model)

    def test_report_override_needs_access_before_osa(self):
        builder = ReportsBuilder(self.config(reports_provider="cloudru:private"))
        denied = requests.Response()
        denied.status_code = 400
        denied._content = b"invalid api key secret cloud-secret"
        with (
            patch("pauk.reports.builder.shutil.which", return_value="uvx"),
            patch.object(builder.llm, "get_json", return_value={"data": [{"id": "private"}]}),
            patch.object(builder.llm.session, "post", return_value=denied) as post,
            self.assertRaisesRegex(RuntimeError, "private") as error,
        ):
            builder._preflight()
        self.assertNotIn("cloud-secret", str(error.exception))
        self.assertEqual(post.call_args.kwargs["json"]["model"], "private")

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
        with (
            patch("pauk.ops.provider_health.requests.get") as get,
            patch.object(CloudRuClient, "check_access", autospec=True) as access,
            patch("pauk.ops.provider_health.monotonic", return_value=10) as clock,
        ):
            checks[0][1]()
            checks[0][1]()
            access.assert_called_once()
            client, models = access.call_args.args
            self.assertEqual(models, {config.cloudru_model})
            self.assertEqual(client.session.headers["Authorization"], "Bearer cloud-key")
            self.assertIsNone(client.proxies)
            clock.return_value += 301
            checks[0][1]()
            self.assertEqual(access.call_count, 2)
        get.assert_not_called()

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
        with patch("pauk.ops.provider_health.requests.get") as get, patch.object(CloudRuClient, "check_access") as access:
            for _, probe in checks:
                probe()
        access.assert_called_once_with({config.cloudru_model})
        get.assert_called_once()
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer or-key")
        self.assertEqual(get.call_args.kwargs["proxies"]["https"], "http://or-proxy")

    def test_missing_and_rejected_key_are_reported_without_secret(self):
        from pauk.ops.provider_health import TokenIssue, provider_checks

        for key in ("", "cloud-secret"):
            with self.subTest(key_present=bool(key)):
                checks = provider_checks(Settings(llm_provider="cloudru", cloudru_api_key=key))
                with (
                    patch.object(CloudRuClient, "available_models", return_value={Settings().cloudru_model}),
                    patch("requests.Session.post", return_value=MagicMock(status_code=401)),
                    self.assertRaises(TokenIssue) as error,
                ):
                    checks[0][1]()
                self.assertNotIn("cloud-secret", str(error.exception))

    def test_ops_checks_report_override_and_retries_rejected_access_after_one_minute(self):
        from pauk.ops.provider_health import TokenIssue, provider_checks

        config = Settings(llm_provider="cloudru:alpha", reports_provider="cloudru:beta", cloudru_api_key="test-key")
        probe = provider_checks(config)[0][1]
        denied = MagicMock(status_code=400)
        denied.json.return_value = {"error": {"message": "invalid api key secret test-key"}}
        ok = CloudRuProviderTest.reply()
        with (
            patch.object(CloudRuClient, "available_models", return_value={"alpha", "beta"}),
            patch("requests.Session.post", side_effect=[ok, denied, ok, ok]) as post,
            patch("pauk.ops.provider_health.monotonic", return_value=10) as clock,
        ):
            for _ in range(2):
                with self.assertRaises(TokenIssue) as error:
                    probe()
                self.assertNotIn("test-key", str(error.exception))
            self.assertEqual([call.kwargs["json"]["model"] for call in post.call_args_list], ["alpha", "beta"])
            clock.return_value += 61
            probe()
            self.assertEqual(post.call_count, 4)

    def test_invalid_selector_becomes_failed_probe(self):
        from pauk.ops.provider_health import provider_checks

        checks = provider_checks(Settings(llm_provider="typo"))
        self.assertEqual(len(checks), 1)
        with self.assertRaisesRegex(ValueError, "Invalid LLM"):
            checks[0][1]()


class ReportsProviderHealthTest(TestCase):
    def config(self, provider, reports):
        return Settings(
            llm_provider=provider, reports_provider=reports, cloudru_api_key="test-key", openrouter_api_key="or-key",
            author_names_provider="", link_relevance_provider="", person_resolution_provider="", versions_provider="",
        )

    def test_osa_rejects_inherited_and_explicit_cli_in_ops_and_build(self):
        from pauk.ops.provider_health import provider_checks

        for cli in ("claude:sonnet", "codex:gpt-5"):
            for override in ("", "  ", cli):
                with self.subTest(cli=cli, override=override):
                    config = self.config(cli, override)
                    checks = provider_checks(config)
                    self.assertEqual(len(checks), 1)
                    label, probe = checks[0]
                    self.assertIn("OSA", label)
                    self.assertIn("Cloud.ru", label)
                    self.assertIn("OpenRouter", label)
                    with self.assertRaisesRegex(ValueError, "PAUK_REPORTS_PROVIDER"):
                        probe()
                    with self.assertRaisesRegex(ValueError, "HTTP provider"):
                        ReportsBuilder(config)._preflight()

    def test_invalid_reports_override_keeps_pipeline_probe_and_hides_bad_selector(self):
        from pauk.ops.provider_health import provider_checks

        for override in ("claude:private-model", "typo:private-model", "openrouter:private-model"):
            with self.subTest(override=override):
                config = self.config("cloudru", override)
                checks = dict(provider_checks(config))
                self.assertEqual(len(checks), 2)
                with patch.object(CloudRuClient, "check_access") as access:
                    checks.pop("Cloud.ru · соединение")()
                access.assert_called_once_with({config.cloudru_model})
                label, probe = checks.popitem()
                with self.assertRaises(ValueError) as error:
                    probe()
                self.assertNotIn("private-model", label + str(error.exception))

    def test_http_reports_override_keeps_cli_stages_off_the_network(self):
        from pauk.ops.provider_health import provider_checks

        for override, label in ((" cloudru:custom ", "Cloud.ru"), ("openrouter", "OpenRouter")):
            with self.subTest(override=override):
                config = self.config("claude:sonnet", override)
                checks = provider_checks(config)
                self.assertEqual([name for name, _ in checks], [f"{label} · соединение"])
                with (
                    patch("pauk.ops.provider_health.requests.get") as get,
                    patch.object(CloudRuClient, "check_access") as access,
                ):
                    checks[0][1]()
                if label == "Cloud.ru":
                    access.assert_called_once_with({"custom"})
                    get.assert_not_called()
                else:
                    access.assert_not_called()
                    get.assert_called_once()
