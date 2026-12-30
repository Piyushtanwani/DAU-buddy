"""
Test Holiday Circular Extraction and the Holidays CSV
=====================================================
scripts/extract_holidays.py turns the holiday circular's text into
data/holidays.csv; scripts/seed_calendar.py seeds holiday_calendar from that
CSV. Both reject bad rows before anything is written.

Run with:
    python -m pytest tests/test_holidays_csv.py -v
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from extract_holidays import parse_rows  # noqa: E402
from seed_calendar import load_holidays  # noqa: E402

# Lines as pdfplumber extracts them from the 2027 circular, including its OCR slips.
CIRCULAR_TEXT = """\
Subject: Holidays for DAU during the Calendar Year 2027
Sr. Holiday Date Day
1. New Year Day 01 January 2027 Friday
4. Ramjan-Eid (Eid-UI-Fitr) 10 March 2027 Wednesday
5. Holi 2"d Day- Dhuleti 23 March 2027 Tuesday
18. Diwali (Dipawali) 29 October 2027 Friday
Note: Public holidays falling on Saturdays or Sundays have not been included in the above list.
"""


class TestParseRows:

    def test_circular_rows_are_taken_and_other_lines_ignored(self):
        rows, errors = parse_rows(CIRCULAR_TEXT)
        assert errors == []
        assert [(d.isoformat(), name) for d, name in rows] == [
            ("2027-01-01", "New Year Day"),
            ("2027-03-10", "Ramjan-Eid (Eid-UI-Fitr)"),
            ("2027-03-23", 'Holi 2"d Day- Dhuleti'),
            ("2027-10-29", "Diwali (Dipawali)"),
        ]

    def test_weekday_that_disagrees_with_the_date_is_rejected(self):
        rows, errors = parse_rows("1. New Year Day 01 January 2027 Monday\n")
        assert rows == []
        assert "is a Friday, the circular says Monday" in errors[0]

    def test_unreadable_date_is_rejected(self):
        _, errors = parse_rows("1. New Year Day 01 Janvier 2027 Friday\n")
        assert errors and "unreadable date" in errors[0]

    def test_rows_from_several_years_are_rejected(self):
        _, errors = parse_rows("1. A 01 January 2027 Friday\n2. B 01 January 2026 Thursday\n")
        assert any("several years" in e for e in errors)

    def test_text_without_rows_yields_nothing(self):
        """A scanned circular extracts to empty text."""
        assert parse_rows("") == ([], [])


class TestLoadHolidays:

    def _csv(self, tmp_path, body):
        path = tmp_path / "holidays.csv"
        path.write_text("holiday_date,holiday_name\n" + body, encoding="utf-8")
        return str(path)

    def test_rows_gain_weekday_and_display_date(self, tmp_path):
        path = self._csv(tmp_path, "2027-01-26,Republic Day\n")
        assert load_holidays(path) == [("2027-01-26", "Republic Day", "Tuesday", "26 January 2027")]

    @pytest.mark.parametrize("body,message", [
        ("", "no holiday rows"),
        ("26-01-2027,Republic Day\n", "must be YYYY-MM-DD"),
        ("2027-01-26,\n", "holiday_name is empty"),
    ])
    def test_bad_files_raise_before_any_write(self, tmp_path, body, message):
        with pytest.raises(ValueError, match=message):
            load_holidays(self._csv(tmp_path, body))

    def test_committed_holidays_csv_loads(self):
        assert len(load_holidays()) > 0
