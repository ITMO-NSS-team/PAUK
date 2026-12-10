"""Tests for the paraphrase rewrite of a graph question.

Only the deterministic part is tested: the quoted title must be replaced and
must not survive anywhere in the question, otherwise the planner can still match
the row by string equality.
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("ragu_paraphrase", ROOT / "scripts" / "ragu_paraphrase.py")
ragu_paraphrase = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ragu_paraphrase)


class RewriteTest(unittest.TestCase):
    def test_title_is_replaced(self) -> None:
        question = "Кто авторы работы «Kotless: A Serverless Framework for Kotlin» (2019)?"
        rewritten = ragu_paraphrase.rewrite(question, "бессерверный фреймворк для Kotlin")
        self.assertNotIn("Kotless: A Serverless Framework for Kotlin", rewritten)
        self.assertIn("бессерверный фреймворк для Kotlin", rewritten)
        # The year and the rest of the question survive.
        self.assertIn("(2019)", rewritten)
        self.assertTrue(rewritten.startswith("Кто авторы работы про"))

    def test_only_the_first_title_is_replaced(self) -> None:
        question = "Сравни «раз» и «два»"
        self.assertEqual(ragu_paraphrase.rewrite(question, "тема"), "Сравни про «тема» и «два»")

    def test_question_without_title_is_unchanged(self) -> None:
        self.assertEqual(ragu_paraphrase.rewrite("Кто авторы?", "тема"), "Кто авторы?")


if __name__ == "__main__":
    unittest.main()
