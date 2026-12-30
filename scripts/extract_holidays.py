"""
Extract Holidays Script
=======================
Reads the university's holiday circular (PDF) and writes data/holidays.csv,
the file scripts/seed_calendar.py seeds holiday_calendar from.

Only lines shaped like a circular row are taken:

    <n>. <holiday name> <DD Month YYYY> <Weekday>

and each row's weekday must agree with its date, which rejects a misread
date. A scanned circular has no text layer and yields no rows; the script
then exits without writing, and data/holidays.csv is filled in by hand from
the PDF.

Usage:
    python scripts/extract_holidays.py <pdf-url-or-path> [--out data/holidays.csv]

Exit codes: 0 written · 1 rows failed validation · 2 no rows found.
"""
import argparse
import csv
import io
import os
import re
import sys
from datetime import datetime

import pdfplumber
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT = os.path.join(ROOT, "data", "holidays.csv")
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"

ROW = re.compile(
    r"^\s*\d+\.\s+(?P<name>.+?)\s+(?P<date>\d{1,2}\s+[A-Za-z]+\s+\d{4})\s+(?P<day>[A-Za-z]+)\s*$"
)


def read_pdf_text(source: str) -> str:
    if re.match(r"^https?://", source):
        # The university site answers 403 to clients without a browser User-Agent.
        response = requests.get(source, headers={"User-Agent": BROWSER_UA}, timeout=60, verify=False)
        response.raise_for_status()
        handle = io.BytesIO(response.content)
    else:
        handle = open(source, "rb")
    with handle, pdfplumber.open(handle) as pdf:
        return "\n".join(page.extract_text() or "" for page in pdf.pages)


def parse_rows(text: str):
    """Return (rows, errors). A row is (date, name); errors name the bad lines."""
    rows, errors = [], []
    for line in text.splitlines():
        match = ROW.match(line)
        if not match:
            continue
        try:
            date = datetime.strptime(match["date"], "%d %B %Y").date()
        except ValueError:
            errors.append(f"unreadable date: {line.strip()!r}")
            continue
        if date.strftime("%A").lower() != match["day"].lower():
            errors.append(f"{match['date']} is a {date:%A}, the circular says {match['day']}: {line.strip()!r}")
            continue
        rows.append((date, " ".join(match["name"].split())))
    years = {date.year for date, _ in rows}
    if len(years) > 1:
        errors.append(f"rows span several years: {sorted(years)}")
    return sorted(rows), errors


def main() -> int:
    parser = argparse.ArgumentParser(description="Extract holidays from the university's holiday circular PDF.")
    parser.add_argument("source", help="URL or local path of the holiday circular PDF")
    parser.add_argument("--out", default=DEFAULT_OUT, help="CSV to write (default: data/holidays.csv)")
    args = parser.parse_args()

    rows, errors = parse_rows(read_pdf_text(args.source))
    if errors:
        print("Rows failed validation; nothing written:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    if not rows:
        print(
            "No holiday rows found. A scanned circular has no text layer: "
            f"fill {os.path.relpath(args.out, ROOT)} by hand (holiday_date,holiday_name).",
            file=sys.stderr,
        )
        return 2

    with open(args.out, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["holiday_date", "holiday_name"])
        for date, name in rows:
            writer.writerow([date.isoformat(), name])

    print(f"Wrote {len(rows)} holidays to {os.path.relpath(args.out, ROOT)}:")
    for date, name in rows:
        print(f"  {date:%Y-%m-%d} {date:%a}  {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
