"""
Seed Calendar Script
====================
Replaces holiday_calendar and academic_calendar from the university website:
the holiday circular linked from the academic-calendar page footer, and that
page's semester tables. Both sources are read and validated before either
table changes, and both tables are replaced in one transaction.

Usage:
    python scripts/seed_calendar.py                      # both from the website
    python scripts/seed_calendar.py --holidays FILE.csv  # holidays typed from a scanned circular
    python scripts/seed_calendar.py --holidays URL|PDF   # a circular the page does not link

Exits 1, with nothing written, when either source cannot be read or validated.
"""
import argparse
import os
import sys
import re
from datetime import datetime
import psycopg2.extras
from bs4 import BeautifulSoup

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
from core import config
from core.database import db_connection
import extract_holidays
from extract_holidays import ACADEMIC_CAL_URL

logger = config.get_logger("scripts.seed_calendar")

# "Autumn 2026-27", with any footnote marker after it: "Winter 2026-272".
SEMESTER_HEADING = re.compile(r"^(?P<term>Autumn|Winter|Summer)\s+(?P<start>\d{4})-(?P<end>\d{2})")

def parse_date(date_str: str, year: int):
    """Attempts to parse a date string like 'August 15', '15-Aug', '20-07-2026' into a DATE object."""
    date_str = date_str.strip()
    try:
        if str(year) not in date_str and not re.search(r'\d{4}', date_str):
            date_str = f"{date_str} {year}"
        
        for fmt in ["%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y", "%d-%b-%Y", "%d-%m-%Y"]:
            try:
                dt = datetime.strptime(date_str, fmt)
                return dt.date()
            except ValueError:
                pass
    except Exception:
        pass
    return None

def extract_dates_from_range(date_str: str, year: int):
    """Extract start and end date from strings like '15 - 20 August' or '06-07-2026 to 17-07-2026'"""
    date_str = date_str.replace("to", " to ").strip()
    # Normalize spaces
    date_str = ' '.join(date_str.split())
    
    parts = []
    if " to " in date_str:
        parts = date_str.split(" to ")
    else:
        parts = [date_str]
        
    if len(parts) == 1:
        dt = parse_date(parts[0], year)
        return dt, dt
    elif len(parts) == 2:
        d1, d2 = parts[0].strip(), parts[1].strip()
        dt1 = parse_date(d1, year)
        dt2 = parse_date(d2, year)
        # If dt1 failed because it didn't have year/month, we can try to extract from d2 if needed,
        # but for DD-MM-YYYY it's fully qualified.
        return dt1, dt2
    return None, None

def semester_of(heading: str):
    """("Winter 2026-27", 2027) for a semester heading, else None. Autumn falls in
    the academic year's first calendar year; Winter and Summer in its second."""
    match = SEMESTER_HEADING.match(heading.strip())
    if not match:
        return None
    start = int(match["start"])
    label = f"{match['term']} {match['start']}-{match['end']}"
    return label, start if match["term"] == "Autumn" else start + 1


def parse_academic_calendar(page_html: str) -> list:
    """academic_calendar rows from the page's semester tables. A table without a
    semester heading above it (the downloads list) is not a semester."""
    soup = BeautifulSoup(page_html, "html.parser")
    records = []
    for table in soup.find_all("table"):
        heading = table.find_previous(["h2", "h3", "h4"])
        semester = semester_of(heading.get_text(strip=True)) if heading else None
        if not semester:
            logger.info(f"Skipping a table under {heading.get_text(strip=True)[:40]!r}: not a semester" if heading
                        else "Skipping a table with no heading")
            continue
        label, year = semester
        for row in table.find_all("tr"):
            cols = [c.get_text(strip=True) for c in row.find_all(["td", "th"])]
            if len(cols) < 3 or "Sr." in cols[0] or "Year" in cols[0] or "Event" in cols[1]:
                continue
            event_str, date_str = cols[1], cols[2]
            start_date, end_date = extract_dates_from_range(date_str, year)
            records.append((event_str, start_date, end_date, date_str, label, "", ACADEMIC_CAL_URL))
    if not records:
        raise ValueError(f"no academic calendar rows in {ACADEMIC_CAL_URL}")
    return records


def write(conn, holidays: list, academic: list) -> None:
    with conn.cursor() as cur:
        cur.execute("TRUNCATE TABLE holiday_calendar;")
        psycopg2.extras.execute_values(
            cur, "INSERT INTO holiday_calendar (holiday_date, holiday_name, day_of_week, raw_date_text) VALUES %s",
            holidays, page_size=100)
        cur.execute("TRUNCATE TABLE academic_calendar;")
        psycopg2.extras.execute_values(
            cur, "INSERT INTO academic_calendar (event_name, start_date, end_date, raw_date_text, semester_type, "
                 "description, source_url) VALUES %s",
            academic, page_size=100)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Replace holiday_calendar and academic_calendar from the website.")
    parser.add_argument("--holidays", help="a CSV, or a circular PDF URL or path; default: the circular linked from the page")
    args = parser.parse_args(argv)
    try:
        logger.info(f"Downloading {ACADEMIC_CAL_URL} ...")
        page_html = extract_holidays.fetch(ACADEMIC_CAL_URL).decode("utf-8", "replace")
        source = args.holidays or extract_holidays.find_circular_url(page_html)
        logger.info(f"Reading holidays from {source} ...")
        _, rows = extract_holidays.load(source)
        holidays = extract_holidays.as_records(rows)
        academic = parse_academic_calendar(page_html)
    except extract_holidays.NoRows as e:
        logger.error(f"{e}. A scanned circular has no text layer: type its rows into a CSV "
                     "(holiday_date,holiday_name) and pass --holidays FILE.csv")
        return 1
    except extract_holidays.InvalidRows as e:
        logger.error("Holiday rows failed validation:\n  - " + "\n  - ".join(e.errors))
        return 1
    except Exception as e:
        logger.error(f"Failed to read calendar sources: {type(e).__name__}: {e}")
        return 1

    try:
        with db_connection() as conn:
            write(conn, holidays, academic)
    except Exception as e:
        logger.error(f"Failed to write calendar data: {e}")
        return 1
    logger.info(f"Inserted {len(holidays)} holidays and {len(academic)} academic calendar records.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
