"""
Test the Calendar Sources and the Refresh Runner's Failure Paths
================================================================
scripts/extract_holidays.py finds the holiday circular linked from the
academic-calendar page and validates its rows; scripts/seed_calendar.py parses
that page's semester tables and replaces both calendar tables only when both
sources are valid. The refresh runner's dry run writes nothing, a failed step
prints restore commands for every table it wrote, and a seeder that writes
nothing exits non-zero.

No network and no database: pages and circular text are inline fixtures.

Run with:
    python -m pytest tests/test_calendar_sources.py -v
"""
import argparse
import os
import sys
from datetime import date
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import extract_holidays  # noqa: E402
import seed_calendar  # noqa: E402
from extract_holidays import InvalidRows, NoRows, find_circular_url, parse_rows, read_csv  # noqa: E402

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

# The academic-calendar page's shape: semester headings with footnote markers,
# a table per semester, a downloads list, and holiday circulars in the footer.
PAGE = """
<h3>Autumn 2026-27</h3>
<table><tr><th>Sr.</th><th>Event</th><th>Date(s)</th></tr>
<tr><td>1</td><td>Classes begin</td><td>27 July</td></tr></table>
<h3>Winter 2026-27<sup>2</sup></h3>
<table><tr><th>Sr.</th><th>Event</th><th>Date(s)</th></tr>
<tr><td>1</td><td>Mid-semester exams</td><td>03-02-2027 to 05-02-2027</td></tr>
<tr><td>2</td><td>Classes begin</td><td>04 January</td></tr></table>
<h3>DAU, GandhinagarUpdated 09 December 2025</h3>
<table><tr><td>1</td><td>Download</td><td>(1.67 MB)</td></tr></table>
<div class="block"><ul class="footerLinks">
<li><a href="/sites/default/files/other-files/Holiday-List-2026.pdf">Holidays 2026</a></li>
<li><a href="/sites/default/files/other-files/Holiday-List-2027.pdf"><span>Holidays 2027</span></a></li>
<li><a href="/holidays-2028-announcement">Holidays 2028 (page, not a circular)</a></li>
<li><a href="/sites/default/files/other-files/Fee-Structure-2027.pdf">Fees 2027</a></li>
</ul></div>
"""


# ── The circular ──────────────────────────────────────────────────────────────
class TestFindCircular:

    def test_newest_circular_pdf_in_the_footer_is_chosen(self):
        assert find_circular_url(PAGE) == \
            "https://www.daiict.ac.in/sites/default/files/other-files/Holiday-List-2027.pdf"

    def test_link_text_names_the_year_when_the_filename_does_not(self):
        page = '<a href="/files/circular.pdf">Holidays 2029</a><a href="/files/Holiday-List-2027.pdf">x</a>'
        assert find_circular_url(page).endswith("/files/circular.pdf")

    def test_fetch_retries_on_both_schemes(self):
        mounted = {}

        class FakeSession:
            def mount(self, prefix, adapter):
                mounted[prefix] = adapter.max_retries.total

            def get(self, url, **kwargs):
                class Response:
                    content = b"ok"

                    def raise_for_status(self):
                        pass
                return Response()
        with patch.object(extract_holidays.requests, "Session", FakeSession):
            assert extract_holidays.fetch("http://example.invalid/circular.pdf") == b"ok"
        assert mounted == {"https://": 3, "http://": 3}

    def test_page_without_a_circular_raises(self):
        with pytest.raises(LookupError, match="no holiday circular"):
            find_circular_url('<a href="/files/Fee-Structure-2027.pdf">Fees</a>')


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


class TestLoad:

    def _csv(self, tmp_path, body):
        path = tmp_path / "holidays.csv"
        path.write_text("holiday_date,holiday_name\n" + body, encoding="utf-8")
        return str(path)

    def test_with_no_source_the_linked_circular_is_read(self):
        fetched = []
        with patch.object(extract_holidays, "fetch", lambda url: fetched.append(url) or PAGE.encode()), \
             patch.object(extract_holidays, "read_pdf_text", lambda source: CIRCULAR_TEXT):
            source, rows = extract_holidays.load()
        assert fetched == [extract_holidays.ACADEMIC_CAL_URL]
        assert source.endswith("Holiday-List-2027.pdf") and len(rows) == 4

    def test_scanned_circular_raises_no_rows(self):
        with patch.object(extract_holidays, "read_pdf_text", lambda source: ""):
            with pytest.raises(NoRows):
                extract_holidays.load("circular.pdf")

    def test_invalid_circular_rows_raise(self):
        with patch.object(extract_holidays, "read_pdf_text", lambda source: "1. A 01 January 2027 Monday\n"):
            with pytest.raises(InvalidRows, match="says Monday"):
                extract_holidays.load("circular.pdf")

    def test_csv_rows_gain_weekday_and_display_date(self, tmp_path):
        _, rows = extract_holidays.load(self._csv(tmp_path, "2027-01-26,Republic Day\n"))
        assert extract_holidays.as_records(rows) == [("2027-01-26", "Republic Day", "Tuesday", "26 January 2027")]

    @pytest.mark.parametrize("body,error,message", [
        ("", NoRows, "no holiday rows"),
        ("26-01-2027,Republic Day\n", InvalidRows, "must be YYYY-MM-DD"),
        ("2027-01-26,\n", InvalidRows, "holiday_name is empty"),
    ])
    def test_bad_csv_raises(self, tmp_path, body, error, message):
        with pytest.raises(error, match=message):
            extract_holidays.load(self._csv(tmp_path, body))


# ── The academic calendar ─────────────────────────────────────────────────────
class TestAcademicCalendar:

    @pytest.mark.parametrize("heading,expected", [
        ("Autumn 2026-27", ("Autumn 2026-27", 2026)),
        ("Winter 2026-272", ("Winter 2026-27", 2027)),
        ("Summer 2025-262", ("Summer 2025-26", 2026)),
        ("DAU, GandhinagarUpdated 09 December 2025", None),
    ])
    def test_semester_heading_gives_label_and_calendar_year(self, heading, expected):
        assert seed_calendar.semester_of(heading) == expected

    def test_rows_take_their_semester_year_and_the_downloads_list_is_skipped(self):
        rows = seed_calendar.parse_academic_calendar(PAGE)
        assert [(r[0], r[1], r[2], r[4]) for r in rows] == [
            ("Classes begin", date(2026, 7, 27), date(2026, 7, 27), "Autumn 2026-27"),
            ("Mid-semester exams", date(2027, 2, 3), date(2027, 2, 5), "Winter 2026-27"),
            ("Classes begin", date(2027, 1, 4), date(2027, 1, 4), "Winter 2026-27"),
        ]

    def test_page_without_semester_tables_raises(self):
        with pytest.raises(ValueError, match="no academic calendar rows"):
            seed_calendar.parse_academic_calendar("<h3>News</h3><table><tr><td>1</td><td>x</td><td>y</td></tr></table>")


class TestSeedCalendarMain:
    """Either source failing exits 1 before any table is written."""

    def _run(self, fetch=lambda url: PAGE.encode(), circular=CIRCULAR_TEXT, argv=()):
        writes = []
        with patch.object(extract_holidays, "fetch", fetch), \
             patch.object(extract_holidays, "read_pdf_text", lambda source: circular), \
             patch.object(seed_calendar, "write", lambda conn, h, a: writes.append((h, a))), \
             patch.object(seed_calendar, "db_connection") as db:
            db.return_value.__enter__.return_value = object()
            code = seed_calendar.main(list(argv))
        return code, writes

    def test_both_sources_valid_writes_both_tables(self):
        code, writes = self._run()
        assert code == 0
        holidays, academic = writes[0]
        assert len(holidays) == 4 and len(academic) == 3

    def test_unreachable_page_exits_1_without_writing(self):
        def down(url):
            raise ConnectionError("site down")
        assert self._run(fetch=down) == (1, [])

    def test_scanned_circular_exits_1_without_writing(self):
        assert self._run(circular="") == (1, [])

    def test_page_without_semesters_exits_1_without_writing(self):
        footer_only = PAGE[PAGE.index('<div class="block">'):]
        assert self._run(fetch=lambda url: footer_only.encode()) == (1, [])

    def test_holidays_csv_replaces_the_circular(self, tmp_path):
        path = tmp_path / "typed.csv"
        path.write_text("holiday_date,holiday_name\n2027-01-26,Republic Day\n", encoding="utf-8")
        code, writes = self._run(circular="", argv=["--holidays", str(path)])
        assert code == 0 and writes[0][0] == [("2027-01-26", "Republic Day", "Tuesday", "26 January 2027")]


# ── The refresh runner ────────────────────────────────────────────────────────
class TestRunner:

    @pytest.fixture
    def runner(self):
        import semester_refresh
        from core.ingestion import load_datasets
        load_datasets()
        return semester_refresh

    def _ctx(self, runner, dry_run, upload=None):
        return runner.Context(argparse.Namespace(dry_run=dry_run, yes=True, name=None, upload=upload))

    def test_steps_with_datasets_run_through_the_engine(self, runner):
        steps = {number: fn for number, _, fn in runner.steps()}
        assert steps[1].__name__ == "run_step"           # holidays and academic calendar Datasets
        assert steps[2] is runner.step_timetable        # a seed-script step
        assert sorted(steps) == list(range(8))

    def test_dry_run_summarises_the_circular_without_writing(self, runner, capsys):
        ctx = self._ctx(runner, dry_run=True)
        with patch.object(extract_holidays, "fetch", lambda url: PAGE.encode()), \
             patch.object(extract_holidays, "read_pdf_text", lambda source: CIRCULAR_TEXT), \
             patch("core.ingestion.jobs.queue_preview") as queued:
            runner.dataset_step(1)(ctx)
        out = capsys.readouterr().out
        assert "holiday_calendar:" in out and "-> 4 staged" in out and "Ramjan-Eid" in out
        queued.assert_not_called()

    def test_dry_run_fails_on_an_invalid_circular(self, runner):
        ctx = self._ctx(runner, dry_run=True)
        with patch.object(extract_holidays, "fetch", lambda url: PAGE.encode()), \
             patch.object(extract_holidays, "read_pdf_text", lambda source: "1. A 01 January 2027 Monday\n"):
            with pytest.raises(InvalidRows, match="says Monday"):
                runner.dataset_step(1)(ctx)

    def test_upload_flag_names_dataset_and_upload(self, runner):
        ctx = self._ctx(runner, dry_run=True, upload=["holidays.circular=typed.csv"])
        assert ctx.uploads == {("holidays", "circular"): "typed.csv"}
        with pytest.raises(SystemExit, match="DATASET.NAME=PATH"):
            self._ctx(runner, dry_run=True, upload=["typed.csv"])

    def test_recovery_restores_every_table_the_failed_step_wrote(self, runner, capsys):
        ctx = self._ctx(runner, dry_run=False)
        ctx.restore_from = (runner.STEP_TABLES[2], "/backups/refresh/backup.dump")
        runner.print_recovery(ctx, 2)
        out = capsys.readouterr().out
        assert "-t timetables -t personal_schedule_modifications -t venues" in out
        assert '-c "TRUNCATE timetables, personal_schedule_modifications, venues"' in out
        assert "--single-transaction" in out and "git checkout -- data/curriculum.json" in out

    def test_failure_before_any_write_prints_no_restore(self, runner, capsys):
        runner.print_recovery(self._ctx(runner, dry_run=False), 3)
        assert "pg_restore" not in capsys.readouterr().out


# ── Seeders exit non-zero when they write nothing ─────────────────────────────
class TestSeederExits:

    def test_empty_scholar_scrape_exits_1(self):
        import seed_scholars
        with patch.object(seed_scholars, "scrape_scholars", return_value=[]):
            with pytest.raises(SystemExit) as exit_:
                seed_scholars.seed_scholars()
        assert exit_.value.code == 1

    def test_missing_library_csv_exits_1(self):
        import seed_library
        with patch.object(seed_library.os.path, "exists", return_value=False):
            with pytest.raises(SystemExit) as exit_:
                seed_library.main()
        assert exit_.value.code == 1

    def test_library_database_failure_exits_1(self, tmp_path):
        import seed_library
        csv_path = tmp_path / "library_data.csv"
        csv_path.write_text(",".join(["Acc_Date", "Acc_No", "Title", "ISBN", "Author_Editor", "Edition_Volume",
                                      "Place_Publisher", "Year", "Pages", "Class_No", "description", "poster_url",
                                      "book_url"]) + "\n" + ",".join(["x"] * 13) + "\n", encoding="utf-8")

        class Broken:
            def __enter__(self):
                raise RuntimeError("database down")

            def __exit__(self, *a):
                return False
        with patch.object(seed_library.os.path, "join", return_value=str(csv_path)), \
             patch.object(seed_library, "db_connection", Broken):
            with pytest.raises(SystemExit) as exit_:
                seed_library.main()
        assert exit_.value.code == 1

    def test_failed_document_sync_exits_1(self):
        import seed_documents
        with patch.object(seed_documents, "sync_collection", return_value=False):
            assert seed_documents.main() == 1
        with patch.object(seed_documents, "sync_collection", return_value=True):
            assert seed_documents.main() == 0

    def test_successful_document_sync_reports_success(self):
        import seed_documents

        class EmptyListing:
            def crawl(self):
                return iter(())
        with patch.object(seed_documents, "ApacheDirectoryConnector", lambda **kwargs: EmptyListing()), \
             patch.object(seed_documents, "get_db_connection"):
            assert seed_documents.sync_collection({"id": "academic_requirements", "url": "https://example.invalid/"}) is True
