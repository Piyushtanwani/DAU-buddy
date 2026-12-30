import os
import sys
import logging
import requests
import pdfplumber
import pandas as pd
from bs4 import BeautifulSoup
import re
from datetime import datetime
import psycopg2.extras

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import config
from core.database import db_connection

logger = config.get_logger("scripts.seed_calendar")

# Written by scripts/extract_holidays.py from the holiday circular, or by hand
# when the circular is a scan. Columns: holiday_date (YYYY-MM-DD), holiday_name.
HOLIDAYS_CSV = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "holidays.csv")
ACADEMIC_CAL_URL = "https://www.daiict.ac.in/academic-calendar"

def parse_date(date_str: str, year: int = 2026):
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

def extract_dates_from_range(date_str: str, year: int = 2026):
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

def load_holidays(path: str = HOLIDAYS_CSV) -> list:
    """Read and validate every row before anything is written: a bad file
    raises here, so holiday_calendar keeps its previous contents."""
    import csv
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise ValueError(f"{path} has no holiday rows")
    holidays = []
    for line_no, row in enumerate(rows, start=2):
        name = (row.get("holiday_name") or "").strip()
        try:
            date = datetime.strptime((row.get("holiday_date") or "").strip(), "%Y-%m-%d").date()
        except ValueError:
            raise ValueError(f"{path}:{line_no}: holiday_date must be YYYY-MM-DD, got {row.get('holiday_date')!r}")
        if not name:
            raise ValueError(f"{path}:{line_no}: holiday_name is empty")
        holidays.append((date.isoformat(), name, date.strftime("%A"), date.strftime("%d %B %Y")))
    return holidays


def seed_holidays(conn):
    holidays = load_holidays()
    logger.info(f"Seeding {len(holidays)} holidays from {HOLIDAYS_CSV}...")
    insert_query = """
        INSERT INTO holiday_calendar (
            holiday_date, holiday_name, day_of_week, raw_date_text
        ) VALUES %s
    """
    with conn.cursor() as cur:
        cur.execute("TRUNCATE TABLE holiday_calendar;")
        psycopg2.extras.execute_values(cur, insert_query, holidays, page_size=100)
    logger.info(f"Inserted {len(holidays)} holiday records.")

def seed_academic_calendar(conn):
    logger.info("Downloading Academic Calendar HTML...")
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
    }
    try:
        response = requests.get(ACADEMIC_CAL_URL, headers=headers, verify=False)
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")
        
        # Often academic calendar tables are present
        tables = soup.find_all("table")
        records = []
        
        semester_type = "Current Semester" # Fallback
        
        for table in tables:
            # Check if there is a caption or previous heading
            prev_h = table.find_previous(['h2', 'h3', 'h4'])
            if prev_h:
                semester_type = prev_h.get_text(strip=True)
                
            rows = table.find_all("tr")
            for row in rows:
                cols = row.find_all(["td", "th"])
                cols = [c.get_text(strip=True) for c in cols]
                if len(cols) >= 3:
                    if "Sr." in cols[0] or "Year" in cols[0] or "Event" in cols[1]:
                        continue
                        
                    event_str = cols[1]
                    date_str = cols[2]
                    
                    start_date, end_date = extract_dates_from_range(date_str, 2026)
                    
                    records.append((
                        event_str,
                        start_date,
                        end_date,
                        date_str,
                        semester_type,
                        "", # description
                        ACADEMIC_CAL_URL
                    ))
                    
        if records:
            insert_query = """
                INSERT INTO academic_calendar (
                    event_name, start_date, end_date, raw_date_text, semester_type, description, source_url
                ) VALUES %s
            """
            with conn.cursor() as cur:
                cur.execute("TRUNCATE TABLE academic_calendar;")
                psycopg2.extras.execute_values(cur, insert_query, records, page_size=100)
            logger.info(f"Inserted {len(records)} academic calendar records.")
        else:
            logger.warning("No academic calendar records found.")
            
    except Exception as e:
        logger.error(f"Error seeding academic calendar: {e}")

def main():
    try:
        with db_connection() as conn:
            seed_holidays(conn)
            seed_academic_calendar(conn)
            conn.commit()
            
        logger.info("Successfully seeded all calendar data.")
    except Exception as e:
        logger.error(f"Failed to seed calendar data: {e}")
        sys.exit(1)

if __name__ == "__main__":
    import urllib3
    urllib3.disable_warnings()
    main()
