"""
Wizard step 1: the holidays and academic calendar Datasets.

Both read the academic-calendar page, through the same code the shell runs:
scripts/extract_holidays.py finds and validates the holiday circular, and
scripts/seed_calendar.py parses the page's semester tables.
"""
import os
import sys
from collections import OrderedDict
from datetime import date
from typing import Dict, List

from core.ingestion.datasets import Check, Dataset, Staged, UploadSpec, register

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "scripts")
if SCRIPTS not in sys.path:
    sys.path.append(SCRIPTS)

import extract_holidays  # noqa: E402
import seed_calendar  # noqa: E402

HOLIDAY_COLUMNS = ["holiday_date", "holiday_name", "day_of_week", "raw_date_text"]
ACADEMIC_COLUMNS = ["event_name", "start_date", "end_date", "raw_date_text", "semester_type", "description", "source_url"]


def _count(cur, sql: str, params=()) -> int:
    cur.execute(sql, params)
    return cur.fetchone()[0]


@register
class Holidays(Dataset):
    key = "holidays"
    title = "Holidays"
    step = 1
    tables = ("holiday_calendar",)
    uploads = (UploadSpec("circular", "Holiday list: a CSV typed from a scanned circular, or a circular PDF",
                          (".csv", ".pdf"), optional=True),)

    def parse(self, inputs: Dict[str, str]) -> Staged:
        source, rows = extract_holidays.load(inputs.get("circular"))
        warnings = []
        if not any(day >= date.today() for day, _ in rows):
            warnings.append(f"No holiday falls on or after today: the latest is {max(day for day, _ in rows):%d %B %Y}.")
        return Staged(columns={"holiday_calendar": HOLIDAY_COLUMNS},
                      rows={"holiday_calendar": [list(r) for r in extract_holidays.as_records(rows)]},
                      warnings=warnings,
                      meta={"source": "the uploaded file" if inputs.get("circular") else source})

    def summarise(self, staged: Staged, cur) -> dict:
        summary = super().summarise(staged, cur)
        summary["source"] = staged.meta.get("source")
        summary["sections"] = [{
            "title": "Holidays",
            "columns": ["Date", "Day", "Holiday"],
            "rows": [[r[0], r[2], r[1]] for r in staged.rows["holiday_calendar"]],
        }]
        return summary

    def checks(self, cur, staged: Staged, baseline: dict) -> List[Check]:
        n = _count(cur, "SELECT count(*) FROM holiday_calendar;")
        upcoming = _count(cur, "SELECT count(*) FROM holiday_calendar WHERE holiday_date >= CURRENT_DATE;")
        expected = staged.count("holiday_calendar")
        return [Check("holiday_calendar holds every staged holiday", n == expected, f"{n} of {expected}"),
                Check("an upcoming holiday exists", upcoming > 0, f"{upcoming} upcoming")]


@register
class AcademicCalendar(Dataset):
    key = "academic_calendar"
    title = "Academic calendar"
    step = 1
    tables = ("academic_calendar",)

    def parse(self, inputs: Dict[str, str]) -> Staged:
        page = extract_holidays.fetch(extract_holidays.ACADEMIC_CAL_URL).decode("utf-8", "replace")
        records = seed_calendar.parse_academic_calendar(page)
        undated = [r[3] for r in records if r[1] is None]
        warnings = [f"{len(undated)} event(s) have no readable date: {', '.join(undated[:5])}"] if undated else []
        return Staged(columns={"academic_calendar": ACADEMIC_COLUMNS},
                      rows={"academic_calendar": [list(r) for r in records]},
                      warnings=warnings,
                      meta={"source": extract_holidays.ACADEMIC_CAL_URL})

    def summarise(self, staged: Staged, cur) -> dict:
        summary = super().summarise(staged, cur)
        summary["source"] = staged.meta.get("source")
        semesters: "OrderedDict[str, list]" = OrderedDict()
        for row in staged.rows["academic_calendar"]:
            semesters.setdefault(row[4], []).append(row)
        table = []
        for label, rows in semesters.items():
            dates = [d for r in rows for d in (r[1], r[2]) if d is not None]
            table.append([label, len(rows), min(dates).isoformat() if dates else "—",
                          max(dates).isoformat() if dates else "—"])
        summary["sections"] = [{"title": "Events per semester", "columns": ["Semester", "Events", "First", "Last"],
                                "rows": table}]
        return summary

    def checks(self, cur, staged: Staged, baseline: dict) -> List[Check]:
        upcoming = _count(cur, "SELECT count(*) FROM academic_calendar WHERE start_date >= CURRENT_DATE;")
        return [Check("an academic-calendar event starts on or after today", upcoming > 0, f"{upcoming} upcoming")]
