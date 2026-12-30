"""
Test the Holidays and Academic Calendar Datasets
================================================
core/ingestion/calendar_datasets.py: what a Preview stages and shows, and the
checks an Apply runs. Pages and circular text are the fixtures from
tests/test_calendar_sources.py; no network and no database.

Run with:
    python -m pytest tests/test_calendar_datasets.py -v
"""
from datetime import date
from unittest.mock import patch

import pytest

from core.ingestion import calendar_datasets
from core.ingestion.calendar_datasets import AcademicCalendar, Holidays, extract_holidays
from tests.test_calendar_sources import CIRCULAR_TEXT, PAGE


class FakeCursor:
    """Answers each count query with the next number."""

    def __init__(self, *answers):
        self.answers = list(answers)

    def execute(self, sql, params=()):
        self.sql = sql

    def fetchone(self):
        return (self.answers.pop(0),)


@pytest.fixture
def site():
    with patch.object(extract_holidays, "fetch", lambda url: PAGE.encode()), \
         patch.object(extract_holidays, "read_pdf_text", lambda source: CIRCULAR_TEXT):
        yield


class TestHolidays:

    def test_preview_stages_the_linked_circular(self, site):
        staged = Holidays().parse({})
        assert staged.rows["holiday_calendar"][0] == ["2027-01-01", "New Year Day", "Friday", "01 January 2027"]
        assert staged.meta["source"].endswith("Holiday-List-2027.pdf")

    def test_uploaded_list_replaces_the_circular(self, site, tmp_path):
        path = tmp_path / "typed.csv"
        path.write_text("holiday_date,holiday_name\n2027-01-26,Republic Day\n", encoding="utf-8")
        staged = Holidays().parse({"circular": str(path)})
        assert staged.rows["holiday_calendar"] == [["2027-01-26", "Republic Day", "Tuesday", "26 January 2027"]]
        assert staged.meta["source"] == "the uploaded file"

    def test_a_circular_with_no_upcoming_holiday_warns(self, site):
        with patch.object(calendar_datasets, "date") as fake_date:
            fake_date.today.return_value = date(2028, 1, 1)
            staged = Holidays().parse({})
        assert staged.warnings == ["No holiday falls on or after today: the latest is 29 October 2027."]

    def test_the_warning_names_the_latest_date_of_a_list_spanning_years(self, site, tmp_path):
        path = tmp_path / "typed.csv"
        path.write_text("holiday_date,holiday_name\n2026-12-25,Christmas\n2027-01-26,Republic Day\n", encoding="utf-8")
        with patch.object(calendar_datasets, "date") as fake_date:
            fake_date.today.return_value = date(2028, 1, 1)
            staged = Holidays().parse({"circular": str(path)})
        assert staged.warnings == ["No holiday falls on or after today: the latest is 26 January 2027."]

    def test_summary_lists_every_holiday(self, site):
        summary = Holidays().summarise(Holidays().parse({}), FakeCursor(16))
        assert summary["holiday_calendar"] == {"live": 16, "staged": 4}
        assert summary["sections"][0]["rows"][1] == ["2027-03-10", "Wednesday", "Ramjan-Eid (Eid-UI-Fitr)"]

    @pytest.mark.parametrize("live,upcoming,passed", [(4, 2, [True, True]), (3, 2, [False, True]), (4, 0, [True, False])])
    def test_checks(self, site, live, upcoming, passed):
        checks = Holidays().checks(FakeCursor(live, upcoming), Holidays().parse({}), {})
        assert [c.passed for c in checks] == passed


class TestAcademicCalendar:

    def test_preview_stages_semester_rows(self, site):
        staged = AcademicCalendar().parse({})
        assert [r[4] for r in staged.rows["academic_calendar"]] == ["Autumn 2026-27", "Winter 2026-27", "Winter 2026-27"]
        assert staged.warnings == []

    def test_undated_events_warn(self, site):
        page = PAGE.replace("<td>27 July</td>", "<td>to be announced</td>")
        with patch.object(extract_holidays, "fetch", lambda url: page.encode()):
            staged = AcademicCalendar().parse({})
        assert staged.warnings == ["1 event(s) have no readable date: to be announced"]

    def test_summary_gives_each_semesters_first_and_last_date(self, site):
        summary = AcademicCalendar().summarise(AcademicCalendar().parse({}), FakeCursor(121))
        assert summary["sections"][0]["rows"] == [
            ["Autumn 2026-27", 1, "2026-07-27", "2026-07-27"],
            ["Winter 2026-27", 2, "2027-01-04", "2027-02-05"],
        ]

    def test_check_needs_an_upcoming_event(self, site):
        assert [c.passed for c in AcademicCalendar().checks(FakeCursor(0), None, {})] == [False]
