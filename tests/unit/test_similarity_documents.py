import unittest

from pauk.similarity.documents import fragments, prepare_document


class DocumentMarkupTests(unittest.TestCase):
    def test_inline_comment_literals_do_not_hide_description_or_real_comments(self):
        for literal in ("`<!--`", "``a ` <!--``", "```<!--```"):
            for newline in ("\n", "\r\n", "\r"):
                with self.subTest(literal=literal, newline=newline):
                    text = newline.join((literal, "", "This tool analyzes generated graphs.",
                                         "Exports `JSON` <!-- internal note --> files."))
                    self.assertEqual([(p.text, p.line) for p in fragments("README.md", text)],
                                     [("This tool analyzes generated graphs.", 3), ("Exports JSON files.", 4)])

    def test_inline_examples_cannot_pair_tags_across_prose(self):
        for tag in ("nav", "script", "style"):
            with self.subTest(tag=tag):
                text = f"Open with `<{tag}>`.\nExtracts audio features.\nClose with `</{tag}>`."
                self.assertIn(("Extracts audio features.", 2), [(p.text, p.line) for p in fragments("README.md", text)])

    def test_single_line_triple_backticks_do_not_start_a_multiline_block(self):
        text = ("```python train.py --epochs 12```\n"
                "```main.py``` trains the model.\n"
                "```python\nprint('hidden example')\n```\nEvaluates route costs.")
        self.assertEqual([(p.text, p.line) for p in fragments("README.md", text)],
                         [("main.py trains the model.", 2), ("Evaluates route costs.", 6)])

    def test_inline_literals_and_unpaired_ticks_do_not_mask_real_comment_boundaries(self):
        text = ("<!-- ` -->\nUse `<!--` for comments. <!-- actual comment\n"
                "Hidden words. --> Exports graph statistics.\n"
                "Unmatched ` marker. <!-- more hidden words -->")
        self.assertEqual(self.texts(text), ["Use for comments.", "Exports graph statistics.", "Unmatched marker."])

    def test_commented_fences_preserve_following_description_and_line(self):
        for path, fence in (("README.md", "```"), ("README.md", "~~~~"),
                            ("README.adoc", "----"), ("README.rst", "```")):
            with self.subTest(path=path, fence=fence):
                text = f"<!--\n{fence}\n-->\nThis tool analyzes generated graphs."
                self.assertEqual([(p.text, p.line) for p in fragments(path, text)],
                                 [("This tool analyzes generated graphs.", 4)])

    def test_masking_preserves_crlf_and_cr_source_lines(self):
        for newline in ("\r\n", "\r"):
            with self.subTest(newline=repr(newline)):
                text = newline.join(("<!--", "```", "-->", "This tool analyzes generated graphs."))
                self.assertEqual([(p.text, p.line) for p in fragments("README.md", text)],
                                 [("This tool analyzes generated graphs.", 4)])

    def test_rst_directive_examples_cannot_pair_html_across_description(self):
        text = (".. code-block:: html\n\n   <nav>\n\nThis tool analyzes generated graphs.\n\n"
                ".. code-block:: html\n\n   </nav>\n\nExports graph statistics.")
        self.assertEqual([(p.text, p.line) for p in fragments("README.rst", text)],
                         [("This tool analyzes generated graphs.", 5), ("Exports graph statistics.", 11)])

    def test_rst_commented_fences_do_not_hide_later_prose(self):
        text = ".. hidden comment\n\n   ```\n\nThis tool analyzes generated graphs."
        self.assertEqual([(p.text, p.line) for p in fragments("README.rst", text)],
                         [("This tool analyzes generated graphs.", 5)])

    def test_comments_inside_code_do_not_hide_following_description(self):
        for opening in ("```html", "```html <!--", "~~~~html"):
            with self.subTest(opening=opening):
                closing = "~~~~" if opening.startswith("~") else "```"
                text = f"{opening}\n<!--\n{closing}\nThis tool analyzes generated graphs."
                self.assertEqual([(p.text, p.line) for p in fragments("README.md", text)],
                                 [("This tool analyzes generated graphs.", 4)])

    def test_comments_are_removed_before_matching_html_and_navigation(self):
        text = ("<!-- <nav>\n```\n-->\nThis tool analyzes generated graphs.\n"
                "<!-- </nav> -->\nExports <!-- first --> graph <!-- second --> statistics.")
        self.assertEqual([(p.text, p.line) for p in fragments("README.md", text)],
                         [("This tool analyzes generated graphs.", 4), ("Exports graph statistics.", 6)])

    def test_comment_boundaries_keep_visible_text_on_same_line(self):
        text = "Extracts <!-- hidden\n```\n--> audio features. <!-- hidden -->\nExports graph statistics.<!-- unclosed"
        self.assertEqual([(p.text, p.line) for p in fragments("README.md", text)],
                         [("audio features.", 3), ("Exports graph statistics.", 4)])

    def test_html_examples_in_separate_code_blocks_keep_intervening_description_and_line(self):
        for path, opening, closing in (("README.md", "```html", "```"),
                                       ("README.md", "~~~~html", "~~~~~"),
                                       ("README.adoc", "----", "----")):
            for tag in ("nav", "script", "style"):
                with self.subTest(path=path, opening=opening, tag=tag):
                    text = f"{opening}\n<{tag}>\n{closing}\nThis tool analyses generated graphs\n{opening}\n</{tag}>\n{closing}\n"
                    self.assertEqual([(p.text, p.line) for p in fragments(path, text)],
                                     [("This tool analyses generated graphs", 4)])

    def test_masked_examples_do_not_disable_real_html_cleanup(self):
        text = ("```html\n<nav>\n```\n<nav>Real navigation menu</nav>\n"
                "This tool analyses generated graphs\n```html\n</nav>\n```\n")
        self.assertEqual([(p.text, p.line) for p in fragments("README.md", text)],
                         [("This tool analyses generated graphs", 5)])

    def test_unclosed_code_example_does_not_leak_html_or_example_text(self):
        self.assertEqual(self.texts("Extracts audio features.\n```html\n<nav>\nExample text only."),
                         ["Extracts audio features."])

    def test_rst_tilde_heading_underlines_are_not_markdown_code_fences(self):
        text = "Features\n~~~~~~~~\nAnalyses generated graphs.\n\nExamples\n~~~~~~~~\nExports graph statistics.\n"
        self.assertEqual([(p.text, p.line) for p in fragments("README.rst", text)],
                         [("Analyses generated graphs.", 3), ("Exports graph statistics.", 7)])

    def texts(self, text, path="README.md"):
        return [part.text for part in fragments(path, text)]

    def test_wrapped_project_status_badges_preserve_source_lines(self):
        text = (
            "# taxize\n\n"
            "[![Project Status: Active – The project has reached a stable, usable\n"
            "state and is being actively\n"
            "developed.](https://www.repostatus.org/badges/latest/active.svg)](https://www.repostatus.org/#active)\n"
            "[![cran\nversion](https://www.r-pkg.org/badges/version/taxize)](https://cran.r-project.org/package=taxize)\n\n"
            "Searches taxonomic data sources."
        )
        self.assertEqual([(part.text, part.line) for part in fragments("README.md", text)],
                         [("Searches taxonomic data sources.", 9)])

    def test_image_variants_do_not_leave_reference_labels_or_titles(self):
        images = [
            "![Build [nested] status](https://example.org/a(b).svg \"Build status\")",
            "[![Build status][image]][target]",
            "![Build status][]",
            "![Build status]",
            "![Build status][image]",
            "[![Build status](badge.svg)](https://example.org/a(b))",
        ]
        for image in images:
            with self.subTest(image=image):
                text = image + "\n[image]: https://example.org/badge.svg\n[target]: https://example.org\nExtracts audio features."
                self.assertEqual(self.texts(text), ["Extracts audio features."])

    def test_image_between_words_does_not_delete_surrounding_prose(self):
        self.assertEqual(self.texts("Extracts ![status](badge.svg) audio features."),
                         ["Extracts audio features."])
        self.assertEqual(self.texts("[Visual ![status](badge.svg) debugging](docs/visual.md) extracts image features."),
                         ["Visual debugging extracts image features."])

    def test_malformed_image_does_not_swallow_following_paragraph(self):
        for broken in ("![unclosed image", "![unclosed [nested image", "![Build status](unclosed-url"):
            with self.subTest(broken=broken):
                text = broken + "\n\nExtracts audio features.\n![Other status](badge.svg)"
                parts = fragments("README.md", text)
                self.assertIn("Extracts audio features.", [part.text for part in parts])
                self.assertEqual(next(part.line for part in parts if part.text == "Extracts audio features."), 3)

    def test_large_unclosed_image_does_not_hide_later_description(self):
        text = "![" + "x" * 50_000 + "\n\nExtracts audio features."
        self.assertIn("Extracts audio features.", self.texts(text))

    def test_multiline_html_visual_and_hidden_blocks(self):
        text = (
            '<picture>\n<source\n media="screen" srcset="logo.svg">\n<img\n alt="Project status badge"\n'
            ' src="image.svg">\n</picture>\n'
            '<style type="text/css">\n.dataframe tbody { vertical-align: middle; }\n</style>\n'
            '<script>\nconsole.log("Build status");\n</script>\n'
            '<nav>\n<a href="#features">Project features</a>\n</nav>\n'
            '<p>Extracts audio features.</p>'
        )
        self.assertEqual([(part.text, part.line) for part in fragments("README.md", text)],
                         [("Extracts audio features.", 17)])

    def test_inline_visuals_keep_descriptive_html(self):
        self.assertEqual(self.texts('<p>Extracts <img alt="badge" src="x.svg"> audio features.</p>'),
                         ["Extracts audio features."])

    def test_nested_navigation_and_unclosed_hidden_blocks(self):
        self.assertEqual(self.texts("<nav>Outer navigation<nav>Inner navigation</nav>Other navigation</nav>\nExtracts audio features."),
                         ["Extracts audio features."])
        self.assertIn("Extracts audio features.", self.texts("<style>\n\nExtracts audio features."))

    def test_repeated_malformed_markup_leaves_following_paragraph(self):
        text = "![Build status](" * 5000 + "\n\nExtracts audio features."
        self.assertIn("Extracts audio features.", self.texts(text))

    def test_dense_anchor_navigation_does_not_leak_into_text(self):
        text = "[Audio features](#audio) " * 5000 + "\nExtracts audio features."
        self.assertEqual(self.texts(text), ["Extracts audio features."])

    def test_generated_toc_without_heading_is_removed(self):
        text = (
            "<!-- START doctoc generated TOC -->\n"
            "- [Quick Reference](#quick-reference)\n"
            "  - [Installation and Configuration](#installation)\n"
            "1. [Basic Usage](#usage)\n"
            "[CLI Commands](#commands) | [Advanced Settings](#settings)\n"
            "<!-- END doctoc generated TOC -->\n"
            "## About\nDeploys Python apps to AWS Lambda."
        )
        self.assertEqual([(part.text, part.line) for part in fragments("README.md", text)],
                         [("Deploys Python apps to AWS Lambda.", 8)])

    def test_toc_heading_does_not_hide_description_at_nested_level(self):
        for heading in ("Contents", "Table of Contents", "Оглавление", "Содержание"):
            with self.subTest(heading=heading):
                text = f"## {heading}\n- [Audio Features](#audio)\n### Audio\nExtracts audio features."
                self.assertEqual(self.texts(text), ["Extracts audio features."])
        self.assertEqual(self.texts("**Table of Contents:**\n- [Audio Features](#audio)\nExtracts audio features."),
                         ["Extracts audio features."])

    def test_wrapped_anchor_navigation_is_removed(self):
        text = "- [Installation and\nconfiguration](#installation)\nExtracts audio features."
        self.assertEqual([(part.text, part.line) for part in fragments("README.md", text)],
                         [("Extracts audio features.", 3)])

    def test_explicit_toc_handles_absolute_links_and_stops_before_description(self):
        text = ("## Table of Contents\n"
                "- [Building from source](https://github.com/org/repo#build)\n"
                "- [Feature documentation](docs/features.md)\n"
                "### Features\nExtracts audio features.")
        self.assertEqual(self.texts(text), ["Extracts audio features."])
        self.assertEqual(self.texts("Table of Contents:\n- [Feature documentation](docs/features.md)\nExtracts audio features."),
                         ["Extracts audio features."])

    def test_rst_toc_preserves_following_features(self):
        text = ("Table of Contents\n-----------------\n"
                "- `Core features <Core features_>`_\n"
                "- `Getting started <Getting started_>`_\n\n"
                "Core features\n-------------\nSolve differential equations.")
        self.assertEqual(self.texts(text, "README.rst"), ["Solve differential equations."])

    def test_html_anchor_navigation_is_removed(self):
        text = '<li><a href="#audio">Audio features</a></li>\n<p>Extracts audio features.</p>'
        self.assertEqual(self.texts(text), ["Extracts audio features."])

    def test_descriptive_links_and_feature_bullets_are_retained(self):
        text = (
            "- [Audio feature extraction](docs/audio.md)\n"
            "Uses [audio features](#features) for emotion classification.\n"
            '<p>Uses <a href="#features">audio features</a> for emotion classification.</p>\n'
            "- Extracts audio features."
        )
        self.assertEqual(self.texts(text), ["Audio feature extraction",
                         "Uses audio features for emotion classification.",
                         "Uses audio features for emotion classification.", "Extracts audio features."])

    def test_fences_rst_and_adoc_provenance_survive_preprocessing(self):
        fixtures = [
            ("README.md", "```markdown\n![Build status](badge.svg)\n```\nExtracts audio features."),
            ("README.rst", ".. image:: badge.svg\n   :alt: Project status\n\nExtracts audio features."),
            ("README.adoc", "[source]\n----\n![Build status](badge.svg)\n----\nExtracts audio features."),
        ]
        for path, text in fixtures:
            with self.subTest(path=path):
                parts = fragments(path, text)
                self.assertEqual([part.text for part in parts], ["Extracts audio features."])
                self.assertEqual(parts[0].line, len(text.splitlines()))

    def test_description_fallback_survives_badge_only_readme(self):
        parts, warning = prepare_document("Extracts audio features.", "README.md",
                                          b"![Build\nstatus](badge.svg)")
        self.assertIsNone(warning)
        self.assertEqual([(part.source, part.line, part.text) for part in parts],
                         [("description", None, "Extracts audio features.")])


if __name__ == "__main__":
    unittest.main()
