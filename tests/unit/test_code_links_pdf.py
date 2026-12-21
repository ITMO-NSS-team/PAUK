import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock, patch

import fitz
import mongomock

from pauk.models import ClassificationStatus, CodeLink, LinkOccurrence, Publication, RepoLink
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.pipeline.stages.code_links import (
    CodeLinksStage,
    _collect_occurrences,
    _extract_pdf,
    _link_reference_contexts,
    _occurrences_in_text,
    _pdf_page_occurrences,
    _preserve_pdf_occurrences,
)
from pauk.pipeline.stages.link_relevance import LinkRelevanceStage
from pauk.settings import Settings
from pauk.storage import PdfStore, PreparedStore, RawStore


def _make_pdf_bytes(text: str) -> bytes:
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), text)
    try:
        return doc.tobytes()
    finally:
        doc.close()


def _make_pdf_with_duplicate_link_labels(uri: str, mixed_case: bool = False) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    first_line = "First here is unrelated. Another HERE is unrelated." if mixed_case else "First here is unrelated."
    page.insert_text((72, 72), first_line)
    page.insert_text((72, 100), "Second here points to the repository.")
    labels = page.search_for("here")
    page.insert_link({"kind": fitz.LINK_URI, "uri": uri, "from": labels[-1]})
    try:
        return doc.tobytes()
    finally:
        doc.close()


def _make_pdf_with_footnotes(body="Our source code is available", unicode_marker=False,
                             fontname="helv", urls=("https://github.com/org/repo",),
                             numbered_list=False, front_matter=False):
    with fitz.open() as doc:
        for url in urls:
            page = doc.new_page()
            if front_matter:
                page.insert_text((72, 40), "First Author", fontsize=12)
                x = 72 + fitz.get_text_length("First Author", fontsize=12)
                page.insert_text((x, 36), "1", fontsize=8)
                page.insert_text((72, 75), "Abstract", fontsize=12)
            page.insert_text((72, 100), body + ("¹" if unicode_marker else ""), fontsize=12, fontname=fontname)
            if not unicode_marker:
                x = 72 + fitz.get_text_length(body, fontsize=12, fontname=fontname)
                page.insert_text((x, 96), "1", fontsize=8)
            page.insert_text((72, 150), "Unrelated experimental details.\n" * 30, fontsize=10)
            if numbered_list:
                page.insert_text((72, 620), "1) An unrelated numbered list.\n2) Another item.", fontsize=12)
            page.insert_text((72, 700), "1 " + url, fontsize=9)
        return doc.tobytes()


class ExtractPdfTest(unittest.TestCase):
    def test_dotted_names_survive_text_extraction(self):
        for name, tail in (
            ("FEDOT.MAS", ""),
            ("FEDOT.MAS", " is available here."),
            ("FEDOT.MAS", "."),
            ("FEDOT.MAS-Demo", ", see the demo"),
            ("FEDOT.Algs", ""),
            ("FEDOT.Algs", "/blob/master/estar/"),
            ("tool.API", "/"),
            ("tool-v1.4", ""),
        ):
            with self.subTest(name=name, tail=tail):
                url = f"https://github.com/org/{name}"
                for page in (None, 1):
                    found = _occurrences_in_text(url + tail, page)
                    self.assertEqual(list(found), [url])
                    self.assertEqual(found[url][0].candidate_urls, [url])

    def test_glued_prose_and_footnotes_stop_at_the_dotted_name(self):
        raw = "github.com/org/engine.MAS"
        for tail in (".We evaluate it next.", ".12 citations", ".12."):
            with self.subTest(tail=tail):
                text = f"See {raw}{tail}"
                found = _occurrences_in_text(text, 1)
                self.assertEqual(list(found), ["https://" + raw])
                [occurrence] = found["https://" + raw]
                self.assertEqual(occurrence.raw_url, raw)
                self.assertEqual(text[occurrence.text_start:occurrence.text_end], raw)

    def test_pdf_hyperlink_keeps_dotted_suffixes(self):
        for name in ("designer-v1.4", "engine.12"):
            with self.subTest(name=name):
                url = f"https://github.com/org/{name}"
                _, pages = _extract_pdf(_make_pdf_with_duplicate_link_labels(url))
                self.assertEqual(list(pages[0]), [url])
                self.assertEqual(pages[0][url][0].raw_url, url)

    def test_raised_footnote_adds_body_context_without_changing_offsets(self):
        for unicode_marker in (False, True):
            with self.subTest(unicode_marker=unicode_marker):
                pages, found = _extract_pdf(_make_pdf_with_footnotes(unicode_marker=unicode_marker))
                occurrences = found[0]["https://github.com/org/repo"]
                citation = next(o for o in occurrences if o.source == "citation")
                self.assertEqual(citation.reference_label, "1")
                self.assertEqual(pages[0][citation.text_start:citation.text_end], "1")
                self.assertIn("Our source code is available", citation.context)
                self.assertTrue(any(o.source == "reference" for o in occurrences))

    def test_raised_footnotes_do_not_cross_pages(self):
        urls = ("https://github.com/org/first", "https://github.com/org/second")
        _, found = _extract_pdf(_make_pdf_with_footnotes(urls=urls))
        for number, (url, occurrences) in enumerate(zip(urls, found, strict=True), 1):
            self.assertEqual(list(occurrences), [url])
            self.assertEqual([o.page_number for o in occurrences[url] if o.source == "citation"], [number])

    def test_math_exponents_are_not_footnote_citations(self):
        for body, font in (("x", "helv"), ("vector", "heit")):
            with self.subTest(body=body):
                _, found = _extract_pdf(_make_pdf_with_footnotes(body=body, fontname=font))
                self.assertFalse(any(o.source == "citation" for o in found[0]["https://github.com/org/repo"]))

    def test_plain_digits_do_not_become_footnote_markers(self):
        _, found = _extract_pdf(_make_pdf_bytes("Our code is available1.\n1 https://github.com/org/repo"))
        self.assertFalse(any(o.source == "citation" for o in found[0]["https://github.com/org/repo"]))

    def test_superscript_notes_do_not_capture_bracketed_bibliography_citations(self):
        pages, found = _extract_pdf(_make_pdf_with_footnotes(body="Earlier work [1]. Our code is here"))
        citations = [o for o in found[0]["https://github.com/org/repo"] if o.source == "citation"]
        self.assertEqual(len(citations), 1)
        self.assertEqual(pages[0][citations[0].text_start:citations[0].text_end], "1")

    def test_footnote_after_a_name_ending_in_a_digit(self):
        _, found = _extract_pdf(_make_pdf_with_footnotes(body="We use Catch2"))
        self.assertEqual([o.reference_label for o in found[0]["https://github.com/org/repo"]
                          if o.source == "citation"], ["1"])

    def test_author_affiliations_are_not_repository_footnotes(self):
        pages, found = _extract_pdf(_make_pdf_with_footnotes(front_matter=True))
        citations = [o for o in found[0]["https://github.com/org/repo"] if o.source == "citation"]
        self.assertEqual(len(citations), 1)
        self.assertGreater(citations[0].text_start, pages[0].index("Abstract"))

    def test_superscript_citation_preserves_wrapped_url_ambiguity(self):
        _, found = _extract_pdf(_make_pdf_with_footnotes(urls=("https://github.com/org/my-\nrepo",)))
        links = [CodeLink(url=url, occurrences=occurrences)
                 for url, occurrences in _collect_occurrences("", found).items()]
        self.assertEqual(len(links), 2)
        self.assertTrue(all(link.url_ambiguous for link in links))
        self.assertTrue(all(any(o.source == "citation" for o in link.occurrences) for link in links))

    def test_neighbouring_notes_keep_their_own_body_contexts(self):
        with fitz.open() as doc:
            page = doc.new_page()
            urls = ("https://github.com/org/first", "https://github.com/org/second")
            for number, (body, url) in enumerate(zip(("Our source code", "External tool"), urls, strict=True), 1):
                y = 80 + number * 80
                page.insert_text((72, y), body, fontsize=12)
                x = 72 + fitz.get_text_length(body, fontsize=12)
                page.insert_text((x, y - 4), str(number), fontsize=8)
                page.insert_text((72, 680 + number * 12), f"{number} {url}", fontsize=9)
            _, found = _extract_pdf(doc.tobytes())
        for number, url in enumerate(urls, 1):
            self.assertEqual([o.reference_label for o in found[0][url] if o.source == "citation"], [str(number)])

    def test_numbered_list_after_the_anchor_does_not_capture_the_notes(self):
        _, found = _extract_pdf(_make_pdf_with_footnotes(body="Our source code", numbered_list=True))
        self.assertEqual([o.reference_label for o in found[0]["https://github.com/org/repo"]], ["1", "1"])

    def test_no_layout_scan_on_pages_without_repository_links(self):
        with patch("pauk.pipeline.stages.code_links._pdf_footnotes") as scan:
            _extract_pdf(_make_pdf_bytes("An article without code URLs."))
        scan.assert_not_called()

    def test_pages_without_repository_links_skip_reference_scanning(self):
        with patch("pauk.pipeline.stages.code_links._REFERENCE_HEADING") as heading:
            _link_reference_contexts(["References\n1. Other work"], [{}])
            heading.search.assert_not_called()

    def collect_pages(self, pages):
        per_page = [_occurrences_in_text(text, number) for number, text in enumerate(pages, 1)]
        _link_reference_contexts(pages, per_page)
        return _collect_occurrences("", per_page)

    def test_reference_spelling_confirms_wrapped_url_after_source_relabeling(self):
        found = self.collect_pages([
            "We use [14].",
            "References\n14. Code github.com/keras-team/keras\n"
            "14. Code github.com/keras-\nteam/keras",
        ])
        self.assertEqual(list(found), ["https://github.com/keras-team/keras"])
        self.assertTrue(all(len(o.candidate_urls) == 1 for o in next(iter(found.values()))))

    def test_reference_number_can_be_on_a_separate_line(self):
        url = "https://github.com/org/repo"
        found = self.collect_pages(["We release our code [15].", f"References\n15.\nCode {url}"])
        self.assertEqual([(o.source, o.reference_label) for o in found[url]], [("citation", "15"), ("reference", "15")])

    def test_reference_entry_continues_on_the_next_page(self):
        url = "https://github.com/org/repo"
        found = self.collect_pages(["We release [9].", "References\n[9] Our code:", url + "\n[10] Other work"])
        self.assertEqual([(o.source, o.reference_label) for o in found[url]], [("citation", "9"), ("reference", "9")])

    def test_years_and_page_numbers_do_not_become_reference_labels(self):
        url = "https://github.com/org/repo"
        for text in (
            f"References\nAuthor.\n2016. A paper.\nAuthor.\n2017. Code {url}",
            f"References\n1.\nOther work. Pages 627-\n633. More information.\n2.\nCode {url}\n3.\nOther work.",
        ):
            with self.subTest(text=text):
                [occurrence] = self.collect_pages([text])[url]
                self.assertEqual(occurrence.source, "reference")
                self.assertIn(occurrence.reference_label, (None, "2"))

    def test_lettered_appendix_is_not_part_of_author_year_bibliography(self):
        url = "https://github.com/org/repo"
        for heading in ("A Comment Extraction", "A\nComment Extraction"):
            with self.subTest(heading=heading):
                found = self.collect_pages([f"References\nAuthor.\n2022. A paper.\n{heading}\nOur code: {url}"])
                [occurrence] = found[url]
                self.assertEqual(occurrence.source, "pdf_text")
                self.assertIsNone(occurrence.reference_label)

    def test_footnote_numbers_are_scoped_to_their_own_page(self):
        first = "https://github.com/org/first"
        second = "https://github.com/org/second"
        found = self.collect_pages([f"Our code [1].\n[1] {first}", f"Other code [1].\n[1] {second}"])
        self.assertEqual([o.page_number for o in found[first] if o.source == "citation"], [1])
        self.assertEqual([o.page_number for o in found[second] if o.source == "citation"], [2])

    def test_annotation_fallback_uses_overlapping_words_not_nearby_lines(self):
        url = "https://github.com/org/repo"
        text = "unrelated\nOur code is here\n"
        page = Mock()
        page.get_links.return_value = [{"kind": fitz.LINK_URI, "uri": url, "from": fitz.Rect(70, 89, 100, 102)}]
        page.get_text.side_effect = lambda kind, **kwargs: (
            [(0, 0, 20, 10, "unrelated"), (0, 90, 20, 100, "Our"),
             (21, 90, 40, 100, "code"), (41, 90, 50, 100, "is"), (71, 90, 95, 100, "here")]
            if kind == "words" else "d\nhere"
        )
        [occurrence] = _pdf_page_occurrences(page, text, 1)[url]
        self.assertEqual(occurrence.text_start, text.index("here"))
        self.assertIn("Our code is here", occurrence.context)
        self.assertFalse(occurrence.continuous)

    def test_annotation_word_fallback_failure_keeps_the_original_label(self):
        url = "https://github.com/org/repo"
        page = Mock()
        page.get_links.return_value = [{"kind": fitz.LINK_URI, "uri": url, "from": fitz.Rect(0, 0, 10, 10)}]

        def get_text(kind, **kwargs):
            if kind == "words":
                raise RuntimeError("words unavailable")
            return "partial label"

        page.get_text.side_effect = get_text
        [occurrence] = _pdf_page_occurrences(page, "Our source code", 1)[url]
        self.assertEqual(occurrence.context, "partial label")
        self.assertIsNone(occurrence.text_start)

    def test_case_variants_merge_without_losing_separate_occurrences(self):
        found = self.collect_pages(["github.com/org/Repo and github.com/ORG/repo"])
        self.assertEqual(len(found), 1)
        self.assertEqual(len(next(iter(found.values()))), 2)

    def test_http_and_https_merge_without_losing_original_evidence(self):
        found = self.collect_pages(["http://github.com/org/Repo and https://github.com/ORG/repo"])
        self.assertEqual(list(found), ["http://github.com/org/Repo"])
        self.assertEqual([o.raw_url for o in next(iter(found.values()))],
                         ["http://github.com/org/Repo", "https://github.com/ORG/repo"])

    def test_other_pdf_cannot_confirm_a_wrapped_spelling(self):
        wrapped = _occurrences_in_text("github.com/org/my-\nrepo", 1)
        direct = _occurrences_in_text("github.com/org/my-repo", 1)
        for found, pdf_id in ((wrapped, "W1"), (direct, "W2")):
            for occurrences in found.values():
                for occurrence in occurrences:
                    occurrence.pdf_id = pdf_id
        found = _collect_occurrences("", [wrapped, direct])
        self.assertIn("https://github.com/org/myrepo", found)

    def test_extract_pdf_returns_per_page_text(self):
        pdf_bytes = _make_pdf_bytes("See https://github.com/octocat/Hello-World for the code.")
        pages, page_occurrences = _extract_pdf(pdf_bytes)
        self.assertEqual(len(pages), 1)
        self.assertIn("github.com/octocat/Hello-World", pages[0])

    def test_hyperlink_uses_the_visible_label_nearest_its_rectangle(self):
        url = "https://github.com/org/repo"

        pages, page_occurrences = _extract_pdf(_make_pdf_with_duplicate_link_labels(url))

        annotation = next(
            occurrence for occurrence in page_occurrences[0][url]
            if occurrence.source == "pdf_annotation"
        )
        self.assertEqual(annotation.text_start, pages[0].rfind("here"))
        self.assertEqual(annotation.text_end, annotation.text_start + len("here"))

    def test_hyperlink_offsets_match_case_insensitive_pdf_search(self):
        url = "https://github.com/org/repo"
        pages, page_occurrences = _extract_pdf(_make_pdf_with_duplicate_link_labels(url, mixed_case=True))

        annotation = next(
            occurrence for occurrence in page_occurrences[0][url]
            if occurrence.source == "pdf_annotation"
        )
        self.assertEqual(annotation.text_start, pages[0].rfind("here"))
        self.assertEqual(annotation.text_end, annotation.text_start + len("here"))
        self.assertIn("Second here points to the repository", annotation.context)

    def test_numbered_reference_adds_the_body_citation_context(self):
        pages = [
            "Our implementation and trained models are available in [8-10].",
            "6. References:\n[8] Other work.\n"
            "[09]. Project source https://github.com/org/repo\n"
            "[10] Another work.",
        ]
        per_page = [
            _occurrences_in_text(text, page_number)
            for page_number, text in enumerate(pages, 1)
        ]

        _link_reference_contexts(pages, per_page)
        occurrences = _collect_occurrences("", per_page)["https://github.com/org/repo"]

        self.assertEqual(
            [(occurrence.source, occurrence.page_number, occurrence.reference_label)
             for occurrence in occurrences],
            [("citation", 1, "9"), ("reference", 2, "9")],
        )
        self.assertIn("Our implementation", occurrences[0].context)

    def test_appendix_after_references_is_body_text_again(self):
        repository_url = "https://github.com/org/repo"
        appendix_url = "https://github.com/org/appendix"
        pages = [
            "We use the released implementation [9].",
            f"References\n[9] Project source {repository_url}",
            "Appendix A: Extra experiments\n"
            f"1. Experimental code {appendix_url}\n"
            "The repository from [9] is used for this experiment.",
        ]
        per_page = [
            _occurrences_in_text(text, page_number)
            for page_number, text in enumerate(pages, 1)
        ]

        _link_reference_contexts(pages, per_page)

        repository_occurrences = _collect_occurrences("", per_page)[repository_url]
        citation_pages = [
            occurrence.page_number for occurrence in repository_occurrences
            if occurrence.source == "citation"
        ]
        self.assertEqual(citation_pages, [1, 3])
        [appendix_occurrence] = per_page[2][appendix_url]
        self.assertEqual(appendix_occurrence.source, "pdf_text")
        self.assertIsNone(appendix_occurrence.reference_label)

    def test_citation_does_not_resolve_an_ambiguous_wrapped_url(self):
        pages = [
            "We release the implementation in [9].",
            "References\n[9] Code https://github.com/org/my-\nrepo",
        ]
        per_page = [
            _occurrences_in_text(text, page_number)
            for page_number, text in enumerate(pages, 1)
        ]

        _link_reference_contexts(pages, per_page)
        links = [
            CodeLink(url=url, occurrences=occurrences)
            for url, occurrences in _collect_occurrences("", per_page).items()
        ]

        self.assertEqual(len(links), 2)
        self.assertTrue(all(link.url_ambiguous for link in links))

    def test_distinct_urls_in_one_reference_are_not_url_alternatives(self):
        pages = [
            "We publish code and data in [9].",
            "References\n[9] Code https://github.com/org/code and "
            "data https://github.com/org/data",
        ]
        per_page = [
            _occurrences_in_text(text, page_number)
            for page_number, text in enumerate(pages, 1)
        ]

        _link_reference_contexts(pages, per_page)
        links = [
            CodeLink(url=url, occurrences=occurrences)
            for url, occurrences in _collect_occurrences("", per_page).items()
        ]

        self.assertEqual(len(links), 2)
        self.assertTrue(all(not link.url_ambiguous for link in links))
        for link in links:
            citation = next(
                occurrence for occurrence in link.occurrences
                if occurrence.source == "citation"
            )
            self.assertEqual(citation.candidate_urls, [link.url])

    def test_numbered_footnote_without_heading_adds_its_body_context(self):
        pages = [
            "We publish the complete implementation in [01].\n"
            "[01] https://github.com/org/repo",
        ]
        per_page = [_occurrences_in_text(pages[0], 1)]

        _link_reference_contexts(pages, per_page)
        occurrences = _collect_occurrences("", per_page)["https://github.com/org/repo"]

        self.assertEqual(
            [(occurrence.source, occurrence.reference_label) for occurrence in occurrences],
            [("reference", "1"), ("citation", "1")],
        )
        self.assertTrue(any("publish the complete implementation" in occurrence.context
                            for occurrence in occurrences))

    def test_failed_retry_preserves_distinct_evidence_with_the_same_context(self):
        url = "https://github.com/org/repo"
        previous = RepoLink(publication_id="W1", links=[CodeLink(
            url=url,
            occurrences=[
                LinkOccurrence(context="same", page_number=1, source="pdf_text"),
                LinkOccurrence(context="same", page_number=1, source="pdf_annotation"),
            ],
        )])

        preserved = _preserve_pdf_occurrences({}, previous)

        self.assertEqual(
            [occurrence.source for occurrence in preserved[url]],
            ["pdf_text", "pdf_annotation"],
        )


class CodeLinksApprovedPdfOverrideTest(unittest.TestCase):
    def test_reviewed_arxiv_native_source_uses_verified_redirect_and_source_key(self) -> None:
        from pauk.graph.overrides import SET, deactivate_override, record_override

        db = mongomock.MongoClient().pauk
        temp = self.enterContext(tempfile.TemporaryDirectory())
        config = Settings(data_dir=Path(temp), pdf_crawler_url="")
        prepared, raw = PreparedStore(db, "test"), RawStore(db, "test")
        url = "https://arxiv.org/pdf/2501.12345v1"
        key = "openalex:W123"
        publication = Publication(
            id="pub_existing", schema_version=2, title="Reviewed native PDF",
            source_records=[{"source": "openalex", "source_id": "W123", "key": key, "pdf_urls": [url]}],
        )
        prepared.write_models("publications", [publication])
        record_override(db, "Publication", key, SET, append_fields={"pdf_urls": [url]})
        pdf = _make_pdf_bytes("https://github.com/org/native")
        with (patch("pauk.pipeline.stages.code_links.download_public_pdf_with_url", return_value=(pdf, url)) as fetch,
              patch("pauk.pipeline.stages.code_links.download_public_pdf") as extra):
            CodeLinksStage(prepared, raw, config=config).run()
            deactivate_override(db, "Publication", key)
            CodeLinksStage(prepared, raw, config=config).run()
        fetch.assert_called_once_with(url, config.request_timeout)
        extra.assert_not_called()
        [row] = prepared.read_models("repo_links", RepoLink)
        self.assertEqual([o.pdf_id for link in row.links for o in link.occurrences], [key])

    def test_withdrawn_legacy_cache_is_not_read_through_source_record_alias(self) -> None:
        from pauk.graph.overrides import SET, deactivate_override, record_override

        db = mongomock.MongoClient().pauk
        temp = self.enterContext(tempfile.TemporaryDirectory())
        config = Settings(data_dir=Path(temp), pdf_crawler_url="")
        prepared, raw = PreparedStore(db, "test"), RawStore(db, "test")
        prepared.write_models("publications", [Publication(
            id="pub_existing", schema_version=2, title="Legacy approval",
            source_records=[{"source": "openalex", "source_id": "W123"}],
            full_text="withdrawn", processing={"code_links": ProcessingState(status=ProcessingStatus.COMPLETED)},
        )])
        record_override(db, "Publication", "W123", SET, append_fields={"pdf_urls": ["https://publisher.org/work.pdf"]})
        PdfStore(db, config.pdf_dir).save("W123", _make_pdf_bytes("https://github.com/org/withdrawn"))
        deactivate_override(db, "Publication", "W123")
        CodeLinksStage(prepared, raw, config=config).run()
        [row] = prepared.read_models("repo_links", RepoLink)
        [pub] = prepared.read_models("publications", Publication)
        self.assertEqual(row.links, [])
        self.assertIsNone(pub.full_text)
        self.assertIn("openalex:W123", row.revoked_pdf_ids)

    def test_graph_only_alias_supplies_approved_pdf_and_later_withdrawal(self) -> None:
        import tempfile
        from dataclasses import replace
        from pathlib import Path

        import mongomock
        from neo4j.exceptions import ServiceUnavailable

        from pauk.graph.overrides import SET, deactivate_override, record_override
        from pauk.models.processing import ProcessingState, ProcessingStatus
        from pauk.pipeline.stages.code_links import CodeLinksStage, _approved_pdf_id
        from pauk.settings import Settings
        from pauk.storage import PreparedStore, RawStore

        db = mongomock.MongoClient().pauk
        prepared, raw = PreparedStore(db, "test"), RawStore(db, "test")
        directory = self.enterContext(tempfile.TemporaryDirectory())
        config = Settings(data_dir=Path(directory), pdf_crawler_url="", neo4j_password="test-only")
        approved = "https://example.org/reviewed.pdf"
        record_override(db, "Publication", "W2", SET, append_fields={"pdf_urls": [approved]})
        state = ProcessingState(status=ProcessingStatus.COMPLETED_EMPTY)
        prepared.write_models("publications", [
            Publication(id="W3", title="Survivor", processing={"code_links": state}),
        ])

        with (patch("pauk.pipeline.stages.code_links.Neo4jClient") as client,
              patch("pauk.pipeline.stages.code_links.download_public_pdf",
                    return_value=_make_pdf_bytes("Source: https://github.com/example/repo")) as download):
            lookup = client.return_value.fetch_merged_id_map
            lookup.return_value = {"W2": "W3"}
            CodeLinksStage(prepared, raw, config=config).run()
            download.assert_called_once()
            [links] = prepared.read_models("repo_links", RepoLink)
            self.assertEqual(links.links[0].occurrences[0].pdf_id, _approved_pdf_id(approved))
            disconnected = replace(config, neo4j_password="")
            self.assertEqual(CodeLinksStage(prepared, raw, config=disconnected).run()["publications"], 0)
            self.assertEqual(list(prepared.read_models("repo_links", RepoLink)), [links])
            lookup.side_effect = ServiceUnavailable("offline")
            self.assertEqual(CodeLinksStage(prepared, raw, config=config).run()["publications"], 0)
            lookup.side_effect = None
            deactivate_override(db, "Publication", "W2")
            CodeLinksStage(prepared, raw, config=config).run()

        [links] = prepared.read_models("repo_links", RepoLink)
        self.assertEqual(links.links, [])
        self.assertEqual(links.revoked_pdf_ids, [_approved_pdf_id(approved)])

    def test_failed_legacy_retry_recovers_withdrawals_from_receipt_and_inactive_override(self):
        import tempfile
        from pathlib import Path

        import mongomock

        from pauk.graph.overrides import SET, deactivate_override, record_override
        from pauk.models.processing import ProcessingState, ProcessingStatus
        from pauk.pipeline.stages.code_links import CodeLinksStage, _approved_pdf_id
        from pauk.settings import Settings
        from pauk.storage import PreparedStore, RawStore, link_suggestions

        db = mongomock.MongoClient().pauk
        store = PreparedStore(db, "test")
        temp = self.enterContext(tempfile.TemporaryDirectory())
        config = Settings(data_dir=Path(temp), pdf_crawler_url="")
        active = "https://publisher.org/current.pdf"
        withdrawn = "https://publisher.org/withdrawn.pdf"
        old_alias_pdf = "https://publisher.org/alias.pdf"
        record_override(db, "Publication", "W0", SET, append_fields={"pdf_urls": [old_alias_pdf]})
        deactivate_override(db, "Publication", "W0")
        record_override(db, "Publication", "W1", SET, append_fields={"pdf_urls": [active]})
        db[link_suggestions.COLLECTION].insert_one({
            "proposed_relation": link_suggestions.FULL_TEXT, "status": link_suggestions.APPROVED,
            "publication_id": "W1", "evidence_url": withdrawn,
        })
        state = ProcessingState(status=ProcessingStatus.FAILED, request_key=_approved_pdf_id(active))
        store.write_models("publications", [
            Publication(id="W1", title="Legacy run", merged_ids=["W0"], processing={"code_links": state}),
        ])
        store.write_models("repo_links", [RepoLink(publication_id="W1")])
        with patch("pauk.pipeline.stages.code_links.download_public_pdf", side_effect=TimeoutError()) as download:
            CodeLinksStage(store, RawStore(db, "test"), config=config).run()
        self.assertEqual([call.args[0] for call in download.call_args_list], [active])
        [links] = store.read_models("repo_links", RepoLink)
        self.assertEqual(links.links, [])
        self.assertCountEqual(links.revoked_pdf_ids, [_approved_pdf_id(withdrawn), _approved_pdf_id(old_alias_pdf)])

    def test_native_candidate_with_different_cached_source_and_unattributed_withdrawal(self):
        import tempfile
        from pathlib import Path

        import mongomock

        from pauk.graph.overrides import SET, deactivate_override, record_override
        from pauk.models.processing import ProcessingState, ProcessingStatus
        from pauk.pipeline.stages.code_links import CodeLinksStage
        from pauk.settings import Settings
        from pauk.storage import PdfStore, PreparedStore, RawStore

        db = mongomock.MongoClient().pauk
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        config = Settings(data_dir=Path(temp.name), pdf_crawler_url="")
        store = PdfStore(db, config.pdf_dir)
        prepared = PreparedStore(db, "sample")
        approved = "https://publisher.org/additional.pdf"
        primary = "https://publisher.org/main.pdf"
        native = "https://publisher.org/native.pdf"
        completed = {"code_links": ProcessingState(status=ProcessingStatus.COMPLETED)}
        prepared.write_models("publications", [
            Publication(id="W1", title="Primary cache", pdf_urls=[primary, approved], processing=completed),
            Publication(id="W2", title="Legacy", full_text="withdrawn", code_url="withdrawn",
                        has_code=True, processing=completed),
            Publication(id="W3", title="Native", pdf_urls=[native], processing=completed),
        ])
        store.save("W1", _make_pdf_bytes("Main text"), source_url=primary)
        for key in ["W1", "W2"]:
            record_override(db, "Publication", key, SET, append_fields={"pdf_urls": [approved]})
        record_override(db, "Publication", "W3", SET, append_fields={"pdf_urls": [native]})
        deactivate_override(db, "Publication", "W2")
        raw = RawStore(db, "sample")
        with patch("pauk.pipeline.stages.code_links.download_public_pdf",
                   return_value=_make_pdf_bytes("Additional text")) as download, (
            patch("pauk.pipeline.stages.code_links.HttpClient")
        ) as plain_http:
            self.assertEqual(CodeLinksStage(prepared, raw, config=config).run()["publications"], 3)
            pubs = {p.id: p for p in prepared.read_models("publications", Publication)}
            self.assertIn("Main text", pubs["W1"].full_text)
            self.assertIn("Additional text", pubs["W1"].full_text)
            self.assertIsNone(pubs["W2"].full_text)
            self.assertIsNone(pubs["W2"].code_url)
            self.assertFalse(pubs["W2"].has_code)
            self.assertEqual(CodeLinksStage(prepared, raw, config=config).run()["publications"], 0)
            CodeLinksStage(prepared, raw, config=config, force=True).run()
            self.assertEqual([call.args[0] for call in download.call_args_list], [approved, native])
            self.assertEqual(pubs["W3"].full_text.count("Additional text"), 1)
            deactivate_override(db, "Publication", "W3")
            self.assertEqual(CodeLinksStage(prepared, raw, config=config).run()["publications"], 1)
            pubs = {p.id: p for p in prepared.read_models("publications", Publication)}
            self.assertEqual(pubs["W3"].full_text.count("Additional text"), 1)
            plain_http.return_value.get_bytes.assert_not_called()

    def test_approved_pdf_url_override_triggers_download_without_mutating_prepared_store(self):
        import tempfile
        from pathlib import Path

        import mongomock

        from pauk.graph.overrides import DELETE, SET, deactivate_override, record_override
        from pauk.models.processing import ProcessingState, ProcessingStatus
        from pauk.pipeline.stages.base import PreparedSelection
        from pauk.pipeline.stages.code_links import CodeLinksStage, _approved_pdf_id
        from pauk.settings import Settings
        from pauk.storage import PdfStore, PreparedStore, RawStore

        db = mongomock.MongoClient()["pauk_code_links_override_test"]
        with tempfile.TemporaryDirectory() as tmp:
            config = Settings(data_dir=Path(tmp) / "data", pdf_crawler_url="")
            prepared = PreparedStore(db, "sample")
            prepared.write_models(
                "publications",
                [
                    Publication(
                        id="W1",
                        title="No PDF initially",
                        processing={"code_links": ProcessingState(status=ProcessingStatus.COMPLETED_EMPTY)},
                    ),
                    Publication(
                        id="W2",
                        title="Scoped peer",
                        processing={"code_links": ProcessingState(status=ProcessingStatus.NOT_STARTED)},
                    ),
                    Publication(
                        id="W3",
                        title="Merged alias pub",
                        merged_ids=["W3_OLD"],
                        processing={"code_links": ProcessingState(status=ProcessingStatus.COMPLETED_EMPTY)},
                    ),
                    Publication(
                        id="W4",
                        title="Cached version pub",
                        merged_ids=["W4_VER"],
                        processing={
                            "code_links": ProcessingState(status=ProcessingStatus.COMPLETED),
                            "link_relevance": ProcessingState(status=ProcessingStatus.COMPLETED),
                        },
                    ),
                    Publication(
                        id="W5_DEL",
                        title="Deleted pub with override",
                        processing={"code_links": ProcessingState(status=ProcessingStatus.COMPLETED_EMPTY)},
                    ),
                ],
            )
            pdf_store = PdfStore(db, config.pdf_dir)
            pdf_store.save("W4_VER", _make_pdf_bytes("Cached version text"))

            record_override(
                db,
                "Publication",
                "W1",
                SET,
                actor="user:roman",
                append_fields={"pdf_urls": ["https://arxiv.org/pdf/2501.00001.pdf"]},
            )
            record_override(
                db,
                "Publication",
                "W3_OLD",
                SET,
                actor="user:roman",
                append_fields={"pdf_urls": ["https://arxiv.org/pdf/2501.00003.pdf"]},
            )
            record_override(
                db,
                "Publication",
                "W4",
                SET,
                actor="user:roman",
                append_fields={"pdf_urls": ["https://arxiv.org/pdf/2501.00004.pdf"]},
            )
            record_override(
                db,
                "Publication",
                "W5_DEL",
                SET,
                actor="user:roman",
                append_fields={"pdf_urls": ["https://arxiv.org/pdf/2501.00005.pdf"]},
            )
            record_override(db, "Publication", "W5_DEL", DELETE, actor="user:roman")

            pdf_w1 = _make_pdf_bytes("Code released at https://github.com/org/override-repo")
            pdf_w3 = _make_pdf_bytes("Merged code at https://github.com/org/merged-repo")
            with patch("pauk.pipeline.stages.code_links.download_public_pdf_with_url") as download:
                download.side_effect = lambda url, timeout: (
                    pdf_w1 if "00001" in url else pdf_w3, url
                )
                CodeLinksStage(
                    prepared,
                    RawStore(db, "sample"),
                    config=config,
                    selection=PreparedSelection("publications", frozenset({"W2"})),
                ).run()
                self.assertFalse(pdf_store.exists("W1"))
                pubs_after_scoped = {p.id: p for p in prepared.read_models("publications", Publication)}
                self.assertEqual(pubs_after_scoped["W1"].pdf_urls, [])

                download.reset_mock()
                first = CodeLinksStage(prepared, RawStore(db, "sample"), config=config).run()
                self.assertEqual(first["publications"], 3)
                called_urls = [c.args[0] for c in download.call_args_list]
                self.assertCountEqual(
                    called_urls,
                    ["https://arxiv.org/pdf/2501.00001.pdf", "https://arxiv.org/pdf/2501.00003.pdf",
                     "https://arxiv.org/pdf/2501.00004.pdf"],
                )
                self.assertTrue(pdf_store.exists(_approved_pdf_id("https://arxiv.org/pdf/2501.00001.pdf")))
                self.assertFalse(pdf_store.exists("W1"))
                self.assertFalse(pdf_store.exists("W3"))
                pubs_after_full = {p.id: p for p in prepared.read_models("publications", Publication)}
                self.assertEqual(pubs_after_full["W1"].pdf_urls, [])
                self.assertEqual(pubs_after_full["W4"].processing["link_relevance"].status, ProcessingStatus.NOT_STARTED)
                self.assertIn("Cached version text", pubs_after_full["W4"].full_text)
                links_by_pub = {r.publication_id: r for r in prepared.read_models("repo_links", RepoLink)}
                self.assertEqual(
                    [link.url for link in links_by_pub["W1"].links],
                    ["https://github.com/org/override-repo"],
                )
                self.assertEqual(
                    [link.url for link in links_by_pub["W3"].links],
                    ["https://github.com/org/merged-repo"],
                )

                download.reset_mock()
                second = CodeLinksStage(prepared, RawStore(db, "sample"), config=config).run()
                self.assertEqual(second["publications"], 0)
                download.assert_not_called()

                deactivate_override(db, "Publication", "W3_OLD")
                deactivate_override(db, "Publication", "W4")
                third = CodeLinksStage(prepared, RawStore(db, "sample"), config=config).run()
                self.assertEqual(third["publications"], 2)
                pubs = {p.id: p for p in prepared.read_models("publications", Publication)}
                links = {r.publication_id: r for r in prepared.read_models("repo_links", RepoLink)}
                self.assertIsNone(pubs["W3"].full_text)
                self.assertEqual(links["W3"].links, [])
                self.assertEqual(links["W4"].links, [])
                self.assertEqual(pubs["W4"].full_text.strip(), "Cached version text")
                download.assert_not_called()


class CodeLinkDurabilityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Settings(data_dir=Path(tmp.name), pdf_crawler_url="")
        self.db = mongomock.MongoClient()["pauk_test"]
        self.prepared = PreparedStore(self.db, "sample")
        self.raw = RawStore(self.db, "sample")

    def test_approved_arxiv_pdf_requires_matching_work_and_revision(self) -> None:
        from pauk.graph.overrides import SET, record_override
        from pauk.urls import approved_pdf_id

        url = "https://arxiv.org/pdf/2501.12345v1"
        repo = "https://github.com/org/repo"
        pdf = _make_pdf_bytes(repo)
        store = PdfStore(self.db, self.config.pdf_dir)
        self.prepared.write_models("publications", [Publication(id="W1", title="Paper")])
        record_override(self.db, "Publication", "W1", SET, append_fields={"pdf_urls": [url]})
        with (
            patch("pauk.pipeline.stages.code_links.download_public_pdf", return_value=pdf) as unchecked,
            patch("pauk.pipeline.stages.code_links.download_public_pdf_with_url") as public_fetch,
        ):
            for other in ("https://arxiv.org/pdf/2501.54321v1", "https://arxiv.org/pdf/2501.12345v2"):
                with self.subTest(final_url=other):
                    public_fetch.return_value = (pdf, other)
                    CodeLinksStage(self.prepared, self.raw, self.config).run()
                    [pub] = self.prepared.read_models("publications", Publication)
                    [row] = self.prepared.read_models("repo_links", RepoLink)
                    self.assertEqual(pub.processing["code_links"].status, ProcessingStatus.FAILED)
                    self.assertIsNone(pub.full_text)
                    self.assertEqual(row.links, [])
                    self.assertFalse(store.exists(approved_pdf_id(url)))
            public_fetch.return_value = (pdf, f"{url}.pdf")
            CodeLinksStage(self.prepared, self.raw, self.config).run()
        unchecked.assert_not_called()
        [row] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual([link.url for link in row.links], [repo])
        self.assertTrue(store.exists(approved_pdf_id(url)))

    def test_withdrawal_after_dedup_reopens_unchanged_survivor(self) -> None:
        from pauk.graph.overrides import SET, deactivate_override, record_override
        from pauk.pipeline.stages.dedup import DedupStage
        from pauk.urls import approved_pdf_id

        urls = {key: f"https://publisher.org/{key}.pdf" for key in ("W1", "W2")}
        self.prepared.write_models("publications", [
            Publication(id=key, title="Paper", doi="10.1/X", journal="Journal") for key in urls
        ])
        for key, url in urls.items():
            record_override(self.db, "Publication", key, SET, append_fields={"pdf_urls": [url]})
        documents = {url: _make_pdf_bytes(f"https://github.com/org/{key}") for key, url in urls.items()}
        with patch("pauk.pipeline.stages.code_links.download_public_pdf", side_effect=lambda url, _: documents[url]):
            CodeLinksStage(self.prepared, self.raw, self.config).run()
            merged = DedupStage(self.prepared, self.raw, self.config)._dedup_publications()
            [(duplicate, survivor)] = merged.items()
            deactivate_override(self.db, "Publication", duplicate)
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, self.config).run()["publications"], 1)
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, self.config).run()["publications"], 0)
        [row] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual([link.url for link in row.links], [f"https://github.com/org/{survivor}"])
        self.assertEqual(row.revoked_pdf_ids, [approved_pdf_id(urls[duplicate])])

    def test_dedup_keeps_graph_alias_approval_until_withdrawal(self) -> None:
        from dataclasses import replace

        from pauk.graph.overrides import SET, deactivate_override, record_override
        from pauk.pipeline.stages.dedup import DedupStage
        from pauk.urls import approved_pdf_id

        config = replace(self.config, neo4j_password="test-only")
        url = "https://publisher.org/W3.pdf"
        repo = "https://github.com/org/approved"
        self.prepared.write_models("publications", [
            Publication(id=key, title="Paper", doi="10.1/X", journal="Journal") for key in ("W1", "W2")
        ])
        for key in ("W3", "W4"):
            record_override(self.db, "Publication", key, SET,
                            append_fields={"pdf_urls": [f"https://publisher.org/{key}.pdf"]})
        with (
            patch("pauk.pipeline.stages.code_links.Neo4jClient") as client,
            patch("pauk.pipeline.stages.code_links.download_public_pdf", return_value=_make_pdf_bytes(repo)) as fetch,
        ):
            client.return_value.fetch_merged_id_map.return_value = {"W3": "W2", "W4": "W5"}
            CodeLinksStage(self.prepared, self.raw, config).run()
            self.assertEqual(DedupStage(self.prepared, self.raw, config)._dedup_publications(), {"W2": "W1"})
            CodeLinksStage(self.prepared, self.raw, config).run()
            [pub] = self.prepared.read_models("publications", Publication)
            [row] = self.prepared.read_models("repo_links", RepoLink)
            self.assertEqual((pub.full_text or "").strip(), repo)
            self.assertEqual(pub.processing["code_links"].request_key, f"{approved_pdf_id(url)},pdf-owner-W3")
            self.assertEqual([link.url for link in row.links], [repo])
            self.assertEqual(row.revoked_pdf_ids, [])
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, config).run()["publications"], 0)
            deactivate_override(self.db, "Publication", "W3")
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, config).run()["publications"], 1)
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, config).run()["publications"], 0)
        fetch.assert_called_once_with(url, config.request_timeout)
        [row] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual(row.links, [])
        self.assertEqual(row.revoked_pdf_ids, [approved_pdf_id(url)])

    def test_single_legacy_owner_is_resolved_before_an_unrelated_approval(self) -> None:
        from pauk.pipeline.stages.code_links import _approved_pdf_inputs, _offline_pdf_sources
        from pauk.urls import approved_pdf_id

        url = "https://publisher.org/shared.pdf"
        key = approved_pdf_id(url)
        active = {"W1": [url]}
        state = ProcessingState(request_key=key)
        inputs, owners = _approved_pdf_inputs(["W1"], active, state, None, _offline_pdf_sources(active))
        self.assertEqual(inputs, {key: url})
        self.assertEqual(owners, {"pdf-owner-W1"})
        state.request_key = ",".join(sorted([*inputs, *owners]))
        unrelated = {"W2": [url]}
        self.assertEqual(_approved_pdf_inputs(["W1"], unrelated, state, None, _offline_pdf_sources(unrelated)), ({}, set()))

    def test_known_approval_does_not_hide_unresolved_legacy_owners_of_the_same_pdf(self) -> None:
        from pauk.pipeline.stages.code_links import _approved_pdf_inputs, merged_pdf_request_key
        from pauk.urls import approved_pdf_id

        url = "https://publisher.org/shared.pdf"
        key = approved_pdf_id(url)
        known = f"{key},pdf-owner-W1"
        for initial in (key, merged_pdf_request_key(known, key), merged_pdf_request_key(key, known)):
            with self.subTest(initial=initial):
                state = ProcessingState(request_key=initial)
                inputs, owners = _approved_pdf_inputs(
                    ["W1"], {"W1": [url], "W3": [url]}, state, None, {key: (url, {"W1", "W3"})},
                )
                self.assertEqual(inputs, {key: url})
                self.assertIn("unowned-" + key, owners)
                state.request_key = ",".join(sorted([*inputs, *owners]))
                remaining = {"W3": [url]}
                self.assertEqual(_approved_pdf_inputs(["W1"], remaining, state, None, {key: (url, {"W3"})})[0],
                                 {key: url})
                self.assertEqual(_approved_pdf_inputs(["W1"], remaining, state, None, None)[0], {})
                self.assertEqual(_approved_pdf_inputs(["W1", "W3"], remaining, state, None, None),
                                 ({key: url}, {"pdf-owner-W3"}))

    def test_offline_dedup_keeps_graph_alias_approval_when_survivor_has_text(self) -> None:
        from dataclasses import replace

        from neo4j.exceptions import ServiceUnavailable

        from pauk.graph.overrides import SET, record_override
        from pauk.pipeline.stages.dedup import DedupStage
        from pauk.urls import approved_pdf_id

        config = replace(self.config, neo4j_password="test-only")
        self.prepared.write_models("publications", [
            Publication(id=key, title="Paper", doi="10.1/X", journal="Journal") for key in ("W1", "W2")
        ])
        urls = {key: f"https://publisher.org/{key}.pdf" for key in ("W1", "W3", "W4")}
        for key, url in urls.items():
            record_override(self.db, "Publication", key, SET, append_fields={"pdf_urls": [url]})
        repos = {key: f"https://github.com/org/{key}" for key in ("W1", "W3")}
        documents = {urls[key]: _make_pdf_bytes(repo) for key, repo in repos.items()}
        with (
            patch("pauk.pipeline.stages.code_links.Neo4jClient") as client,
            patch("pauk.pipeline.stages.code_links.download_public_pdf", side_effect=lambda url, _: documents[url]) as fetch,
        ):
            lookup = client.return_value.fetch_merged_id_map
            lookup.return_value = {"W3": "W2", "W4": "W5"}
            CodeLinksStage(self.prepared, self.raw, config).run()
            self.assertEqual(DedupStage(self.prepared, self.raw, config)._dedup_publications(), {"W2": "W1"})
            lookup.side_effect = ServiceUnavailable("offline")
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, config).run()["publications"], 1)
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, config).run()["publications"], 0)
        self.assertCountEqual([call.args[0] for call in fetch.call_args_list], documents)
        [pub] = self.prepared.read_models("publications", Publication)
        [row] = self.prepared.read_models("repo_links", RepoLink)
        expected = [approved_pdf_id(url) for url in documents] + ["pdf-owner-W1", "pdf-owner-W3"]
        self.assertEqual(pub.processing["code_links"].request_key, ",".join(sorted(expected)))
        self.assertCountEqual([link.url for link in row.links], repos.values())
        self.assertEqual(row.revoked_pdf_ids, [])

    def test_other_group_detects_withdrawn_evidence_inherited_by_dedup(self) -> None:
        from pauk.graph.overrides import SET, deactivate_override, record_override
        from pauk.pipeline.stages.dedup import DedupStage
        from pauk.urls import approved_pdf_id

        urls = {key: f"https://publisher.org/{key}.pdf" for key in ("W1", "W2")}
        self.prepared.write_models("publications", [
            *(Publication(id=key, title="Paper", doi="10.1/X", journal="Journal") for key in urls),
            Publication(id="W9", title="Unchanged", abstract="https://github.com/org/other"),
        ])
        for key, url in urls.items():
            record_override(self.db, "Publication", key, SET, append_fields={"pdf_urls": [url]})
        documents = {url: _make_pdf_bytes(f"https://github.com/org/{key}") for key, url in urls.items()}
        with patch("pauk.pipeline.stages.code_links.download_public_pdf", side_effect=lambda url, _: documents[url]):
            CodeLinksStage(self.prepared, self.raw, self.config).run()
            self.assertEqual(DedupStage(self.prepared, self.raw, self.config)._dedup_publications(), {"W2": "W1"})
            other, raw = PreparedStore(self.db, "other"), RawStore(self.db, "other")
            other.write_models("publications", self.prepared.read_models("publications", Publication))
            deactivate_override(self.db, "Publication", "W2")
            result = CodeLinksStage(other, raw, self.config).run()
            self.assertEqual(result, {"publications": 1, "repo_links": 1})
            self.assertEqual(CodeLinksStage(other, raw, self.config).run()["publications"], 0)
        [row] = other.read_models("repo_links", RepoLink)
        self.assertEqual(row.publication_id, "W1")
        self.assertEqual([link.url for link in row.links], ["https://github.com/org/W1"])
        self.assertEqual(row.revoked_pdf_ids, [approved_pdf_id(urls["W2"])])
        self.assertEqual(self.db.repo_links.find_one({"_id": "W9"})["groups"], ["sample"])

    def test_withdrawn_gridfs_pdf_after_dedup_and_missing_evidence(self):
        from mongomock.gridfs import enable_gridfs_integration

        from pauk.graph.overrides import SET, deactivate_override, record_override
        from pauk.pipeline.stages.dedup import DedupStage
        from pauk.storage.publication_text import PublicationTextStore
        from pauk.urls import approved_pdf_id

        enable_gridfs_integration()
        url = "https://publisher.org/supplement.pdf"
        repo = "https://github.com/org/supplement"
        self.prepared.write_models("publications", [
            Publication(id=key, title="Paper", doi="10.1/X", journal="Journal") for key in ("W1", "W2")
        ])
        record_override(self.db, "Publication", "W2", SET, append_fields={"pdf_urls": [url]})
        with (
            patch("pauk.storage.publication_text.INLINE_TEXT_BYTES", 16),
            patch("pauk.storage.publication_text.PREVIEW_TEXT_BYTES", 8),
            patch("pauk.pipeline.stages.code_links.download_public_pdf",
                  return_value=_make_pdf_bytes("Supplement " + repo)) as download,
        ):
            CodeLinksStage(self.prepared, self.raw, self.config).run()
            self.assertEqual(DedupStage(self.prepared, self.raw, self.config)._dedup_publications(), {"W2": "W1"})
            [merged] = self.prepared.read_models("publications", Publication)
            self.assertIsNotNone(merged.full_text_ref)
            self.assertNotIn(repo, merged.full_text)
            self.assertIn(repo, PublicationTextStore(self.db).read(merged))
            self.assertIn(approved_pdf_id(url), merged.processing["code_links"].request_key.split(","))

            self.db.repo_links.delete_one({"_id": merged.id})
            CodeLinksStage(self.prepared, self.raw, self.config).run()
            [restored] = self.prepared.read_models("repo_links", RepoLink)
            self.assertEqual([link.url for link in restored.links], [repo])
            download.assert_called_once()

            self.db.repo_links.delete_one({"_id": merged.id})
            deactivate_override(self.db, "Publication", "W2")
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, self.config).run()["publications"], 1)
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, self.config).run()["publications"], 0)
            download.assert_called_once()
        [pub] = self.prepared.read_models("publications", Publication)
        self.assertIsNone(pub.full_text)
        self.assertIsNone(pub.full_text_ref)
        [row] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual(row.links, [])
        self.assertIn(approved_pdf_id(url), row.revoked_pdf_ids)

    def test_withdrawal_after_dedup_removes_inherited_text_without_code_links(self) -> None:
        self.assertIsNone(self._withdraw_inherited_pdf([]).full_text)

    def test_withdrawal_after_dedup_preserves_independent_primary_text(self) -> None:
        publication = self._withdraw_inherited_pdf(["https://publisher.org/native.pdf"])
        self.assertEqual(publication.full_text.strip(), "Native text")

    def _withdraw_inherited_pdf(self, native_urls: list[str]) -> Publication:
        from pauk.graph.overrides import SET, deactivate_override, record_override
        from pauk.pipeline.stages.dedup import DedupStage
        from pauk.urls import approved_pdf_id

        self.prepared.write_models("publications", [
            Publication(id=key, title="Paper", doi="10.1/X", journal="Journal",
                        pdf_urls=native_urls if key == "W2" else [])
            for key in ("W1", "W2")
        ])
        for key in ("W1", "W2"):
            record_override(self.db, "Publication", key, SET,
                            append_fields={"pdf_urls": [f"https://publisher.org/{key}.pdf"]})
        with (
            patch("pauk.pipeline.stages.code_links.HttpClient.get_bytes", return_value=_make_pdf_bytes("Native text")),
            patch("pauk.pipeline.stages.code_links.download_public_pdf", return_value=_make_pdf_bytes("Reviewed text")),
        ):
            CodeLinksStage(self.prepared, self.raw, self.config).run()
            deactivate_override(self.db, "Publication", "W1")
            CodeLinksStage(self.prepared, self.raw, self.config).run()
            self.assertEqual(DedupStage(self.prepared, self.raw, self.config)._dedup_publications(), {"W2": "W1"})
            [merged] = self.prepared.read_models("publications", Publication)
            self.assertIn("Reviewed text", merged.full_text)
            deactivate_override(self.db, "Publication", "W2")
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, self.config).run()["publications"], 1)
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, self.config).run()["publications"], 0)
        [publication] = self.prepared.read_models("publications", Publication)
        [links] = self.prepared.read_models("repo_links", RepoLink)
        self.assertIn(approved_pdf_id("https://publisher.org/W2.pdf"), links.revoked_pdf_ids)
        return publication

    def test_approved_pdf_does_not_hide_primary_download_failure(self) -> None:
        from pauk.graph.overrides import SET, record_override

        primary = "https://publisher.org/main.pdf"
        extra = "https://publisher.org/additional.pdf"
        repo = "https://github.com/org/native"
        self.prepared.write_models("publications", [Publication(id="W1", title="Paper", pdf_urls=[primary])])
        record_override(self.db, "Publication", "W1", SET, append_fields={"pdf_urls": [extra]})
        with (
            patch("pauk.pipeline.stages.code_links.HttpClient.get_bytes",
                  side_effect=[TimeoutError("timeout"), _make_pdf_bytes(repo)]) as download,
            patch("pauk.pipeline.stages.code_links.download_public_pdf",
                  return_value=_make_pdf_bytes("Additional text")) as approved,
        ):
            CodeLinksStage(self.prepared, self.raw, self.config).run()
            [pub] = self.prepared.read_models("publications", Publication)
            self.assertEqual(pub.processing["code_links"].status, ProcessingStatus.FAILED)
            self.assertIn("timeout", pub.processing["code_links"].error)
            self.assertIn("Additional text", pub.full_text)
            CodeLinksStage(self.prepared, self.raw, self.config).run()
        self.assertEqual([call.args[0] for call in download.call_args_list], [primary, primary])
        approved.assert_called_once()
        [pub] = self.prepared.read_models("publications", Publication)
        self.assertEqual(pub.processing["code_links"].status, ProcessingStatus.COMPLETED)
        self.assertIn("Additional text", pub.full_text)
        self.assertIn(repo, pub.full_text)

    def test_offline_withdrawal_ignores_same_pdf_approved_for_unrelated_publication(self) -> None:
        from dataclasses import replace

        from neo4j.exceptions import ServiceUnavailable

        from pauk.graph.overrides import SET, deactivate_override, record_override
        from pauk.urls import approved_pdf_id

        config = replace(self.config, neo4j_password="test-only")
        url = "https://publisher.org/shared.pdf"
        self.prepared.write_models("publications", [Publication(id=key, title=key) for key in ("W1", "W2")])
        for key in ("W1", "W3"):
            record_override(self.db, "Publication", key, SET, append_fields={"pdf_urls": [url]})
        with (
            patch("pauk.pipeline.stages.code_links.Neo4jClient") as client,
            patch("pauk.pipeline.stages.code_links.download_public_pdf",
                  return_value=_make_pdf_bytes("https://github.com/org/repo")),
        ):
            lookup = client.return_value.fetch_merged_id_map
            lookup.return_value = {"W3": "W2"}
            CodeLinksStage(self.prepared, self.raw, config).run()
            deactivate_override(self.db, "Publication", "W1")
            lookup.side_effect = ServiceUnavailable("offline")
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, config).run()["publications"], 1)
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, config).run()["publications"], 0)
        publications = {pub.id: pub for pub in self.prepared.read_models("publications", Publication)}
        rows = {row.publication_id: row for row in self.prepared.read_models("repo_links", RepoLink)}
        self.assertEqual(rows["W1"].links, [])
        self.assertEqual(rows["W1"].revoked_pdf_ids, [approved_pdf_id(url)])
        self.assertIsNone(publications["W1"].full_text)
        self.assertEqual(rows["W2"].revoked_pdf_ids, [])
        self.assertEqual(rows["W2"].links[0].occurrences[0].pdf_id, approved_pdf_id(url))
        self.assertIn("https://github.com/org/repo", publications["W2"].full_text)

    def test_offline_legacy_key_retains_graph_only_approval_until_alias_lookup_recovers(self) -> None:
        from dataclasses import replace

        from neo4j.exceptions import ServiceUnavailable

        from pauk.graph.overrides import SET, record_override
        from pauk.urls import approved_pdf_id

        config = replace(self.config, neo4j_password="test-only")
        url = "https://publisher.org/shared.pdf"
        key = approved_pdf_id(url)
        record_override(self.db, "Publication", "W3", SET, append_fields={"pdf_urls": [url]})
        state = ProcessingState(status=ProcessingStatus.COMPLETED_EMPTY, request_key=key)
        self.prepared.write_models("publications", [
            Publication(id="W2", title="Paper", full_text="Original", processing={"code_links": state}),
        ])
        self.prepared.write_models("repo_links", [RepoLink(publication_id="W2")])
        PdfStore(self.db, config.pdf_dir).save(key, _make_pdf_bytes("Original"), source_url=url)
        with patch("pauk.pipeline.stages.code_links.Neo4jClient") as client:
            lookup = client.return_value.fetch_merged_id_map
            lookup.side_effect = ServiceUnavailable("offline")
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, config).run()["publications"], 0)
            lookup.side_effect = None
            lookup.return_value = {"W3": "W2"}
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, config).run()["publications"], 1)
            [pub] = self.prepared.read_models("publications", Publication)
            self.assertIn("Original", pub.full_text)
            self.assertIn("pdf-owner-W3", pub.processing["code_links"].request_key.split(","))
            lookup.side_effect = ServiceUnavailable("offline")
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, config).run()["publications"], 0)

    def test_offline_dedup_with_legacy_donor(self) -> None:
        self._check_mixed_pdf_approvals(legacy="W2", tracked="W1")

    def test_offline_dedup_with_legacy_survivor(self) -> None:
        self._check_mixed_pdf_approvals(legacy="W1", tracked="W2")

    def _check_mixed_pdf_approvals(self, legacy: str, tracked: str) -> None:
        from pauk.graph.overrides import SET, deactivate_override, record_override
        from pauk.pipeline.stages.dedup import DedupStage
        from pauk.urls import approved_pdf_id

        old, shared = "https://publisher.org/old.pdf", "https://publisher.org/shared.pdf"
        for owner, url in (("W3", old), (tracked, shared), ("W4", shared)):
            record_override(self.db, "Publication", owner, SET, append_fields={"pdf_urls": [url]})
        store = PdfStore(self.db, self.config.pdf_dir)
        for url, repo in ((old, legacy), (shared, tracked)):
            store.save(approved_pdf_id(url), _make_pdf_bytes(f"https://github.com/org/{repo}"), source_url=url)
        keys = {legacy: approved_pdf_id(old), tracked: f"{approved_pdf_id(shared)},pdf-owner-{tracked}"}
        self.prepared.write_models("publications", [
            Publication(id=key, title="Paper", doi="10.1/X", journal="Journal",
                        processing={"code_links": ProcessingState(status=ProcessingStatus.COMPLETED, request_key=value)})
            for key, value in keys.items()
        ])
        self.assertEqual(DedupStage(self.prepared, self.raw, self.config)._dedup_publications(), {"W2": "W1"})
        stage = CodeLinksStage(self.prepared, self.raw, self.config)
        with patch("pauk.pipeline.stages.code_links._published_aliases", return_value=None) as lookup:
            self.assertEqual(stage.run()["publications"], 1)
            self.assertEqual(stage.run()["publications"], 0)
            [row] = self.prepared.read_models("repo_links", RepoLink)
            self.assertCountEqual([link.url for link in row.links], [f"https://github.com/org/{k}" for k in keys])
            deactivate_override(self.db, "Publication", tracked)
            self.assertEqual(stage.run()["publications"], 1)
            self.assertEqual(stage.run()["publications"], 0)
            [row] = self.prepared.read_models("repo_links", RepoLink)
            self.assertEqual(row.revoked_pdf_ids, [approved_pdf_id(shared)])
            self.assertEqual([link.url for link in row.links], [f"https://github.com/org/{legacy}"])
            lookup.return_value = {legacy: {legacy, "W3"}}
            self.assertEqual(stage.run()["publications"], 1)
            self.assertEqual(stage.run()["publications"], 0)
        [pub] = self.prepared.read_models("publications", Publication)
        self.assertEqual(pub.processing["code_links"].request_key, f"{approved_pdf_id(old)},pdf-owner-W3")

    def test_approved_retry_keeps_positive_abstract_verdict(self) -> None:
        from pauk.graph.overrides import SET, record_override
        from pauk.pipeline.stages.link_relevance import LinkRelevanceStage

        repo = "https://github.com/org/repo"
        self.prepared.write_models("publications", [Publication(id="W1", title="Paper", abstract=repo)])
        CodeLinksStage(self.prepared, self.raw, self.config).run()
        [row] = self.prepared.read_models("repo_links", RepoLink)
        row.links[0].classification_status = ClassificationStatus.CLASSIFIED
        row.links[0].is_relevant = True
        self.prepared.write_models("repo_links", [row])
        LinkRelevanceStage(self.prepared, self.raw, self.config).run()
        record_override(self.db, "Publication", "W1", SET, append_fields={"pdf_urls": ["https://publisher.org/a.pdf"]})
        with patch("pauk.pipeline.stages.code_links.download_public_pdf",
                   side_effect=[TimeoutError("timeout"), _make_pdf_bytes("No code")]):
            for expected in (ProcessingStatus.FAILED, ProcessingStatus.COMPLETED):
                CodeLinksStage(self.prepared, self.raw, self.config).run()
                LinkRelevanceStage(self.prepared, self.raw, self.config).run()
                [pub] = self.prepared.read_models("publications", Publication)
                self.assertEqual(pub.processing["code_links"].status, expected)
                self.assertEqual(pub.processing["link_relevance"].status, ProcessingStatus.COMPLETED)
                self.assertTrue(pub.has_code)
                self.assertEqual(pub.code_url, f'["{repo}"]')

    def test_automatic_retries_preserve_independent_positive_links_after_rediscovery(self):
        manual = CodeLink(url="http://github.com/Org/Manual.git/", is_relevant=True,
                          llm_reason="manual", llm_confidence=1.0, availability="available")
        self.prepared.write_models("publications", [Publication(
            id="W1", title="Test paper", abstract="https://github.com/org/manual and https://github.com/org/current",
            processing={"code_links": ProcessingState(status=ProcessingStatus.FAILED),
                        "link_relevance": ProcessingState(status=ProcessingStatus.COMPLETED)},
        )])
        self.prepared.write_models("repo_links", [RepoLink(publication_id="W1", links=[
            manual, CodeLink(url="https://github.com/org/stale", is_relevant=True,
                             occurrences=[LinkOccurrence(source="abstract", context="old")]),
        ])])
        CodeLinksStage(self.prepared, self.raw, self.config).run()
        links = next(self.prepared.read_models("repo_links", RepoLink)).links
        self.assertEqual([link.url for link in links], [manual.url, "https://github.com/org/current"])
        expected_manual = manual.model_copy(update={"repository_history_pending": True})
        self.assertEqual(links[0], expected_manual)
        self.assertEqual(links[1].classification_status, ClassificationStatus.PENDING)
        self.assertEqual(links[1].availability, "unchecked")
        self.assertTrue(links[1].occurrences)
        publication = next(self.prepared.read_models("publications", Publication))
        self.assertEqual(publication.processing["link_relevance"].status, ProcessingStatus.NOT_STARTED)
        publication.abstract = None
        publication.processing["code_links"].status = ProcessingStatus.FAILED
        self.prepared.upsert_models("publications", [publication])

        CodeLinksStage(self.prepared, self.raw, self.config).run()

        links = next(self.prepared.read_models("repo_links", RepoLink)).links
        self.assertEqual(links, [expected_manual])
        publication = next(self.prepared.read_models("publications", Publication))
        self.assertEqual(publication.processing["code_links"].result_count, 1)

    def test_uuid_source_cache_replaces_prior_evidence_once_across_source_and_legacy_aliases(self):
        source_key = "openalex:W1"
        publication_id = "pub_existing"
        self.prepared.write_models("publications", [Publication(
            id=publication_id, title="Source-backed publication", schema_version=2,
            source_keys=[source_key], source_records=[{"key": source_key, "source": "openalex", "source_id": source_key.split(":", 1)[1]}],
            merged_ids=["W1"], versions=[{"openalex_id": "W1"}], full_text="Old full text",
            processing={"code_links": ProcessingState(status=ProcessingStatus.FAILED)},
        )])
        self.prepared.write_models("repo_links", [RepoLink(publication_id=publication_id, links=[
            CodeLink(url="https://github.com/org/stale", occurrences=[LinkOccurrence(
                source="pdf_text", pdf_id=source_key, page_number=1, context="Old source evidence",
            )]),
            CodeLink(url="https://github.com/org/stale-alias", occurrences=[LinkOccurrence(
                source="pdf_text", pdf_id="W1", page_number=1, context="Old legacy alias evidence",
            )]),
        ])])
        pdf = _make_pdf_bytes("Fresh source code https://github.com/org/current")
        store = PdfStore(self.db, self.config.pdf_dir)
        store.save(source_key, pdf)
        self.assertEqual(store.cache_identity("W1"), store.cache_identity(source_key))
        with patch("pauk.pipeline.stages.code_links._extract_pdf", wraps=_extract_pdf) as extract, patch(
            "pauk.pipeline.stages.code_links.HttpClient.get_bytes", side_effect=AssertionError("no download expected"),
        ) as download:
            stage = CodeLinksStage(self.prepared, self.raw, self.config)
            stage.run()
        extract.assert_called_once_with(pdf)
        download.assert_not_called()
        publication = next(self.prepared.read_models("publications", Publication))
        self.assertEqual(publication.processing["code_links"].status, ProcessingStatus.COMPLETED)
        self.assertIsNone(publication.processing["code_links"].error)
        self.assertEqual(publication.full_text, "Fresh source code https://github.com/org/current\n")
        [link] = next(self.prepared.read_models("repo_links", RepoLink)).links
        self.assertEqual(link.url, "https://github.com/org/current")
        self.assertEqual([(occurrence.pdf_id, occurrence.page_number) for occurrence in link.occurrences],
                         [(source_key, 1)])

    def test_distinct_source_cache_is_parsed_once_and_missing_source_stays_failed(self):
        self.prepared.write_models("publications", [Publication(
            id="pub_existing", title="Two source PDFs", schema_version=2,
            source_records=[{"source": "openalex", "source_id": "W1"}, {"source": "openalex", "source_id": "W2"}],
            merged_ids=["W1", "W2"],
        )])
        store = PdfStore(self.db, self.config.pdf_dir)
        for source_key, name in (("openalex:W1", "primary"), ("openalex:W2", "second")):
            store.save(source_key, _make_pdf_bytes(f"Source code https://github.com/org/{name}"))
        self.prepared.write_models("repo_links", [RepoLink(publication_id="pub_existing", links=[
            CodeLink(url="https://github.com/org/missing", occurrences=[LinkOccurrence(
                source="pdf_text", pdf_id="openalex:W3", page_number=2, context="Missing source evidence",
            )]),
        ])])
        with patch("pauk.pipeline.stages.code_links._extract_pdf", wraps=_extract_pdf) as extract:
            CodeLinksStage(self.prepared, self.raw, self.config).run()
        self.assertEqual(extract.call_count, 2)
        publication = next(self.prepared.read_models("publications", Publication))
        self.assertEqual(publication.processing["code_links"].status, ProcessingStatus.FAILED)
        self.assertIn("openalex:W3", publication.processing["code_links"].error)
        links = next(self.prepared.read_models("repo_links", RepoLink)).links
        self.assertCountEqual([(link.url, [occurrence.pdf_id for occurrence in link.occurrences]) for link in links], [
            ("https://github.com/org/primary", ["openalex:W1"]),
            ("https://github.com/org/second", ["openalex:W2"]),
            ("https://github.com/org/missing", ["openalex:W3"]),
        ])

    def test_corrupt_source_cache_is_recovered_from_its_own_record_before_aggregate_urls(self):
        first_url = "https://example.org/w1.pdf"
        second_url = "https://example.org/w2.pdf"
        for native_doi in (False, True):
            with self.subTest(native_doi=native_doi):
                publication_id = f"pub_source_{native_doi}"
                first_key = f"openalex:W1{int(native_doi)}"
                second_key = f"openalex:W2{int(native_doi)}"
                self.prepared.write_models(
                    "publications",
                    [
                        Publication(
                            id=publication_id,
                            title="Two sources",
                            schema_version=2,
                            pdf_urls=[second_url, first_url],
                            doi="10.1234/journal",
                            source_records=[
                                {
                                    "key": first_key, "source": "openalex", "source_id": first_key.split(":", 1)[1],
                                    "pdf_urls": [] if native_doi else [first_url],
                                    "doi": "10.48550/arXiv.2401.12345" if native_doi else None,
                                },
                                {"key": second_key, "source": "openalex", "source_id": second_key.split(":", 1)[1], "pdf_urls": [second_url], "doi": "10.1234/journal"},
                            ],
                        )
                    ],
                )
                store = PdfStore(self.db, self.config.pdf_dir)
                store.save(first_key, b"broken primary PDF")
                current = _make_pdf_bytes("Recovered W1 code https://github.com/org/current")
                request = "get_bytes_with_url" if native_doi else "get_bytes"
                response = (current, "https://arxiv.org/pdf/2401.12345") if native_doi else current
                with patch(f"pauk.pipeline.stages.code_links.HttpClient.{request}", return_value=response) as download:
                    CodeLinksStage(self.prepared, self.raw, self.config).run()
                download.assert_called_once()
                self.assertEqual(
                    download.call_args.args,
                    ("https://arxiv.org/pdf/2401.12345" if native_doi else first_url,),
                )
                self.assertEqual(store.read(first_key), current)
                self.assertFalse(store.exists(second_key))
                publication = next(self.prepared.read_models("publications", Publication))
                self.assertEqual(publication.processing["code_links"].status, ProcessingStatus.COMPLETED)
                [link] = next(self.prepared.get_models("repo_links", [publication_id], RepoLink)).links
                self.assertEqual([occurrence.pdf_id for occurrence in link.occurrences], [first_key])

    def test_other_source_fallback_keeps_failed_owners_cache_and_evidence_until_recovery(self):
        first_key, second_key = "openalex:W1", "openalex:W2"
        first_url, second_url = "https://example.org/w1.pdf", "https://example.org/w2.pdf"
        self.prepared.write_models(
            "publications",
            [
                Publication(
                    id="pub_existing",
                    title="Two same-DOI sources",
                    schema_version=2,
                    pdf_urls=[second_url, first_url],
                    doi="10.1234/same",
                    source_records=[
                        {"key": first_key, "source": "openalex", "source_id": first_key.split(":", 1)[1], "pdf_urls": [first_url], "doi": "10.1234/same"},
                        {"key": second_key, "source": "openalex", "source_id": second_key.split(":", 1)[1], "pdf_urls": [second_url], "doi": "10.1234/same"},
                    ],
                    full_text="Previous W1 text",
                    processing={"code_links": ProcessingState(status=ProcessingStatus.FAILED)},
                )
            ],
        )
        old = LinkOccurrence(source="pdf_text", pdf_id=first_key, page_number=2, context="Previous W1 evidence")
        self.prepared.write_models(
            "repo_links",
            [
                RepoLink(
                    publication_id="pub_existing",
                    links=[
                        CodeLink(url="https://github.com/org/stale", occurrences=[old]),
                    ],
                )
            ],
        )
        store = PdfStore(self.db, self.config.pdf_dir)
        store.save(first_key, b"broken W1 PDF")
        second_pdf = _make_pdf_bytes("W2 code https://github.com/org/second")

        def unavailable_owner(url, **_):
            if url == first_url:
                raise RuntimeError("W1 unavailable")
            self.assertEqual(url, second_url)
            return second_pdf

        for attempt in (1, 2):
            with (
                self.subTest(attempt=attempt),
                patch(
                    "pauk.pipeline.stages.code_links.HttpClient.get_bytes",
                    side_effect=unavailable_owner,
                ) as download,
            ):
                stage = CodeLinksStage(self.prepared, self.raw, self.config)
                stage.run()
                self.assertEqual(
                    [call.args[0] for call in download.call_args_list],
                    [first_url, second_url] if attempt == 1 else [first_url],
                )
                self.assertEqual(store.read(first_key), b"broken W1 PDF")
                self.assertEqual(store.read(second_key), second_pdf)
                publication = next(self.prepared.read_models("publications", Publication))
                self.assertEqual(publication.processing["code_links"].status, ProcessingStatus.FAILED)
                self.assertIn("W1 unavailable", publication.processing["code_links"].error)
                self.assertEqual(publication.full_text, "Previous W1 text")
                links = next(self.prepared.read_models("repo_links", RepoLink)).links
                self.assertCountEqual(
                    [(link.url, [occurrence.pdf_id for occurrence in link.occurrences]) for link in links],
                    [
                        ("https://github.com/org/second", [second_key]),
                        ("https://github.com/org/stale", [first_key]),
                    ],
                )
                stale_link = next(link for link in links if link.url == "https://github.com/org/stale")
                self.assertEqual(stale_link.occurrences, [old])
        first_pdf = _make_pdf_bytes("W1 recovered https://github.com/org/first")
        with patch("pauk.pipeline.stages.code_links.HttpClient.get_bytes", return_value=first_pdf) as download:
            CodeLinksStage(self.prepared, self.raw, self.config).run()
        download.assert_called_once()
        self.assertEqual(download.call_args.args, (first_url,))
        publication = next(self.prepared.read_models("publications", Publication))
        self.assertEqual(publication.processing["code_links"].status, ProcessingStatus.COMPLETED)
        links = next(self.prepared.read_models("repo_links", RepoLink)).links
        self.assertCountEqual(
            [(link.url, [occurrence.pdf_id for occurrence in link.occurrences]) for link in links],
            [
                ("https://github.com/org/first", [first_key]),
                ("https://github.com/org/second", [second_key]),
            ],
        )

    def test_cached_other_pdf_does_not_block_retrying_missing_primary_with_saved_evidence(self):
        first_key, second_key = "openalex:W1", "openalex:W2"
        first_url, other_url = "https://example.org/w1.pdf", "https://example.org/other.pdf"
        self.prepared.write_models(
            "publications",
            [
                Publication(
                    id="pub_retry_primary",
                    title="Primary temporarily unavailable",
                    schema_version=2,
                    pdf_urls=[first_url, other_url],
                    source_records=[
                        {"key": first_key, "source": "openalex", "source_id": "W1", "pdf_urls": [first_url]},
                        {"key": second_key, "source": "openalex", "source_id": "W2", "pdf_urls": [other_url]},
                    ],
                    processing={"code_links": ProcessingState(status=ProcessingStatus.FAILED)},
                )
            ],
        )
        old = LinkOccurrence(source="pdf_text", pdf_id=first_key, page_number=1, context="Saved W1 evidence")
        self.prepared.write_models(
            "repo_links",
            [
                RepoLink(
                    publication_id="pub_retry_primary",
                    links=[CodeLink(url="https://github.com/org/stale", occurrences=[old])],
                )
            ],
        )
        other_pdf = _make_pdf_bytes("Other PDF https://github.com/org/other")
        first_pdf = _make_pdf_bytes("Recovered W1 https://github.com/org/first")
        store = PdfStore(self.db, self.config.pdf_dir)
        self.assertFalse(store.exists(first_key))

        def first_run(url, **_):
            if url == first_url:
                raise RuntimeError("w1.pdf temporarily unavailable")
            self.assertEqual(url, other_url)
            return other_pdf

        with patch("pauk.pipeline.stages.code_links.HttpClient.get_bytes", side_effect=first_run) as download:
            CodeLinksStage(self.prepared, self.raw, self.config).run()
        self.assertEqual([call.args[0] for call in download.call_args_list], [first_url, other_url])
        self.assertFalse(store.exists(first_key))
        self.assertTrue(store.exists(second_key))
        publication = next(self.prepared.read_models("publications", Publication))
        self.assertEqual(publication.processing["code_links"].status, ProcessingStatus.FAILED)

        # Second run: w1.pdf is available again; cached other.pdf must not block retrying w1.pdf.
        with patch("pauk.pipeline.stages.code_links.HttpClient.get_bytes", return_value=first_pdf) as download:
            CodeLinksStage(self.prepared, self.raw, self.config).run()
        download.assert_called_once()
        self.assertEqual(download.call_args.args, (first_url,))
        self.assertTrue(store.exists(first_key))
        publication = next(self.prepared.read_models("publications", Publication))
        self.assertEqual(publication.processing["code_links"].status, ProcessingStatus.COMPLETED)
        links = next(self.prepared.read_models("repo_links", RepoLink)).links
        self.assertCountEqual(
            [(link.url, [occurrence.pdf_id for occurrence in link.occurrences]) for link in links],
            [
                ("https://github.com/org/first", [first_key]),
                ("https://github.com/org/other", [second_key]),
            ],
        )

    def test_unattributed_aggregate_fallback_uses_its_url_not_the_broken_source_key(self):
        url = "https://example.org/other.pdf"
        source_key = "openalex:W1"
        self.prepared.write_models(
            "publications",
            [
                Publication(
                    id="pub_existing",
                    title="Source with incomplete metadata",
                    schema_version=2,
                    source_records=[{"key": source_key, "source": "openalex", "source_id": source_key.split(":", 1)[1]}],
                    pdf_urls=[url],
                )
            ],
        )
        store = PdfStore(self.db, self.config.pdf_dir)
        store.save(source_key, b"broken source cache")
        pdf = _make_pdf_bytes("Other PDF https://github.com/org/other")
        with patch("pauk.pipeline.stages.code_links.HttpClient.get_bytes", return_value=pdf) as download:
            CodeLinksStage(self.prepared, self.raw, self.config).run()
        download.assert_called_once()
        self.assertEqual(download.call_args.args, (url,))
        self.assertEqual(store.read(source_key), b"broken source cache")
        self.assertEqual(store.read("pub_existing"), pdf)
        [link] = next(self.prepared.read_models("repo_links", RepoLink)).links
        self.assertEqual([occurrence.pdf_id for occurrence in link.occurrences], ["pub_existing"])
        publication = next(self.prepared.read_models("publications", Publication))
        self.assertEqual(publication.processing["code_links"].status, ProcessingStatus.FAILED)

    def test_previous_url_identity_recovers_a_source_subdirectory_cache_across_groups(self):
        url = "https://arxiv.org/pdf/2401.12345"
        self.prepared.write_models(
            "publications",
            [
                Publication(
                    id="pub_existing",
                    title="Old arXiv extraction",
                    full_text="Stale text",
                    processing={"code_links": ProcessingState(status=ProcessingStatus.FAILED)},
                )
            ],
        )
        other = PreparedStore(self.db, "other")
        other.write_models(
            "repo_links",
            [
                RepoLink(
                    publication_id="pub_existing",
                    links=[
                        CodeLink(
                            url="https://github.com/org/stale",
                            occurrences=[
                                LinkOccurrence(
                                    source="pdf_text",
                                    pdf_id=url,
                                    page_number=2,
                                    context="Old URL-keyed evidence",
                                )
                            ],
                        ),
                    ],
                )
            ],
        )
        path = self.config.pdf_dir / "sources" / f"{sha256(url.encode()).hexdigest()}.pdf"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"corrupt legacy PDF")
        with patch(
            "pauk.pipeline.stages.code_links.HttpClient.get_bytes", side_effect=AssertionError("cache only")
        ) as download:
            CodeLinksStage(self.prepared, self.raw, self.config).run()
            publication = next(self.prepared.read_models("publications", Publication))
            self.assertEqual(publication.processing["code_links"].status, ProcessingStatus.FAILED)
            self.assertIn(url, publication.processing["code_links"].error)
            [link] = next(self.prepared.read_models("repo_links", RepoLink)).links
            self.assertEqual(link.url, "https://github.com/org/stale")
            self.assertEqual(link.occurrences[0].pdf_id, url)
            path.write_bytes(_make_pdf_bytes("Restored arXiv code https://github.com/org/current"))
            stage = CodeLinksStage(self.prepared, self.raw, self.config)
            stage.run()
        download.assert_not_called()
        publication = next(self.prepared.read_models("publications", Publication))
        self.assertEqual(publication.processing["code_links"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(publication.full_text, "Restored arXiv code https://github.com/org/current\n")
        [link] = next(self.prepared.read_models("repo_links", RepoLink)).links
        self.assertEqual(link.url, "https://github.com/org/current")
        self.assertEqual([(occurrence.pdf_id, occurrence.page_number) for occurrence in link.occurrences], [(url, 1)])
        self.assertCountEqual(self.db.repo_links.find_one({"_id": "pub_existing"})["groups"], ["sample", "other"])

    def test_native_arxiv_doi_is_a_direct_pdf_candidate_without_urls_or_crawler(self):
        for doi in ("10.48550/arXiv.2401.12345", "https://doi.org/10.48550/arxiv.2401.12345"):
            with self.subTest(doi=doi):
                publication_id = "W1" if doi.startswith("10.") else "W2"
                self.prepared.write_models(
                    "publications", [Publication(id=publication_id, title="arXiv paper", doi=doi)]
                )
                pdf = _make_pdf_bytes("Native arXiv code https://github.com/org/native")
                with patch("pauk.pipeline.stages.code_links.HttpClient.get_bytes_with_url",
                           return_value=(pdf, "https://arxiv.org/pdf/2401.12345")) as download:
                    CodeLinksStage(self.prepared, self.raw, self.config).run()
                download.assert_called_once()
                self.assertEqual(download.call_args.args, ("https://arxiv.org/pdf/2401.12345",))
                publication = next(self.prepared.read_models("publications", Publication))
                self.assertEqual(publication.processing["code_links"].status, ProcessingStatus.COMPLETED)
                self.assertEqual(PdfStore(self.db, self.config.pdf_dir).read(publication_id), pdf)
                [link] = next(self.prepared.get_models("repo_links", [publication_id], RepoLink)).links
                self.assertEqual(link.url, "https://github.com/org/native")
                self.assertEqual(link.occurrences[0].pdf_id, publication_id)

    def test_native_arxiv_download_and_parse_failures_remain_retryable_without_crawler(self):
        self.prepared.write_models(
            "publications",
            [
                Publication(
                    id="W1",
                    title="arXiv paper",
                    doi="10.48550/arXiv.2401.12345",
                    abstract="See https://github.com/org/abstract",
                )
            ],
        )
        pdf = _make_pdf_bytes("Native arXiv code https://github.com/org/native")
        with patch(
            "pauk.pipeline.stages.code_links.HttpClient.get_bytes_with_url",
            side_effect=[
                RuntimeError("arXiv unavailable"),
                (b"<html>not a PDF</html>", "https://arxiv.org/pdf/2401.12345"),
                (pdf, "https://arxiv.org/pdf/2401.12345"),
            ],
        ) as download:
            for attempt in (1, 2, 3):
                CodeLinksStage(self.prepared, self.raw, self.config).run()
                publication = next(self.prepared.read_models("publications", Publication))
                state = publication.processing["code_links"]
                self.assertEqual(state.attempts, attempt)
                self.assertEqual(state.status, ProcessingStatus.COMPLETED if attempt == 3 else ProcessingStatus.FAILED)
                self.assertEqual(PdfStore(self.db, self.config.pdf_dir).exists("W1"), attempt == 3)
                links = next(self.prepared.read_models("repo_links", RepoLink)).links
                self.assertEqual(
                    [link.url for link in links],
                    ["https://github.com/org/abstract"] + (["https://github.com/org/native"] if attempt == 3 else []),
                )
        self.assertEqual([call.args[0] for call in download.call_args_list], ["https://arxiv.org/pdf/2401.12345"] * 3)

    def test_completed_work_claims_other_groups_evidence_without_downloading_again(self):
        done = ProcessingState(status=ProcessingStatus.COMPLETED, attempts=1)
        self.prepared.write_models("publications", [Publication(
            id="W1", title="Shared paper", pdf_urls=["https://example.org/paper.pdf"],
            processing={"code_links": done, "link_relevance": done},
        )])
        link = CodeLink(url="https://github.com/org/shared", is_relevant=True,
                        classification_status=ClassificationStatus.CLASSIFIED)
        other = PreparedStore(self.db, "other")
        other.write_models("repo_links", [RepoLink(publication_id="W1", links=[link])])

        with patch("pauk.pipeline.stages.code_links.HttpClient") as http:
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, self.config).run()["publications"], 1)
            self.assertEqual(CodeLinksStage(self.prepared, self.raw, self.config).run()["publications"], 0)
            http.assert_not_called()
        self.assertEqual(next(self.prepared.read_models("repo_links", RepoLink)).links, [link])
        self.assertEqual(next(other.read_models("repo_links", RepoLink)).links, [link])
        self.assertEqual(next(self.prepared.read_models("publications", Publication)).processing["link_relevance"], done)

    def test_rebuilt_empty_evidence_clears_legacy_positive_assessment(self):
        done = ProcessingState(status=ProcessingStatus.COMPLETED, attempts=1, result_count=1)
        self.prepared.write_models("publications", [Publication(
            id="W1", title="Paper", has_code=True, code_url='["https://github.com/org/stale"]',
            processing={"code_links": done, "link_relevance": done},
        )])
        CodeLinksStage(self.prepared, self.raw, self.config).run()
        LinkRelevanceStage(self.prepared, self.raw, self.config).run()
        pub = next(self.prepared.read_models("publications", Publication))
        self.assertFalse(pub.has_code)
        self.assertIsNone(pub.code_url)
        self.assertEqual(pub.processing["link_relevance"].status, ProcessingStatus.COMPLETED_EMPTY)
        self.assertEqual(CodeLinksStage(self.prepared, self.raw, self.config).run()["publications"], 0)

    def test_first_completion_write_can_fail_after_evidence_is_saved(self):
        url = "https://github.com/org/repo"
        self.prepared.write_models("publications", [Publication(id="W1", title="Paper", abstract=url)])
        update = self.db.publications.update_one

        def interrupt_completion(query, fields, **options):
            state = fields.get("$set", {}).get("_processing", {}).get("code_links", {})
            if state.get("status") == ProcessingStatus.COMPLETED:
                raise RuntimeError("interrupted")
            return update(query, fields, **options)

        with (
            patch.object(self.db.publications, "update_one", side_effect=interrupt_completion),
            self.assertRaisesRegex(RuntimeError, "interrupted"),
        ):
            CodeLinksStage(self.prepared, self.raw, self.config).run()
        self.assertEqual(next(self.prepared.read_models("repo_links", RepoLink)).links[0].url, url)
        self.assertNotIn("code_links", next(self.prepared.read_models("publications", Publication)).processing)
        self.assertEqual(CodeLinksStage(self.prepared, self.raw, self.config).run()["publications"], 1)
        self.assertEqual(CodeLinksStage(self.prepared, self.raw, self.config).run()["publications"], 0)

    def test_failed_forced_evidence_write_leaves_publication_retryable(self):
        pub = Publication(id="W1", title="Paper", abstract="https://github.com/org/repo")
        self.prepared.write_models("publications", [pub])
        CodeLinksStage(self.prepared, self.raw, self.config).run()
        with (
            patch.object(self.db.repo_links, "update_one", side_effect=RuntimeError("interrupted")),
            self.assertRaisesRegex(RuntimeError, "interrupted"),
        ):
            CodeLinksStage(self.prepared, self.raw, self.config, force=True).run()
        saved = next(self.prepared.read_models("publications", Publication))
        self.assertEqual(saved.processing["code_links"].status, ProcessingStatus.NOT_STARTED)
        self.assertEqual(CodeLinksStage(self.prepared, self.raw, self.config).run()["publications"], 1)
        self.assertEqual(CodeLinksStage(self.prepared, self.raw, self.config).run()["publications"], 0)

    def test_retry_reads_independent_links_by_id_without_replacing_other_groups(self):
        manual = CodeLink(url="https://github.com/org/manual", is_relevant=True, llm_reason="manual")
        other = PreparedStore(self.db, "other")
        other.write_models("repo_links", [RepoLink(publication_id="W1", links=[manual]),
                                         RepoLink(publication_id="W3")])
        self.prepared.write_models("publications", [Publication(id="W1", title="Another group touched this paper")])
        self.assertEqual(list(self.prepared.read_models("repo_links", RepoLink)), [])

        CodeLinksStage(self.prepared, self.raw, self.config).run()

        self.assertEqual(next(self.prepared.read_models("repo_links", RepoLink)).links, [manual])
        self.assertCountEqual(self.db.repo_links.find_one({"_id": "W1"})["groups"], ["sample", "other"])
        self.assertEqual(self.db.repo_links.find_one({"_id": "W3"})["groups"], ["other"])


if __name__ == "__main__":
    unittest.main()
