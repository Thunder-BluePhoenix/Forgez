import unittest

from forge_pilot.normalize import normalize_name


class TestNormalize(unittest.TestCase):
    def test_whitespace(self):
        self.assertEqual(normalize_name("  Acme \t  Ltd "), "Acme Ltd")

    def test_case_is_preserved(self):
        self.assertEqual(normalize_name("ACME ltd"), "ACME ltd")

    def test_blank(self):
        for blank in ("", "   ", "\t\n"):
            with self.subTest(blank=blank), self.assertRaises(ValueError):
                normalize_name(blank)
