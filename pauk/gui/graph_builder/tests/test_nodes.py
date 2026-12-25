"""Unit tests for nodes.py."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from pauk.gui.graph_builder.nodes import RepoNodeBuilder, _parse_json_list, author_label, author_variants, dense_rank


class RepoNodeLabelTest(unittest.TestCase):
    def test_missing_names_use_url_then_key_without_changing_other_fields(self):
        cases = [
            (None, "https://github.com/ITMO-NSS-team/FEDOT.MAS", "FEDOT.MAS"),
            (True, "https://github.com/team/legacy", "legacy"),
            (None, True, "opaque_id_with_underscores"),
            ("", "https://github.com/ITMO-NSS-team/AutoJudge/", "AutoJudge"),
            ("  ", "https://github.com/team/long_repo.git?ref=main#readme", "long_repo"),
            (None, "https://gitlab.com/group/subgroup/repo", "repo"),
            (None, "https://github.com/team/My%20Repo", "My Repo"),
            (" real-name ", "https://github.com/team/old-name", "real-name"),
            ("x" * 100, None, "x" * 100),
            (None, None, "opaque_id_with_underscores"),
            (None, "https://[invalid", "opaque_id_with_underscores"),
            (None, "https://github.com/team", "opaque_id_with_underscores"),
            (None, "javascript:alert(1)", "opaque_id_with_underscores"),
        ]
        for name, url, expected in cases:
            with self.subTest(name=name, url=url):
                key = "opaque_id_with_underscores"
                row = dict(id=key, name=name, url=url, stars_num=7, description=None, has_readme=None)
                builder = RepoNodeBuilder(
                    {"repositories": [row]},
                    SimpleNamespace(repo_dept={key: "dept"}),
                    SimpleNamespace(g=lambda _: 3),
                    {key: 4},
                    {key: (1.5, 2.5)},
                )
                summary, details = builder.build()
                self.assertEqual(summary[0]["label"], expected)
                self.assertEqual((summary[0]["gx"], summary[0]["gy"]), (1.5, 2.5))
                self.assertEqual(summary[0]["key"], key)
                self.assertEqual(details[0]["url"], url or "")
                self.assertEqual(row["name"], name)


class ParseJsonListTest(unittest.TestCase):
    def test_valid_json_list_passes_through(self):
        self.assertEqual(_parse_json_list('["a", "b"]'), ["a", "b"])

    def test_none_or_empty_returns_empty_list(self):
        self.assertEqual(_parse_json_list(None), [])
        self.assertEqual(_parse_json_list(""), [])

    def test_malformed_json_returns_empty_list_not_raise(self):
        self.assertEqual(_parse_json_list("{not json"), [])

    def test_a_lone_json_object_is_wrapped_in_a_list(self):
        self.assertEqual(_parse_json_list('{"name": "ITMO"}'), [{"name": "ITMO"}])


class DenseRankTest(unittest.TestCase):
    def test_ties_get_equal_top_rank(self):
        self.assertEqual(dense_rank({"a": 1, "b": 5, "c": 5}), {"a": 0.5, "b": 1.0, "c": 1.0})

    def test_all_equal_values_all_rank_one(self):
        self.assertEqual(dense_rank({"a": 3, "b": 3}), {"a": 1.0, "b": 1.0})

    def test_single_value(self):
        self.assertEqual(dense_rank({"a": 10}), {"a": 1.0})


class AuthorLabelTest(unittest.TestCase):
    def test_full_triplet_becomes_surname_and_initials(self):
        self.assertEqual(author_label("Иванов", "Иван", "Иванович"), "Иванов И.И.")

    def test_patronymic_only_is_used_as_the_initial(self):
        self.assertEqual(author_label("Иванов", None, "Иванович"), "Иванов И.")

    def test_private_build_initials_a_lone_given_name(self):
        self.assertEqual(author_label("Иванов", "Пётр", None), "Иванов П.")
        self.assertEqual(author_label("Morozov", "Alexey", None), "Morozov A.")

    def test_a_bare_initial_given_name_gets_its_period_even_in_private(self):
        # The data says "only the initial is known", so the period is correct either way.
        self.assertEqual(author_label("Иванов", "И", None), "Иванов И.")

    def test_a_given_name_already_carrying_a_period_is_not_doubled(self):
        self.assertEqual(author_label("Иванов", "И.", None), "Иванов И.")

    def test_surname_only(self):
        self.assertEqual(author_label("Иванов", None, None), "Иванов")

    def test_no_surname_returns_empty_the_caller_owns_the_fallback(self):
        # author_label doesn't guess a combined raw string; AuthorNodeBuilder
        # falls back to name_ru / the other language's label.
        self.assertEqual(author_label(None, "Иван", "Иванович"), "")
        self.assertEqual(author_label("", "", ""), "")

    def test_public_build_keeps_the_surname_and_initials_the_rest(self):
        self.assertEqual(author_label("Иванов", "Иван", "Иванович", public=True), "Ив… И. И.")
        self.assertEqual(author_label("Ivanov", "Ivan", "Ivanovich", public=True), "Iv… I. I.")

    def test_public_build_cuts_the_surname_to_its_first_letters(self):
        self.assertEqual(author_label("Иванов", None, None, public=True), "Ив…")
        self.assertEqual(author_label("Ли", "Анна", None, public=True), "Л… А.")

    def test_public_build_initials_a_lone_given_name_too(self):
        # With no patronymic, the given name is written out in full in the
        # private build ("Горизонтова Мария"); public must not leak that.
        self.assertEqual(author_label("Иванов", "Иван", None, public=True), "Ив… И.")
        self.assertEqual(author_label("Иванов", "И.", None, public=True), "Ив… И.")


class AuthorVariantsTest(unittest.TestCase):
    def test_excludes_already_shown_labels(self):
        row = {"name_ru": "Иванов И.И.", "name_variants": ["Ivanov I.I.", "И. Иванов"]}
        variants = author_variants(row, label_ru="Иванов И.И.", label_en="Ivanov I.I.")
        self.assertEqual(variants, {"openalex": ["И. Иванов"], "orcid": []})

    def test_excludes_full_name_ru_and_en_too(self):
        """name_ru/name_en become the card title (see author_variants), so they must not resurface."""
        row = {
            "name_ru": "Иванов Иван Иванович",
            "name_en": "Ivan Ivanov",
            "name_variants": ["Ivan Ivanov", "И. Иванов"],
        }
        variants = author_variants(row, label_ru="Иванов И.И.", label_en="Ivanov I.I.")
        self.assertEqual(variants, {"openalex": ["И. Иванов"], "orcid": []})

    def test_deduplicates_case_insensitively_within_one_source(self):
        row = {"name_ru": "", "name_variants": ["A B", "a b", "C D"]}
        variants = author_variants(row, label_ru="x", label_en="y")
        self.assertEqual(variants, {"openalex": ["A B", "C D"], "orcid": []})

    def test_other_names_go_to_orcid_group_separately_from_name_variants(self):
        row = {"name_ru": "", "name_variants": ["Ivan Ivanov"], "other_names": ["I. Ivanov", "Ivan I."]}
        variants = author_variants(row, label_ru="x", label_en="y")
        self.assertEqual(variants, {"openalex": ["Ivan Ivanov"], "orcid": ["I. Ivanov", "Ivan I."]})

    def test_no_variants_returns_empty_groups(self):
        row = {"name_ru": "", "name_variants": [], "other_names": []}
        self.assertEqual(author_variants(row, "x", "y"), {"openalex": [], "orcid": []})
