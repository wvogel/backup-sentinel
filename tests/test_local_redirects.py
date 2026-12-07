"""A form field never sends the browser to another site, and a language name never becomes a foreign path."""

import unittest

from app import i18n
from app.web.routes_restore import local_path


class LocalPathTests(unittest.TestCase):
    def test_a_path_of_this_site_is_kept(self) -> None:
        for target in ("/restore", "/clusters/pve-a", "/clusters/pve-a?tab=run#vm-104"):
            self.assertEqual(local_path(target, "/restore"), target)

    def test_anything_else_falls_back(self) -> None:
        for target in (
            "https://example.org/",
            "//example.org/",
            "/\\example.org/",
            "example.org",
            "javascript:alert(1)",
            "",
            "/restore\r\nLocation: https://example.org/",
        ):
            self.assertEqual(local_path(target, "/restore"), "/restore", target)


class LanguageTests(unittest.TestCase):
    def test_an_unknown_language_reads_no_file(self) -> None:
        self.assertEqual(i18n.get_translations("../../etc/passwd"), {})
        self.assertNotIn("../../etc/passwd", i18n._translations)
        # English still answers for a key the unknown language cannot have.
        self.assertEqual(i18n.tl("xx", "nis2.never"), i18n.tl("en", "nis2.never"))
