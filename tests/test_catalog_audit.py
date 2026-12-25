"""Regression tests use invented local text only (no catalog or web access)."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "utilities"))
from audit_catalog import audit, compare, main


class CatalogAuditTests(unittest.TestCase):
    def test_invalid_numbering_empty_and_missing_headers(self):
        _, report = audit("unexpected text\n\n2 ALPHA\n\n3 BETA\nexample")
        self.assertEqual(report["records"], 2)
        self.assertEqual(len(report["errors"]), 4)
        self.assertTrue(audit("")[1]["errors"])
        self.assertIn("Empty title for record 1", audit("1 \n\ncontent")[1]["errors"])

    def test_noncanonical_record_numbers(self):
        for spelling in ("001", "１", "9" * 5000):
            with self.subTest(length=len(spelling)):
                _, report = audit(f"{spelling} TITLE\n\nbody")
                self.assertTrue(any("record number" in item for item in report["errors"]))

    def test_header_boundary_matches_catalog_loader(self):
        songs, report = audit("1 ALPHA\n\nline of text\n2 is part of the same paragraph\n\n2 BETA\n\nanother line")
        self.assertEqual(report["records"], 2)
        self.assertIn("2 is part", songs[0].body)
        self.assertEqual(report["errors"], [])

    def test_warnings_report_only_record_numbers(self):
        text = (
            "1 ALPHA\n\nstatus pending\n\n"
            "2 BETA\n\nstatus pending\n\n"
            "3 GAMMA\n\nfirst\n\n\n\nsecond\n\nthird\n\nfourth\n\nfifth\n\n"
            "4 GAMMA\n\nThese lines remain in exactly the same paragraph without any formatting errors at all.\n"
        )
        _, report = audit(text)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["warnings"]["very_short_body"], [1, 2, 3])
        self.assertEqual(report["warnings"]["duplicate_body_groups"], [[1, 2]])
        self.assertEqual(report["warnings"]["duplicate_title_groups"], [[3, 4]])
        self.assertEqual(report["warnings"]["excess_blank_lines"], [3])
        self.assertEqual(report["warnings"]["mostly_one_line_stanzas"], [3])
        self.assertNotIn("status pending", json.dumps(report))

    def test_matching_duplicate_titles_prefers_exact_bodies(self):
        prev, _ = audit("1 NAME\n\nfirst text\n\n2 NAME\n\nsecond text\n\n3 OLD\n\nobsolete")
        latest, _ = audit("1 NAME\n\nsecond text\n\n2 NAME\n\nfirst text\n\n3 NEW\n\nadded")
        report = compare(prev, latest)
        self.assertEqual(report["matched_by_title"], 2)
        self.assertEqual(report["exact_body_matches"], 2)
        self.assertEqual(sorted(report["renumbered"]), [[1, 2], [2, 1]])
        self.assertEqual(report["missing_previous_numbers"], [3])
        self.assertEqual(report["added_current_numbers"], [3])

    def test_formatting_vs_content_changes(self):
        prev, _ = audit("1 ALPHA\n\none two three\n\n2 BETA\n\none two three")
        latest, _ = audit("1 ALPHA\n\none two\nthree!\n\n2 BETA\n\none three")
        report = compare(prev, latest)
        self.assertEqual(report["formatting_or_punctuation_only"], 1)
        self.assertEqual(report["formatting_changes"][0]["current"], 1)
        self.assertEqual(report["formatting_changes"][0]["current_lines"], 2)
        self.assertEqual(len(report["word_changes"]), 1)
        self.assertEqual(report["word_changes"][0]["previous_words"], 3)
        self.assertEqual(report["word_changes"][0]["current_words"], 2)

    def test_title_format_and_formatting_only_cli_strict(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "current.txt"
            old = Path(temp) / "old.txt"
            old.write_text("1 ALPHA-TITLE\n\nA long enough synthetic paragraph for an entirely unremarkable test case without any suspicious data.", encoding="utf-8")
            path.write_text("1 ALPHA TITLE\n\nA long enough synthetic paragraph\n\nfor an entirely unremarkable test case without any suspicious data.", encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main([str(path), "--previous", str(old), "--strict"]), 1)
            report = json.loads(out.getvalue())
            self.assertEqual(report["warnings"], {})
            self.assertEqual(report["comparison"]["title_changes"], [{"previous": 1, "current": 1}])
            self.assertEqual(report["comparison"]["formatting_changes"][0]["current_stanzas"], 2)

    def test_cli_does_not_modify_local_file(self):
        text = "1 SAMPLE\n\nstatus pending\n\n"
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "sample.txt"
            path.write_text(text, encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main([str(path)]), 0)
            self.assertEqual(json.loads(out.getvalue())["records"], 1)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main([str(path), "--strict"]), 1)
            self.assertEqual(path.read_text(encoding="utf-8"), text)


if __name__ == "__main__":
    unittest.main()
