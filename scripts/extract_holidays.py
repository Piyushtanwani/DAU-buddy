"""
Holiday Circular
================
Finds the university's holiday circular, reads it, and validates every row.
scripts/seed_calendar.py seeds holiday_calendar through load(); this script
prints what it would seed.

The circular is the newest "Holidays <year>" PDF linked from the
academic-calendar page footer. Only lines shaped like a circular row are taken:

    <n>. <holiday name> <DD Month YYYY> <Weekday>

and each row's weekday must agree with its date, which rejects a misread date.
A scanned circular has no text layer and yields no rows: type its rows into a
CSV (holiday_date as YYYY-MM-DD, holiday_name) and pass that CSV as the source.

Usage:
    python scripts/extract_holidays.py                 # the circular linked from the website
    python scripts/extract_holidays.py <pdf-url|path>  # a given circular
    python scripts/extract_holidays.py <file.csv>      # a hand-typed list
    python scripts/extract_holidays.py --out FILE.csv  # also write the rows, to correct and pass back

Exit codes: 0 rows valid · 1 rows failed validation · 2 no rows found.
"""
import argparse
import csv
import io
import os
import re
import sys
from datetime import date, datetime
from typing import List, Optional, Tuple
from urllib.parse import urljoin

import pdfplumber
import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ACADEMIC_CAL_URL = "https://www.daiict.ac.in/academic-calendar"
# The university site answers 403 to clients without a browser User-Agent.
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"

ROW = re.compile(
    r"^\s*\d+\.\s+(?P<name>.+?)\s+(?P<date>\d{1,2}\s+[A-Za-z]+\s+\d{4})\s+(?P<day>[A-Za-z]+)\s*$"
)
CIRCULAR_LINK = re.compile(r"holiday[^/]*?(?P<year>20\d{2})", re.IGNORECASE)


class NoRows(Exception):
    """The source holds no holiday rows: a scanned circular, or an empty CSV."""


class InvalidRows(Exception):
    """Rows were found and at least one failed validation."""

    def __init__(self, errors: List[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def fetch(url: str) -> bytes:
    """GET with up to 3 retries, backing off 1 s, 2 s, 4 s, on a dropped connection or a 5xx."""
    session = requests.Session()
    retry = Retry(total=3, backoff_factor=1, status_forcelist=(500, 502, 503, 504), allowed_methods=("GET",))
    for prefix in ("https://", "http://"):
        session.mount(prefix, HTTPAdapter(max_retries=retry))
    response = session.get(url, headers={"User-Agent": BROWSER_UA}, timeout=60)
    response.raise_for_status()
    return response.content


def find_circular_url(page_html: str, base_url: str = ACADEMIC_CAL_URL) -> str:
    """The newest holiday circular linked from the academic-calendar page."""
    soup = BeautifulSoup(page_html, "html.parser")
    links = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if not href.lower().split("?")[0].endswith(".pdf"):
            continue
        match = CIRCULAR_LINK.search(href.rsplit("/", 1)[-1]) or CIRCULAR_LINK.search(a.get_text(" ", strip=True))
        if match:
            links.append((int(match["year"]), urljoin(base_url, href)))
    if not links:
        raise LookupError(f"no holiday circular PDF is linked from {base_url}")
    return max(links)[1]


def read_pdf_text(source: str) -> str:
    handle = io.BytesIO(fetch(source)) if re.match(r"^https?://", source) else open(source, "rb")
    with handle, pdfplumber.open(handle) as pdf:
        return "\n".join(page.extract_text() or "" for page in pdf.pages)


def parse_rows(text: str) -> Tuple[List[Tuple[date, str]], List[str]]:
    """Return (rows, errors). A row is (date, name); errors name the bad lines."""
    rows, errors = [], []
    for line in text.splitlines():
        match = ROW.match(line)
        if not match:
            continue
        try:
            day = datetime.strptime(match["date"], "%d %B %Y").date()
        except ValueError:
            errors.append(f"unreadable date: {line.strip()!r}")
            continue
        if day.strftime("%A").lower() != match["day"].lower():
            errors.append(f"{match['date']} is a {day:%A}, the circular says {match['day']}: {line.strip()!r}")
            continue
        rows.append((day, " ".join(match["name"].split())))
    years = {day.year for day, _ in rows}
    if len(years) > 1:
        errors.append(f"rows span several years: {sorted(years)}")
    return sorted(rows), errors


def read_csv(path: str) -> List[Tuple[date, str]]:
    with open(path, newline="", encoding="utf-8") as f:
        lines = list(csv.DictReader(f))
    rows, errors = [], []
    for line_no, line in enumerate(lines, start=2):
        name = (line.get("holiday_name") or "").strip()
        try:
            day = datetime.strptime((line.get("holiday_date") or "").strip(), "%Y-%m-%d").date()
        except ValueError:
            errors.append(f"{path}:{line_no}: holiday_date must be YYYY-MM-DD, got {line.get('holiday_date')!r}")
            continue
        if not name:
            errors.append(f"{path}:{line_no}: holiday_name is empty")
            continue
        rows.append((day, name))
    if errors:
        raise InvalidRows(errors)
    return sorted(rows)


def load(source: Optional[str] = None) -> Tuple[str, List[Tuple[date, str]]]:
    """Return (source, rows) for a CSV, a circular PDF, or, with no source, the
    circular linked from the website. Raises NoRows or InvalidRows."""
    if source is None:
        source = find_circular_url(fetch(ACADEMIC_CAL_URL).decode("utf-8", "replace"))
    if source.lower().endswith(".csv"):
        rows = read_csv(source)
    else:
        rows, errors = parse_rows(read_pdf_text(source))
        if errors:
            raise InvalidRows(errors)
    if not rows:
        raise NoRows(f"no holiday rows in {source}")
    return source, rows


def as_records(rows: List[Tuple[date, str]]) -> List[Tuple[str, str, str, str]]:
    """holiday_calendar rows: (holiday_date, holiday_name, day_of_week, raw_date_text)."""
    return [(day.isoformat(), name, day.strftime("%A"), day.strftime("%d %B %Y")) for day, name in rows]


def main() -> int:
    parser = argparse.ArgumentParser(description="Read and validate the university's holiday circular.")
    parser.add_argument("source", nargs="?", help="circular PDF URL or path, or a CSV; default: the circular linked from the website")
    parser.add_argument("--out", help="also write the rows to this CSV")
    args = parser.parse_args()

    try:
        source, rows = load(args.source)
    except InvalidRows as e:
        print("Rows failed validation:", file=sys.stderr)
        for error in e.errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    except NoRows as e:
        print(f"{e}. A scanned circular has no text layer: type its rows into a CSV "
              "(holiday_date,holiday_name) and pass that CSV as the source.", file=sys.stderr)
        return 2

    print(f"{len(rows)} holidays from {source}:")
    for day, name in rows:
        print(f"  {day:%Y-%m-%d} {day:%a}  {name}")
    if args.out:
        with open(args.out, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["holiday_date", "holiday_name"])
            writer.writerows([day.isoformat(), name] for day, name in rows)
        print(f"Wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
