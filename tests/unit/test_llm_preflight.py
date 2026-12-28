import io
import json
import unittest
from contextlib import redirect_stderr
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import mongomock
import requests

from pauk import cli
from pauk.graph import version_link
from pauk.graph.person_resolution import PairEvidence
from pauk.jobs import worker
from pauk.models import CodeLink, LinkOccurrence, Person, Publication, RepoLink
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.models.repository import relevance_title_key
from pauk.pipeline.person_resolution import ResolutionModels
from pauk.pipeline.runner import PipelineRunner
from pauk.pipeline.selectors import WorkSelector
from pauk.pipeline.stages.author_names import AuthorNamesStage
from pauk.pipeline.stages.link_relevance import LinkRelevanceStage
from pauk.settings import Settings
from pauk.sources.llm import CloudRuClient, LlmConfigurationError, OpenRouterClient, check_providers
from pauk.storage import PreparedStore, RawStore


def configured(**changes):
    settings = Settings(
        llm_provider="cloudru",
        cloudru_api_key="",
        openrouter_api_key="",
        link_relevance_provider="",
        author_names_provider="",
        person_resolution_provider="",
        versions_provider="",
        reports_provider="",
        person_resolution_enabled=True,
    )
    return replace(settings, **changes)


class ProviderSelectionTest(unittest.TestCase):
    def test_whitespace_stage_override_inherits_cloud_instead_of_openrouter(self):
        for stage in ("author_names", "link_relevance", "person_resolution", "versions", "reports"):
            with self.subTest(stage=stage):
                settings = configured(**{f"{stage}_provider": " \t "})
                self.assertEqual(settings.provider_for(stage), "cloudru")

    def test_empty_or_whitespace_global_setting_uses_cloud_default(self):
        for provider in ("", " ", "\t\n"):
            with self.subTest(provider=repr(provider)):
                self.assertEqual(configured(llm_provider=provider).provider_for("person_resolution"), "cloudru")

    def test_explicit_provider_is_trimmed_without_changing_model(self):
        settings = configured(versions_provider="  cloudru:GigaChat/custom  ", reports_provider=" openrouter ")
        self.assertEqual(settings.provider_for("versions"), "cloudru:GigaChat/custom")
        self.assertEqual(settings.provider_for("reports"), "openrouter")


class CredentialPreflightTest(unittest.TestCase):
    def test_cloud_models_are_checked_once_before_processing(self):
        settings = configured(cloudru_api_key="cloud-test", versions_provider="cloudru:GigaChat/other")
        with (
            patch.object(CloudRuClient, "get_json", return_value={"data": [
                {"id": settings.cloudru_model}, {"id": "GigaChat/other"},
            ]}) as get,
            patch.object(CloudRuClient, "_probe_model") as probe,
        ):
            check_providers(settings, require_keys=True)
        get.assert_called_once()
        self.assertCountEqual([c.args[0] for c in probe.call_args_list], [settings.cloudru_model, "GigaChat/other"])
        with (
            patch.object(CloudRuClient, "get_json", return_value={"data": [{"id": settings.cloudru_model}]}),
            self.assertRaisesRegex(LlmConfigurationError, "GigaChat/other"),
        ):
            check_providers(settings, require_keys=True)

    def test_missing_or_whitespace_cloud_key_is_rejected(self):
        for key in ("", " \t"):
            with self.subTest(key_present=bool(key)), self.assertRaisesRegex(ValueError, "CLOUDRU_API_KEY"):
                check_providers(configured(cloudru_api_key=key), stages=("author_names",), require_keys=True)

    def test_openrouter_cannot_use_the_cloud_key(self):
        settings = configured(llm_provider="openrouter", cloudru_api_key="cloud-test", openrouter_api_key="  ")
        with self.assertRaisesRegex(ValueError, "OPENROUTER_API_KEY"):
            check_providers(settings, stages=("link_relevance",), require_keys=True)

    def test_selected_http_provider_needs_only_its_own_key(self):
        for settings in (
            configured(cloudru_api_key="cloud-test"),
            configured(llm_provider="openrouter", openrouter_api_key="or-test"),
        ):
            with (
                self.subTest(provider=settings.llm_provider),
                patch.object(CloudRuClient, "get_json", return_value={"data": [{"id": settings.cloudru_model}]}),
                patch.object(CloudRuClient, "_probe_model") as probe,
                patch("requests.sessions.Session.request") as request,
            ):
                check_providers(settings, require_keys=True)
                request.assert_not_called()
                self.assertEqual(probe.call_count, int(settings.llm_provider == "cloudru"))

    def test_unselected_stage_does_not_require_its_key(self):
        settings = configured(cloudru_api_key="cloud-test", versions_provider="openrouter")
        with (
            patch.object(CloudRuClient, "get_json", return_value={"data": [{"id": settings.cloudru_model}]}),
            patch.object(CloudRuClient, "_probe_model") as probe,
        ):
            check_providers(settings, stages=("link_relevance", "author_names"), require_keys=True)
        probe.assert_called_once_with(settings.cloudru_model)
        with self.assertRaisesRegex(ValueError, "OPENROUTER_API_KEY"):
            check_providers(settings, stages=("versions",), require_keys=True)

    def test_disabled_person_resolution_does_not_require_its_http_key(self):
        settings = configured(person_resolution_enabled=False, person_resolution_provider="openrouter")
        check_providers(settings, stages=("person_resolution",), require_keys=True)

    def test_disabled_person_resolution_does_not_require_its_cli(self):
        settings = configured(person_resolution_enabled=False, person_resolution_provider="codex:test")
        with patch("pauk.sources.llm.shutil.which", return_value=None):
            check_providers(settings, stages=("person_resolution",), require_keys=True)

    def test_syntax_only_preflight_preserves_offline_use(self):
        check_providers(configured())
        with self.assertRaises(ValueError):
            check_providers(configured(author_names_provider="misspelled"))

    def test_cli_preflight_requires_no_http_key(self):
        with patch("pauk.sources.llm.shutil.which", return_value="/bin/claude"):
            check_providers(configured(llm_provider="claude:test"), stages=("author_names",), require_keys=True)


class FullCollectionPreflightTest(unittest.TestCase):
    def test_public_catalog_does_not_authorize_collection_or_expose_a_rejected_key(self):
        settings = configured(cloudru_api_key="cloud-secret", person_resolution_provider="cloudru:restricted")
        requests_seen = []

        def send(request, **kwargs):
            requests_seen.append(request)
            response = requests.Response()
            response.status_code = 200
            if request.method == "GET":
                body = {"data": [{"id": settings.cloudru_model}, {"id": "restricted"}]}
            elif json.loads(request.body)["model"] == "restricted":
                response.status_code = 400
                body = {"error": {"message": "invalid api key secret: cloud-secret"}}
            else:
                body = {"choices": [{"message": {"content": None}, "finish_reason": "length"}]}
            response._content = json.dumps(body).encode()
            return response

        parser = cli._build_parser()
        stderr = io.StringIO()
        with (
            patch.object(cli, "settings", settings),
            patch.object(cli, "get_mongo_client") as mongo,
            patch("requests.Session.send", side_effect=send),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as exc,
        ):
            cli._dispatch(parser.parse_args(["run", "--work", "W1"]), parser)
        self.assertEqual(exc.exception.code, 2)
        mongo.assert_not_called()
        self.assertIn("restricted", stderr.getvalue())
        self.assertNotIn("cloud-secret", stderr.getvalue())
        self.assertEqual([r.method for r in requests_seen], ["GET", "POST", "POST"])
        for request in requests_seen[1:]:
            self.assertEqual(request.url, f"{settings.cloudru_base_url}/chat/completions")
            self.assertEqual(request.headers["Authorization"], "Bearer cloud-secret")
            body = json.loads(request.body)
            self.assertEqual(body["max_completion_tokens"], 1)
            self.assertNotIn("max_tokens", body)
            self.assertNotIn("cloud-secret", str(body))
            self.assertNotIn("W1", str(body))

    def test_cli_checks_cloud_models_once_per_run_before_opening_mongo(self):
        settings = configured(cloudru_api_key="cloud-test")
        parser = cli._build_parser()
        args = parser.parse_args(["run", "--work", "W1"])
        with (
            patch.object(cli, "settings", settings),
            patch.object(cli, "get_mongo_client", return_value=mongomock.MongoClient()) as mongo,
            patch.object(PipelineRunner, "_run", return_value={"raw_works": 1}) as collect,
            patch.object(CloudRuClient, "get_json", side_effect=[
                {"data": [{"id": settings.cloudru_model}]}, {"data": []},
            ]) as models,
            patch.object(CloudRuClient, "_probe_model") as probe,
            patch("requests.Session.send", side_effect=AssertionError("Unexpected network request")),
        ):
            cli._dispatch(args, parser)
            models.assert_called_once_with(f"{settings.cloudru_base_url.rstrip('/')}/models", retries=0)
            probe.assert_called_once_with(settings.cloudru_model)
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                cli._dispatch(args, parser)
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(models.call_count, 2)
        probe.assert_called_once_with(settings.cloudru_model)
        mongo.assert_called_once()
        collect.assert_called_once()
        progress = collect.call_args.args[1]
        self.assertIsInstance(progress, cli.ProgressRecord)
        self.assertEqual(collect.call_args.kwargs["check_cancel"], progress.check_cancel)

    def test_worker_checks_cloud_models_once_through_runner(self):
        settings = configured(cloudru_api_key="cloud-test")
        payload = SimpleNamespace(work_id="W1", group="new-run", source="openalex")
        with (
            patch.object(CloudRuClient, "get_json", return_value={"data": [{"id": settings.cloudru_model}]}) as models,
            patch.object(PipelineRunner, "_run", return_value={"raw_works": 1}) as collect,
            patch.object(CloudRuClient, "_probe_model") as probe,
            patch("requests.Session.send", side_effect=AssertionError("Unexpected network request")),
        ):
            stop = MagicMock(return_value=False)
            result = worker._collect(settings, mongomock.MongoClient().db, payload, stop, MagicMock())
            check_cancel = collect.call_args.kwargs["check_cancel"]
            check_cancel()
            stop.return_value = True
            with self.assertRaises(worker.Cancelled):
                check_cancel()
        self.assertEqual(result, {"raw_works": 1})
        models.assert_called_once_with(f"{settings.cloudru_base_url.rstrip('/')}/models", retries=0)
        probe.assert_called_once_with(settings.cloudru_model)

    def test_missing_key_stops_before_lock_collection_or_database_mutation(self):
        db = mongomock.MongoClient().pauk_test
        db.persons.insert_one({"_id": "P1", "name": "Existing person", "processing": {"author_names": "completed"}})
        db.raw.insert_one({"_id": "R1", "payload": {"title": "Existing work"}})
        before = {name: list(db[name].find()) for name in db.list_collection_names()}
        runner = PipelineRunner(configured(), "new-run", db)
        with (
            patch("pauk.pipeline.runner.held") as held,
            patch.object(runner, "_run") as collect,
            self.assertRaisesRegex(ValueError, "CLOUDRU_API_KEY"),
        ):
            runner.run(WorkSelector("W1"))
        held.assert_not_called()
        collect.assert_not_called()
        after = {name: list(db[name].find()) for name in db.list_collection_names()}
        self.assertEqual(after, before)

    def test_collection_does_not_validate_unrelated_versions_override(self):
        settings = configured(cloudru_api_key="cloud-test", versions_provider="openrouter")
        runner = PipelineRunner(settings, "new-run", mongomock.MongoClient().pauk_test)
        with (
            patch("pauk.pipeline.runner.held"),
            patch.object(runner, "_run", return_value={"raw_works": 1}) as collect,
            patch.object(CloudRuClient, "get_json", return_value={
                "data": [{"id": settings.cloudru_model}],
            }) as models,
            patch.object(CloudRuClient, "_probe_model") as probe,
            patch("requests.Session.send", side_effect=AssertionError("Unexpected network request")),
        ):
            check_cancel = MagicMock()
            self.assertEqual(runner.run(WorkSelector("W1"), check_cancel=check_cancel), {"raw_works": 1})
        collect.assert_called_once()
        self.assertIs(collect.call_args.kwargs["check_cancel"], check_cancel)
        models.assert_called_once_with(f"{settings.cloudru_base_url.rstrip('/')}/models", retries=0)
        probe.assert_called_once_with(settings.cloudru_model)


class VersionCommandPreflightTest(unittest.TestCase):
    def test_version_link_checks_models_once_from_cli_or_api_and_stays_offline_without_llm(self):
        settings = configured(cloudru_api_key="cloud-test")
        parser = cli._build_parser()
        for via_cli in (True, False):
            for llm in (True, False):
                with (
                    self.subTest(via_cli=via_cli, llm=llm),
                    patch.object(cli, "settings", settings),
                    patch.object(cli, "get_mongo_client", return_value=mongomock.MongoClient()),
                    patch.object(version_link, "audited_client"),
                    patch.object(version_link, "find_version_candidates") as find,
                    patch.object(version_link, "_link_locked", return_value={}),
                    patch.object(CloudRuClient, "get_json", return_value={"data": [{"id": settings.cloudru_model}]}) as models,
                    patch.object(CloudRuClient, "_probe_model") as probe,
                    patch("requests.Session.send", side_effect=AssertionError("Unexpected network request")),
                ):
                    if via_cli:
                        args = ["versions", "link"] + (["--llm"] if llm else [])
                        cli._dispatch(parser.parse_args(args), parser)
                    else:
                        version_link.run_version_link(settings, mongomock.MongoClient().db, llm=llm)
                    self.assertEqual(models.call_count, int(llm))
                    self.assertEqual(probe.call_count, int(llm))
                    self.assertEqual(find.call_count, int(llm))

    def test_preflight_validates_only_stages_the_command_will_use(self):
        cases = (
            (["run", "--work", "W1"], ("link_relevance", "author_names", "person_resolution")),
            (["enrich", "author_names", "--group", "sample"], ("author_names",)),
            (["enrich", "dedup", "--group", "sample"], ("person_resolution",)),
            (["enrich", "crossref", "--group", "sample"], ()),
            (["dedup", "graph"], ("person_resolution",)),
            (["versions", "link", "--llm"], ("versions",)),
        )
        parser = cli._build_parser()
        for arguments, expected in cases:
            with self.subTest(arguments=arguments):
                self.assertEqual(cli._requested_llm_stages(parser.parse_args(arguments)), expected)

    def test_only_llm_version_mode_is_an_llm_command(self):
        for command in ("run", "enrich", "dedup"):
            with self.subTest(command=command):
                self.assertTrue(cli._uses_llm(SimpleNamespace(command=command)))
        self.assertTrue(cli._uses_llm(SimpleNamespace(command="versions", versions_command="link", llm=True)))
        self.assertFalse(cli._uses_llm(SimpleNamespace(command="versions", versions_command="link", llm=False)))
        self.assertFalse(cli._uses_llm(SimpleNamespace(command="versions", versions_command="report")))
        self.assertFalse(cli._uses_llm(SimpleNamespace(command="collect")))

    def test_versions_llm_validates_only_its_provider_before_work(self):
        settings = configured(versions_provider="openrouter", openrouter_api_key="or-test")
        args = cli._build_parser().parse_args(["versions", "link", "--llm"])
        with (
            patch.object(cli, "settings", settings),
            patch.object(cli, "check_providers", wraps=check_providers) as check,
            patch.object(cli, "_cmd_versions") as run,
        ):
            cli._dispatch(args, cli._build_parser())
        check.assert_called_once_with(settings, stages=("versions",), require_keys=True)
        run.assert_called_once_with(args)

    def test_versions_without_llm_stays_offline_with_unusable_provider(self):
        settings = configured(versions_provider="misspelled")
        for command in (["versions", "link"], ["versions", "report"]):
            with self.subTest(command=command):
                parser = cli._build_parser()
                args = parser.parse_args(command)
                with (
                    patch.object(cli, "settings", settings),
                    patch.object(cli, "check_providers") as check,
                    patch.object(cli, "_cmd_versions") as run,
                ):
                    cli._dispatch(args, parser)
                check.assert_not_called()
                run.assert_called_once_with(args)

    def test_missing_versions_key_fails_before_graph_or_database_work(self):
        parser = cli._build_parser()
        args = parser.parse_args(["versions", "link", "--llm"])
        with (
            patch.object(cli, "settings", configured()),
            patch.object(cli, "_cmd_versions") as run,
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as error,
        ):
            cli._dispatch(args, parser)
        self.assertEqual(error.exception.code, 2)
        run.assert_not_called()

    def test_versions_llm_installs_termination_handler(self):
        for arguments, expected in ((["versions", "link", "--llm"], 1), (["versions", "link"], 0)):
            with (
                self.subTest(arguments=arguments),
                patch("sys.argv", ["pauk", *arguments]),
                patch.object(cli, "configure_logging"),
                patch.object(cli, "_dispatch"),
                patch.object(cli, "_interrupt_on_termination") as hook,
            ):
                cli.main()
            self.assertEqual(hook.call_count, expected)

    def test_interrupt_stops_subscription_children_and_resets_stop_flag(self):
        calls = []
        with (
            patch("sys.argv", ["pauk", "versions", "link", "--llm"]),
            patch.object(cli, "configure_logging"),
            patch.object(cli, "_interrupt_on_termination"),
            patch.object(cli, "_dispatch", side_effect=KeyboardInterrupt),
            patch.object(cli, "kill_running_clis", side_effect=lambda: calls.append("kill")),
            patch.object(cli, "resume_clis", side_effect=lambda: calls.append("resume")),
            self.assertRaises((KeyboardInterrupt, SystemExit)),
        ):
            cli.main()
        self.assertEqual(calls, ["kill", "resume"])


class DirectStageCredentialTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().pauk_test
        self.prepared = PreparedStore(self.db, "sample")
        self.raw = RawStore(self.db, "sample")

    def snapshot(self):
        return {name: list(self.db[name].find()) for name in self.db.list_collection_names()}

    def test_links_missing_key_leaves_pending_rows_untouched(self):
        self.prepared.write_models("publications", [Publication(id="W1", title="Existing work")])
        self.prepared.write_models(
            "repo_links",
            [
                RepoLink(publication_id="W1", links=[CodeLink(url="https://github.com/lab/repo")]),
            ],
        )
        before = self.snapshot()
        with patch("requests.sessions.Session.request") as request, self.assertRaises(LlmConfigurationError):
            LinkRelevanceStage(self.prepared, self.raw, config=configured()).run()
        self.assertEqual(self.snapshot(), before)
        request.assert_not_called()

    def test_links_without_pending_work_do_not_require_a_key(self):
        self.prepared.write_models("publications", [Publication(id="W1", title="Existing work")])
        with patch("requests.sessions.Session.request") as request:
            self.assertEqual(
                LinkRelevanceStage(self.prepared, self.raw, config=configured()).run(), {"publications": 0}
            )
        request.assert_not_called()

    def test_links_offline_finalization_needs_no_key_or_client(self):
        cases = (
            ([CodeLink(url="https://github.com/lab/repo", is_relevant=True, llm_confidence=0.9,
                       llm_reason="saved answer")], False),
            ([CodeLink(url="https://github.com/lab/repo", is_relevant=True)], True),
            ([CodeLink(url="https://github.com/lab/repo", is_relevant=True, llm_confidence=1.0,
                       llm_reason="repository_archived_by_this_deposit")], True),
            ([CodeLink(url="https://github.com/lab/repo", occurrences=[LinkOccurrence(
                candidate_urls=["https://github.com/lab/repo", "https://github.com/lab/repo-long"],
            )])], True),
            ([], False),
        )
        for links, force in cases:
            with self.subTest(links=links, force=force):
                self.prepared.write_models("publications", [Publication(id="W1", title="Updated title")])
                self.prepared.write_models("repo_links", [RepoLink(publication_id="W1", links=links)])
                with (
                    patch("pauk.pipeline.stages.link_relevance.llm_client") as factory,
                    patch("requests.Session.send", side_effect=AssertionError("Unexpected HTTP request")),
                ):
                    result = LinkRelevanceStage(self.prepared, self.raw, config=configured(), force=force).run()
                factory.assert_not_called()
                self.assertEqual(result, {"publications": 1})
                [saved] = self.prepared.read_models("publications", Publication)
                expected = ProcessingStatus.COMPLETED if links else ProcessingStatus.COMPLETED_EMPTY
                self.assertEqual(saved.processing["link_relevance"].status, expected)

    def test_links_refresh_without_key_preserves_all_existing_verdicts(self):
        for cause in ("force", "link_title", "publication_title"):
            with self.subTest(cause=cause):
                previous_key = relevance_title_key("Previous title")
                state = {"link_relevance": ProcessingState(
                    status=ProcessingStatus.COMPLETED, request_key=f"{previous_key}:old-evidence",
                )} if cause == "publication_title" else {}
                pub = Publication(id="W1", title="Updated title", has_code=True,
                                  code_url='["https://github.com/lab/repo"]', _processing=state)
                link = CodeLink(url="https://github.com/lab/repo", is_relevant=True,
                                llm_confidence=0.9, llm_reason="saved answer",
                                llm_title_key=previous_key if cause == "link_title" else None)
                self.prepared.write_models("publications", [pub])
                self.prepared.write_models("repo_links", [RepoLink(publication_id="W1", links=[link])])
                before = self.snapshot()
                with (
                    patch("requests.Session.send", side_effect=AssertionError("Unexpected HTTP request")),
                    self.assertRaisesRegex(LlmConfigurationError, "CLOUDRU_API_KEY"),
                ):
                    LinkRelevanceStage(self.prepared, self.raw, config=configured(), force=cause == "force").run()
                self.assertEqual(self.snapshot(), before)

    def test_mixed_cached_and_pending_links_fail_before_any_publication_is_written(self):
        self.prepared.write_models("publications", [Publication(id="cached", title="Cached"),
                                                     Publication(id="pending", title="Pending")])
        self.prepared.write_models("repo_links", [
            RepoLink(publication_id="cached", links=[CodeLink(url="https://github.com/lab/cached", is_relevant=True)]),
            RepoLink(publication_id="pending", links=[CodeLink(url="https://github.com/lab/pending")]),
        ])
        before = self.snapshot()
        with self.assertRaisesRegex(LlmConfigurationError, "CLOUDRU_API_KEY"):
            LinkRelevanceStage(self.prepared, self.raw, config=configured()).run()
        self.assertEqual(self.snapshot(), before)

    def test_links_recheck_credentials_on_fresh_evidence_before_prepare_writes(self):
        self.prepared.write_models("publications", [Publication(id="W1", title="Existing")])
        cached = RepoLink(publication_id="W1", links=[CodeLink(url="https://github.com/lab/repo", is_relevant=True)])
        self.prepared.write_models("repo_links", [cached])
        fresh = RepoLink(publication_id="W1", links=[CodeLink(url="https://github.com/lab/new")])
        before = self.snapshot()
        stage = LinkRelevanceStage(self.prepared, self.raw, config=configured())
        with (
            patch.object(stage, "_current_links", return_value=fresh),
            self.assertRaisesRegex(LlmConfigurationError, "CLOUDRU_API_KEY"),
        ):
            stage._prepare("W1")
        self.assertEqual(self.snapshot(), before)

    def test_links_authentication_failure_does_not_create_a_failed_verdict(self):
        self.prepared.write_models("publications", [Publication(id="W1", title="Existing work")])
        self.prepared.write_models(
            "repo_links",
            [
                RepoLink(publication_id="W1", links=[CodeLink(url="https://github.com/lab/repo")]),
            ],
        )
        before_publications = list(self.prepared.read_models("publications", Publication))
        before_links = list(self.prepared.read_models("repo_links", RepoLink))
        with (
            patch.object(CloudRuClient, "chat_json", side_effect=LlmConfigurationError("HTTP 401")) as request,
            self.assertRaisesRegex(LlmConfigurationError, "401"),
        ):
            LinkRelevanceStage(self.prepared, self.raw, config=configured(cloudru_api_key="invalid-test")).run()
        [saved] = self.prepared.read_models("publications", Publication)
        self.assertEqual(saved.model_dump(exclude={"processing"}), before_publications[0].model_dump(exclude={"processing"}))
        self.assertEqual(saved.processing["link_relevance"].status, "failed")
        self.assertEqual(list(self.prepared.read_models("repo_links", RepoLink)), before_links)
        request.assert_called_once()

    def test_author_names_missing_key_preserves_people_and_processing_status(self):
        with TemporaryDirectory() as directory:
            settings = configured(data_dir=Path(directory), author_names_concurrency=1)
            settings.static_dir.mkdir(parents=True)
            (settings.static_dir / "russian_names.csv").write_text(
                "name_ru,surname,name,patronymic,degree\n", encoding="utf-8"
            )
            self.prepared.write_models(
                "persons", [Person(id="A1", openalex_id="A1", name_raw="Ivan Petrov", is_itmo=False)]
            )
            before = self.snapshot()
            with patch("requests.sessions.Session.request") as request, self.assertRaises(LlmConfigurationError):
                AuthorNamesStage(self.prepared, self.raw, config=settings).run()
            self.assertEqual(self.snapshot(), before)
            request.assert_not_called()

    def test_dedup_without_key_rejects_uncached_work_without_creating_review_or_error_logs(self):
        resolver = ResolutionModels(configured(), self.db, "sample")
        evidence = PairEvidence(person_a="A1", name_a="Ivan Petrov", person_b="A2", name_b="I. Petrov")
        before = self.snapshot()
        with patch("requests.sessions.Session.request") as request, self.assertRaises(LlmConfigurationError):
            resolver.first_many([(1, evidence)])
        self.assertEqual(self.snapshot(), before)
        request.assert_not_called()

    def test_dedup_cached_verdict_remains_usable_without_key(self):
        evidence = PairEvidence(person_a="A1", name_a="Ivan Petrov", person_b="A2", name_b="I. Petrov")
        seeded = ResolutionModels(configured(cloudru_api_key="cloud-test"), self.db, "sample")
        answer = {"results": [{"id": 7, "duplicate": True, "confidence": 0.9, "reason": "same"}]}
        with patch.object(CloudRuClient, "chat_json", return_value=answer):
            self.assertTrue(seeded.first_many([(7, evidence)])[7].duplicate)
        offline = ResolutionModels(configured(), self.db, "sample")
        with patch.object(CloudRuClient, "chat_json", side_effect=AssertionError("unexpected model request")):
            self.assertTrue(offline.first_many([(19, evidence)])[19].duplicate)

    def test_dedup_cache_only_miss_stays_offline(self):
        resolver = ResolutionModels(configured(), self.db, "sample", cache_only=True)
        evidence = PairEvidence(person_a="A1", name_a="Ivan Petrov", person_b="A2", name_b="I. Petrov")
        before = self.snapshot()
        with patch.object(CloudRuClient, "chat_json", side_effect=AssertionError("unexpected model request")):
            self.assertEqual(resolver.first_many([(7, evidence)]), {7: None})
        self.assertEqual(self.snapshot(), before)


class HttpAuthenticationFailureTest(unittest.TestCase):
    def test_invalid_key_stops_mid_run_but_echoed_input_is_not_an_auth_error(self):
        client = CloudRuClient(5, "cloud-secret", "test")
        for status, body in (
            (400, {"error": {"message": "invalid api key secret cloud-secret"}}),
            (200, {"error": "invalid api key secret cloud-secret"}),
            (400, {"message": "Invalid API Key"}),
        ):
            response = requests.Response()
            response.status_code = status
            response._content = json.dumps(body).encode()
            with self.subTest(status=status), patch.object(client.session, "post", return_value=response):
                with self.assertRaisesRegex(LlmConfigurationError, f"HTTP {status}"):
                    client.chat_json("prompt")
                self.assertNotIn("cloud-secret", str(client.last_response))
        response = requests.Response()
        response.status_code = 400
        response._content = b'{"error":{"message":"input too long cloud-secret","metadata":{"input":"invalid api key"}}}'
        with patch.object(client.session, "post", return_value=response):
            self.assertIsNone(client.chat_json("prompt"))
        self.assertNotIn("cloud-secret", str(client.last_response))

    def test_openrouter_content_block_is_a_record_failure(self):
        for error in (
            {"code": 403, "message": "Request blocked by content filter"},
            {"code": 403, "message": "Provider rejected request", "metadata": {"error_type": "refusal"}},
            {"code": 403, "message": "Provider rejected request", "metadata": {"error_type": "content_policy_violation"}},
        ):
            with self.subTest(error=error):
                client = OpenRouterClient(5, "router-secret", "test/model")
                blocked = MagicMock(status_code=403, headers={})
                blocked.json.return_value = {"error": error}
                blocked.raise_for_status.side_effect = requests.HTTPError(response=blocked)
                allowed = MagicMock(status_code=200, headers={})
                allowed.json.return_value = {"choices": [{"message": {"content": '{"ok": true}'}}]}
                with patch.object(client.session, "post", side_effect=[blocked, allowed]) as post:
                    self.assertIsNone(client.chat_json("blocked prompt"))
                    self.assertEqual(client.last_error, "HTTP 403")
                    self.assertEqual(client.chat_json("safe prompt"), {"ok": True})
                self.assertEqual(post.call_count, 2)

    def test_openrouter_access_denied_stops_run(self):
        client = OpenRouterClient(5, "router-secret", "test/model")
        denied = MagicMock(status_code=403, headers={})
        denied.json.return_value = {"error": {"code": 403, "message": "Request blocked: spending limit reached"}}
        denied.raise_for_status.side_effect = requests.HTTPError(response=denied)
        with patch.object(client.session, "post", return_value=denied), self.assertRaises(LlmConfigurationError):
            client.chat_json("prompt")

    def test_repeated_bad_requests_stop_after_threshold(self):
        client = CloudRuClient(5, "cloud-secret", "GigaChat/test")
        bad = MagicMock(status_code=422, headers={})
        bad.json.return_value = {"error": {"message": "invalid request"}}
        bad.raise_for_status.side_effect = requests.HTTPError(response=bad)
        with patch.object(client.session, "post", return_value=bad) as post:
            for _ in range(19):
                self.assertIsNone(client.chat_json("prompt"))
            with self.assertRaisesRegex(LlmConfigurationError, "20 consecutive"):
                client.chat_json("prompt")
        self.assertEqual(post.call_count, 20)

    def test_rejected_credentials_stop_after_one_request_without_disclosing_key(self):
        for status in (401, 403):
            with self.subTest(status=status):
                client = CloudRuClient(5, "cloud-secret", "GigaChat/test")
                response = MagicMock(status_code=status, headers={})
                response.json.return_value = {"error": {"message": "key cloud-secret rejected"}}
                response.raise_for_status.side_effect = requests.HTTPError(response=response)
                with (
                    patch.object(client.session, "post", return_value=response) as post,
                    self.assertRaises(LlmConfigurationError) as error,
                ):
                    client.chat_json("prompt")
                post.assert_called_once()
                self.assertNotIn("cloud-secret", str(error.exception))

    def test_network_failure_still_returns_none_after_bounded_retries(self):
        client = CloudRuClient(5, "cloud-secret", "GigaChat/test")
        with patch.object(client.session, "post", side_effect=requests.Timeout) as post, patch.object(client, "_wait"):
            self.assertIsNone(client.chat_json("prompt"))
        self.assertEqual(post.call_count, 3)
