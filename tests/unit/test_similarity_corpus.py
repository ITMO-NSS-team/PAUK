import base64
import json
import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from pauk.cli import _build_parser, _dispatch
from pauk.models import Repository
from pauk.pipeline.stages.repositories import RepositoriesStage
from pauk.settings import Settings
from pauk.similarity.corpus import collect
from pauk.similarity.documents import CLEANER_VERSION, prepare_document
from pauk.sources.base import HttpRequestError
from pauk.sources.github import MAX_README_BYTES, GitHubClient, Readme
from pauk.storage.readme import cached_readme, store_readme


def contents(body=b"Converts documents to text.", path=".github/README.rst"):
    return {"path": path, "sha": "a" * 40, "size": len(body),
            "content": base64.encodebytes(body).decode(), "encoding": "base64"}


class GitHubReadmeTests(unittest.TestCase):
    def graphql_client(self, *, has_readme=True):
        client = GitHubClient(5, token="test")
        self.addCleanup(client.session.close)
        client.get_json = Mock(return_value=contents())
        node = {"fullDatabaseId": "123", "name": "repo", "url": "https://github.com/lab/repo",
                "owner": {"login": "lab", "url": "https://github.com/lab", "__typename": "Organization"},
                "stargazerCount": 0, "forkCount": 0, "isArchived": False, "isFork": False,
                "repositoryTopics": {"nodes": []}, "readme0": {"id": "blob"} if has_readme else None}
        client.request_json = Mock(return_value={"data": {"item0": node}})
        client.prefetch_repositories([("lab", "repo")])
        return client

    def test_graphql_enrichment_keeps_batch_fast_path_and_preserves_existing_readme_bytes(self):
        with TemporaryDirectory() as folder:
            settings = Settings(data_dir=Path(folder))
            url = "https://github.com/lab/repo"
            prior = Readme(status="available", path="docs/README.md", sha="a" * 40,
                           body=b"This project extracts acoustic features from audio recordings.")
            store_readme(settings.cache_dir / "readmes", url, prior)
            client = self.graphql_client()
            repo = Repository(id="old", name="repo", url=url)
            stage = RepositoriesStage(Mock(), Mock(), config=settings)
            availability, error = stage._enrich_repository(client, repo, "LAB", "REPO", url, {}, None, set())
            self.assertEqual((availability, error), ("available", None))
            self.assertTrue(repo.has_readme)
            self.assertEqual(repo.processing["repositories"].status.value, "completed")
            self.assertEqual(cached_readme(settings.cache_dir / "readmes", url), prior)
            client.get_json.assert_not_called()
            client.request_json.assert_called_once()

    def test_corpus_backfills_text_when_graphql_only_supplied_presence(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            client = self.graphql_client()
            callback = Mock()
            self.assertTrue(client.has_readme("LAB", "REPO", on_result=callback))
            callback.assert_not_called()
            client.get_json.assert_not_called()
            snapshot = root / "snapshot.json"
            snapshot.write_text(json.dumps({"repositories": [{"id": "repo", "url": "https://github.com/lab/repo"}]}),
                                encoding="utf-8")
            result = collect(snapshot, root / "corpus", root / "readmes", client)
            self.assertEqual(result["prepared"], 1)
            client.get_json.assert_called_once_with("https://api.github.com/repos/lab/repo/readme")
            client.request_json.assert_called_once()
            self.assertEqual(cached_readme(root / "readmes", "https://github.com/lab/repo").body,
                             b"Converts documents to text.")

    def test_graphql_readme_miss_uses_rest_and_caches_its_actual_result(self):
        for response in (contents(), contents(b""), HttpRequestError("GET", "readme", status_code=404)):
            with self.subTest(response=response):
                client = self.graphql_client(has_readme=False)
                if isinstance(response, HttpRequestError):
                    client.get_json.side_effect = response
                else:
                    client.get_json.return_value = response
                callback = Mock()
                self.assertEqual(client.has_readme("lab", "repo", on_result=callback), not isinstance(response, HttpRequestError))
                callback.assert_called_once()
                self.assertEqual(callback.call_args.args[0].status,
                                 "missing" if isinstance(response, HttpRequestError) else "available" if response["size"] else "empty")
                client.get_json.assert_called_once_with("https://api.github.com/repos/lab/repo/readme")

    def setUp(self):
        self.client = GitHubClient(5)
        self.addCleanup(self.client.session.close)
        self.client.get_json = Mock()

    def test_enrichment_caches_the_same_response_under_canonical_url(self):
        with TemporaryDirectory() as folder:
            settings = Settings(data_dir=Path(folder))
            stage = RepositoriesStage(Mock(), Mock(), config=settings)
            url = "https://github.com/lab/new"
            repo = Repository(id="old", name="old", url="https://github.com/lab/old")
            self.client.get_json.side_effect = [{"html_url": url, "name": "new"}, contents()]
            availability, _ = stage._enrich_repository(self.client, repo, "lab", "old", repo.url, {}, None, set())
            self.assertEqual(availability, "available")
            self.assertTrue(repo.has_readme)
            self.assertEqual(self.client.get_json.call_count, 2)
            readme = cached_readme(settings.cache_dir / "readmes", url)
            self.assertEqual(readme.body, b"Converts documents to text.")
            self.assertEqual(readme.path, ".github/README.rst")
            snapshot = Path(folder) / "snapshot.json"
            snapshot.write_text(json.dumps({"repositories": [{"id": "new", "url": url}]}), encoding="utf-8")
            results = collect(snapshot, Path(folder) / "out", settings.cache_dir / "readmes", self.client)
            self.assertEqual(results["prepared"], 1)
            self.assertEqual(self.client.get_json.call_count, 2)

    def test_exists_even_when_empty_omitted_invalid_or_too_large(self):
        for payload, status in [(contents(b""), "empty"), (dict(contents(), encoding="none"), "unavailable"),
                                (dict(contents(), content="!"), "invalid"),
                                (dict(contents(), size=MAX_README_BYTES + 1), "too_large")]:
            with self.subTest(status=status):
                self.client.get_json.return_value = payload
                save = Mock()
                self.assertTrue(self.client.has_readme("lab", "repo", on_result=save))
                self.assertEqual(save.call_args.args[0].status, status)

    def test_only_readme_404_means_missing(self):
        for code in (404, 403, 429, 502):
            with self.subTest(code=code):
                self.client.get_json.side_effect = HttpRequestError("GET", "https://api.github.com", status_code=code)
                if code == 404:
                    self.assertFalse(self.client.has_readme("lab", "repo"))
                else:
                    with self.assertRaises(HttpRequestError):
                        self.client.has_readme("lab", "repo")

    def test_cache_error_preserves_presence(self):
        self.client.get_json.return_value = contents()
        with self.assertLogs("pauk.sources.github", level="WARNING"):
            self.assertTrue(self.client.has_readme("lab", "repo", on_result=Mock(side_effect=OSError("full"))))
        self.client.get_json.assert_called_once()

    def test_only_explicit_backfill_fetches_missing_inline_bytes(self):
        inline = dict(contents(), content="", encoding="none")
        self.client.get_json.side_effect = [inline, contents()]
        result = self.client.get_readme_result("lab", "repo", allow_blob=True)
        self.assertEqual(result.body, b"Converts documents to text.")
        self.assertEqual(self.client.get_json.call_args.args[0], "https://api.github.com/repos/lab/repo/git/blobs/" + inline["sha"])

    def test_blob_metadata_mismatch_does_not_label_other_bytes_with_requested_sha(self):
        inline = dict(contents(), content="", encoding="none")
        self.client.get_json.side_effect = [inline, dict(contents(), sha="b" * 40)]
        self.assertEqual(self.client.get_readme_result("lab", "repo", allow_blob=True).status, "invalid")


class DocumentTests(unittest.TestCase):
    def test_formats_keep_function_and_remove_boilerplate_with_provenance(self):
        feature = "Преобразует таблицы в текст."
        fixtures = [
            ("README.md", ["[![Code coverage](https://img.shields.io/x)](https://codecov.io/x)",
                           feature, "# Installation", "pip install project", "~~~shell", "echo Hello world", "~~~",
                           "## Citation", "irrelevant journal title"]),
            ("README.rst", ["|docs| |build|", feature, "Contacts", "========", "Someone Smith, Team lead",
                            ".. |docs| image:: https://example.org/badge", "    :alt: Documentation Status"]),
            ("README.adoc", ["= Tool", "Alice Smith <alice@example.org>", "ifdef::env-github[]", feature,
                             "image::logo.png[Project Logo]", "[source,sh]", "----", "echo Hello world", "----"]),
            ("README", ["Please cite the following paper:", "@article{a,", " author={Someone Smith}}", feature]),
        ]
        for path, lines in fixtures:
            with self.subTest(path=path):
                parts, warning = prepare_document("", path, "\r\n".join(lines).encode())
                self.assertIsNone(warning)
                self.assertEqual([(f.text, f.line) for f in parts], [(feature, lines.index(feature) + 1)])

    def test_short_description_handles_absent_and_non_text_readmes(self):
        for body, warning in [(b"", None), (b"\xff", "non_utf8_readme"), (b"a\0b", "binary_readme")]:
            parts, actual = prepare_document("Extracts PDF tables", "", body)
            self.assertEqual(actual, warning)
            self.assertEqual([(part.source, part.text) for part in parts], [("description", "Extracts PDF tables")])
        self.assertEqual(prepare_document("Python library", "", b"")[0], [])

    def test_live_readme_patterns(self):
        # Small excerpts from the corpus smoke check capture each project's markup.
        fixtures = [
            ("README", "ZLIB DATA COMPRESSION LIBRARY", "ZLIB DATA COMPRESSION LIBRARY"),
            ("README.md", "# pdfplumber\nPlus: Table extraction and visual debugging.",
             "Table extraction and visual debugging"),
            (".github/README.rst", "|docs| |build|\n**Flexibility.** FEDOT can be used to automate\nContacts\n========\nSomeone, Team lead",
             "Flexibility. FEDOT can be used to automate"),
            ("README.adoc", "= Asciidoctor\nifndef::env-github[:icons: font]\n{url-project}[Asciidoctor] is a fast, open source, Ruby-based text processor",
             "Asciidoctor is a fast, open source, Ruby-based text processor"),
        ]
        for path, excerpt, expected in fixtures:
            with self.subTest(path=path):
                parts, _ = prepare_document("", path, excerpt.encode())
                self.assertEqual(len(parts), 1)
                self.assertIn(expected, parts[0].text)

    def test_citation_paragraph_and_inline_comment(self):
        text = "Please cite this paper:\nSome Journal of Technology, 2020\n\nMeasures snow <!-- note --> depth."
        parts, _ = prepare_document("", "README.md", text.encode())
        self.assertEqual([part.text for part in parts], ["Measures snow depth."])


class CorpusTests(unittest.TestCase):
    def test_overlapping_output_preserves_snapshot_and_readme_cache_before_network(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            snapshot = root / "manifest.json"
            snapshot.write_text('{"repositories": []}', encoding="utf-8")
            cache = root / "readmes"
            cache.mkdir()
            (cache / "sentinel.json").write_bytes(b"keep cache")
            before = {p.relative_to(root): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}
            client = Mock()
            for out in (root, snapshot, cache, cache / "corpus"):
                with self.subTest(out=out), self.assertRaisesRegex(ValueError, "separate"):
                    collect(snapshot, out, cache, client)
                self.assertEqual(before, {p.relative_to(root): p.read_bytes() if p.is_file() else None
                                          for p in root.rglob("*")})
            client.get_readme_result.assert_not_called()

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.snapshot = self.root / "snapshot.json"
        self.out = self.root / "out"
        self.cache = self.root / "cache" / "readmes"
        self.client = Mock()

    def snapshot_rows(self, rows):
        self.snapshot.write_text(json.dumps({"repositories": rows}), encoding="utf-8")

    def build(self, **kwargs):
        return collect(self.snapshot, self.out, self.cache, self.client, **kwargs)

    def test_positive_snapshot_rechecks_cached_404_and_reuses_recovered_bytes(self):
        url = "https://github.com/Org/Graphs.git"
        row = {"id": "graphs", "url": url, "has_readme": False}
        self.snapshot_rows([row])
        body = b"Use `<!--` for comments.\r\n\r\nThis tool analyzes generated graphs."
        recovered = Readme(status="available", path="README.md", body=body)
        self.client.get_readme_result.side_effect = [Readme(status="missing"), recovered]
        self.assertEqual(self.build()["missing"], 1)
        for flag in (False, None):
            self.snapshot_rows([{**row, "has_readme": flag}])
            self.assertEqual(self.build()["missing"], 1)
        self.client.get_readme_result.assert_called_once()
        self.snapshot_rows([{**row, "has_readme": True}])
        self.assertEqual(self.build()["prepared"], 1)
        self.assertEqual(cached_readme(self.cache, "https://github.com/org/graphs"), recovered)
        record = json.loads((self.out / "manifest.json").read_bytes())["repositories"][0]
        self.assertEqual(record["fragments"][-1], {"source": "readme", "line": 3,
                                                  "text": "This tool analyzes generated graphs."})
        self.assertEqual(self.build()["available"], 1)
        self.assertEqual(self.client.get_readme_result.call_count, 2)

    def test_disputed_missing_readme_can_be_retried_after_http_failure_or_another_404(self):
        url = "https://github.com/org/graphs"
        self.snapshot_rows([{"id": "graphs", "url": url, "has_readme": True, "description": "Analyze graphs"}])
        store_readme(self.cache, url, Readme(status="missing"))
        self.client.get_readme_result.side_effect = [HttpRequestError("GET", url, status_code=503),
                                              Readme(status="missing"), Readme(status="empty")]
        first = self.build()
        self.assertEqual((first["http_503"], first["prepared"]), (1, 1))
        self.assertEqual(self.build()["missing"], 1)
        self.assertEqual(self.build()["empty"], 1)
        self.assertEqual(self.build()["empty"], 1)
        self.assertEqual(self.client.get_readme_result.call_count, 3)

    def test_inconsistent_cached_status_and_body_are_refetched(self):
        url = "https://github.com/org/graphs"
        self.snapshot_rows([{"id": "graphs", "url": url}])
        self.client.get_readme_result.return_value = Readme(status="available", body=b"Analyze graphs")
        for entry in (Readme(status="available"), Readme(status="missing", body=b"Stale text")):
            with self.subTest(status=entry.status):
                store_readme(self.cache, url, entry)
                self.assertEqual(self.build()["prepared"], 1)
                self.assertEqual(cached_readme(self.cache, url), self.client.get_readme_result.return_value)

    def test_collect_keeps_description_after_commented_fence_eligible_for_index(self):
        from pauk.similarity.index import _metadata_texts, _read_corpus

        self.snapshot_rows([{"id": "graphs", "url": "https://github.com/org/graphs"}])
        body = b"<!--\n```\n-->\nThis tool analyzes generated graphs."
        self.client.get_readme_result.return_value = Readme(status="available", path="README.md", body=body)
        self.assertEqual(self.build()["prepared"], 1)
        manifest = json.loads((self.out / "manifest.json").read_bytes())
        row = manifest["repositories"][0]
        self.assertEqual(row["fragments"], [{"source": "readme", "text": "This tool analyzes generated graphs.", "line": 4}])
        self.assertIsNone(row["skip_reason"])
        self.assertEqual((self.out / row["readme"]["blob"]).read_bytes(), body)
        _, rows = _read_corpus(self.out / "manifest.json")
        documents, texts = _metadata_texts(rows)
        self.assertEqual(len(documents), len(rows))
        self.assertEqual([(doc.id, texts[doc.text_sha256]) for doc in documents],
                         [("graphs", "This tool analyzes generated graphs.")])

    def test_cli_old_snapshot_uses_body_despite_stale_flag_and_round_trips_bytes(self):
        self.snapshot_rows([{"id": "../opaque", "url": "https://github.com/Org/App.git", "has_readme": False}])
        body = b"Detects ice concentration.\r\n"
        self.client.get_readme_result.return_value = Readme(status="available", path="README.md", body=body)
        parser = _build_parser()
        args = parser.parse_args(["similarity", "collect", "--snapshot", str(self.snapshot), "--out", str(self.out)])
        with patch("pauk.cli.settings", Settings(data_dir=self.root)), patch("pauk.sources.github.GitHubClient", return_value=self.client):
            _dispatch(args, parser)
        self.client.get_readme_result.assert_called_once_with("org", "app", allow_blob=True)
        manifest = json.loads((self.out / "manifest.json").read_bytes())
        self.assertEqual(manifest["cleaner_version"], CLEANER_VERSION)
        record = manifest["repositories"][0]
        self.assertEqual(record["id"], "../opaque")
        self.assertEqual((self.out / record["readme"]["blob"]).read_bytes(), body)
        self.assertEqual(record["text_sha256"], sha256(record["text"].encode()).hexdigest())
        self.assertEqual(record["fragments"][0]["line"], 1)
        self.build()
        self.client.get_readme_result.assert_called_once()

    def test_interrupted_run_resumes_and_refresh_preserves_previous_version(self):
        self.snapshot_rows([{"id": i, "url": f"https://github.com/org/{i}"} for i in "ab"])
        missing = Readme(status="missing")
        self.client.get_readme_result.side_effect = [missing, KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            self.build()
        self.assertFalse((self.out / "manifest.json").exists())
        self.client.get_readme_result.side_effect = [missing]
        version = self.build()["version"]
        saved = self.out / "versions" / f"{version}.json"
        first = saved.read_bytes()
        self.client.get_readme_result.side_effect = [missing, Readme(status="available", body=b"Extracts text from PDFs")]
        self.assertNotEqual(version, self.build(refresh=True)["version"])
        self.assertEqual(saved.read_bytes(), first)

    def test_repeat_collection_repairs_corrupt_content_addressed_blob(self):
        self.snapshot_rows([{"id": "graphs", "url": "https://github.com/org/graphs"}])
        body = b"This tool analyzes generated graphs."
        self.client.get_readme_result.return_value = Readme(status="available", path="README.md", body=body)
        first = self.build()
        path = self.out / "blobs" / sha256(body).hexdigest()
        path.write_bytes(b"corrupt cached content")
        self.assertEqual(self.build(), first)
        self.assertEqual(path.read_bytes(), body)
        self.client.get_readme_result.assert_called_once()

    def test_transient_failure_retried_and_missing_url_uses_description(self):
        self.snapshot_rows([{"id": "a", "url": "https://github.com/org/a"},
                            {"id": "b", "description": "Converts printed text"}])
        self.client.get_readme_result.side_effect = [HttpRequestError("GET", "url", status_code=503), Readme(status="empty")]
        first = self.build()
        self.assertEqual((first["prepared"], first["http_503"], first["unsupported_url"]), (1, 1, 1))
        self.assertEqual(self.build()["empty"], 1)

    def test_conflicts_rejected_before_network(self):
        a = {"id": "a", "url": "https://github.com/org/a"}
        for b in (a, dict(a, id="b", url="https://www.github.com/Org/A.git")):
            self.snapshot_rows([a, b])
            with self.assertRaises(ValueError):
                self.build()
        self.client.get_readme_result.assert_not_called()
