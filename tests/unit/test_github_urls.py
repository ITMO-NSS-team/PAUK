import json
import subprocess
import sys
import unittest
from pathlib import Path

from pauk.pipeline.stages.code_links import _collect_occurrences, _normalize_ligatures, _occurrences_in_text


class CollectOccurrencesTest(unittest.TestCase):
    def test_keeps_distinct_occurrences_within_one_text(self):
        text = (
            "first https://github.com/org/repo "
            + "x" * 1200
            + " second https://github.com/org/repo again"
        )
        found = _occurrences_in_text(text, page_number=5)
        self.assertEqual(list(found), ["https://github.com/org/repo"])
        occurrences = found["https://github.com/org/repo"]
        self.assertEqual(len(occurrences), 2)
        self.assertEqual([occurrence.page_number for occurrence in occurrences], [5, 5])
        self.assertLess(occurrences[0].text_start, occurrences[1].text_start)

    def test_collect_merges_abstract_and_pages_in_order(self):
        # pdf_page_occurrences is a list of per-page dicts (what _extract_pdf
        # would hand back), not raw page text - build them the same way.
        occurrences = _collect_occurrences(
            "https://github.com/org/repo",
            [
                _occurrences_in_text("nothing here", 1),
                _occurrences_in_text("https://github.com/org/repo again", 2),
                _occurrences_in_text("https://github.com/other/x", 3),
            ],
        )
        self.assertEqual([o.page_number for o in occurrences["https://github.com/org/repo"]], [None, 2])
        self.assertEqual([o.page_number for o in occurrences["https://github.com/other/x"]], [3])


class GithubUrlRegexTest(unittest.TestCase):
    def test_long_owner_without_repo_does_not_backtrack(self):
        script = (
            "from pauk.pipeline.stages.code_links import GITHUB_URL; "
            "assert GITHUB_URL.search('github.com/' + 'a' * 200000 + ' end') is None"
        )
        subprocess.run([sys.executable, "-c", script], check=True, timeout=10, capture_output=True)

    def test_long_owner_only_urls_do_not_block_later_repository_links(self):
        # A subprocess bounds a regex hang without leaving the test runner blocked.
        script = (
            "import json\n"
            "from pauk.pipeline.stages.code_links import _occurrences_in_text\n"
            "owners = ['a' * 4096, 'a' * 4096 + '-\\n' + 'b' * 4096, 'a_' * 2048]\n"
            "print(json.dumps([list(_occurrences_in_text(\n"
            "    'https://github.com/' + owner + '\\nhttps://github.com/org/repo', None\n"
            ")) for owner in owners]))\n"
        )
        try:
            result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                                    check=True, timeout=10, cwd=Path(__file__).resolve().parents[2])
        except subprocess.TimeoutExpired:
            self.fail("GitHub URL matching hung on an owner-only URL")
        self.assertEqual(json.loads(result.stdout), [["https://github.com/org/repo"]] * 3)

    def test_matches_bare_domain_without_scheme(self):
        found = _occurrences_in_text("code at github.com/org/repo, see paper", None)
        self.assertEqual(list(found), ["https://github.com/org/repo"])

    def test_matches_bare_www_without_scheme(self):
        found = _occurrences_in_text("mirror: www.github.com/org/repo", None)
        self.assertEqual(list(found), ["https://github.com/org/repo"])

    def test_does_not_match_inside_a_longer_hostname(self):
        # "github.com" glued onto a preceding word/dot isn't a github.com host.
        found = _occurrences_in_text("see mygithub.com/org/repo and sub.github.com/org/repo", None)
        self.assertEqual(found, {})

    def test_truncates_a_deep_path_to_owner_repo(self):
        found = _occurrences_in_text("full path: https://github.com/org/repo/blob/main/README.md", None)
        self.assertEqual(list(found), ["https://github.com/org/repo"])

    def test_strips_assorted_trailing_punctuation(self):
        found = _occurrences_in_text("(see https://github.com/org/repo), it works!", None)
        self.assertEqual(list(found), ["https://github.com/org/repo"])

    def test_rejoins_a_repo_name_split_by_a_hyphenated_line_wrap(self):
        text = "https://github.com/org/detec-\ntron2 rocks"
        found = _occurrences_in_text(text, None)
        self.assertEqual(list(found), ["https://github.com/org/detectron2", "https://github.com/org/detec-tron2"])

    def test_rejoins_an_owner_name_split_by_a_hyphenated_line_wrap(self):
        text = "https://github.com/facebook-\nresearch/detectron2 is great"
        found = _occurrences_in_text(text, None)
        self.assertEqual(list(found), ["https://github.com/facebookresearch/detectron2",
                                       "https://github.com/facebook-research/detectron2"])

    def test_does_not_glue_the_next_sentence_onto_a_url_at_a_plain_line_break(self):
        # No hyphen at the break: nothing distinguishes a mid-URL wrap from an
        # ordinary sentence boundary, so this must NOT extend into "Not a link".
        text = "our code is at github.com/org/repo.\nNot a link: mygithub.com/should/not/match"
        found = _occurrences_in_text(text, None)
        self.assertEqual(list(found), ["https://github.com/org/repo"])

    def test_strips_a_sentence_glued_with_no_separator_at_all(self):
        # No newline anywhere here - a PDF kerning/footnote artifact renders
        # the next sentence with zero gap after the URL.
        found = _occurrences_in_text("Available at https://github.com/org/repo.We evaluate it next.", None)
        self.assertEqual(list(found), ["https://github.com/org/repo"])

    def test_strips_a_footnote_number_glued_after_a_period(self):
        found = _occurrences_in_text("Code: https://github.com/org/repo.12 citations so far.", None)
        self.assertEqual(list(found), ["https://github.com/org/repo"])

    def test_keeps_a_bare_trailing_digit_with_no_period(self):
        # Unsolvable ambiguity: a GitHub repo name can genuinely end in a digit
        # (detectron2), so this is left alone.
        found = _occurrences_in_text("Our tool https://github.com/org/repo1 does the job.", None)
        self.assertEqual(list(found), ["https://github.com/org/repo1"])

    def test_does_not_catch_a_url_wrapped_with_no_hyphen(self):
        # The accepted trade-off: safer than gluing unrelated text onto a match.
        found = _occurrences_in_text("code at https://github.com/org/\nrepo for details", None)
        self.assertEqual(found, {})


class NormalizeLigaturesTest(unittest.TestCase):
    def test_decomposes_common_ligatures(self):
        self.assertEqual(_normalize_ligatures("caﬀe"), "caffe")
        self.assertEqual(_normalize_ligatures("eﬃcient"), "efficient")

    def test_two_ligature_variants_of_the_same_repo_collapse_to_one_url(self):
        # PDF fonts render "ff" as one glyph (U+FB00), which \w matches as a
        # letter, so "caﬀe" and "caffe" must resolve to one repo (seen in a real
        # paper, arXiv:1512.02325).
        text = "See https://github.com/weiliu89/caﬀe and also https://github.com/weiliu89/caffe."
        found = _occurrences_in_text(_normalize_ligatures(text), None)
        self.assertEqual(list(found), ["https://github.com/weiliu89/caffe"])
