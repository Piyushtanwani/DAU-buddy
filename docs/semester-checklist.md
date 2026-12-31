# Semester data refresh checklist

**Run this at the start of every semester with `make semester-refresh`.** It
walks the steps below in order, asks before each one, and stops at the first
failed check. `make semester-refresh DRY=1` checks the inputs and writes
nothing; `FROM=<n>` resumes at step n. Most seed scripts empty their table
before inserting, so every step ends with a check.

## TL;DR

- **Seven datasets**: calendar, curriculum + timetable, venues, people, documents, library — plus a restart.
- **Calendar comes from the website**: the newest holiday circular linked in the academic-calendar page footer, and that page's semester tables.
- **Replaced wholesale** (`TRUNCATE`): holidays, academic calendar, timetables, faculty, staff, scholars.
- **Merged** (upsert): venues, library books, documents — rows that disappeared upstream stay until deleted by hand.
- Each step: **get the source → run the script → check counts and one real answer**.

| # | Dataset | Source | Command | Writes |
|---|---|---|---|---|
| 1 | Holidays | holiday circular PDF linked in the academic-calendar page footer | `python scripts/seed_calendar.py` | `holiday_calendar` (replaced) |
| 1 | Academic calendar | academic calendar web page | same run | `academic_calendar` (replaced) |
| 2 | Curriculum | `data/Core & Electives.xlsx` | `python scripts/parse_curriculum.py` | `data/curriculum.json` |
| 2 | Timetable | `data/Lecture Data.xlsx`, `data/Lab Data.xlsx` | `python scripts/seed_timetable.py` | `timetables` (replaced) |
| 3 | Venues | `data/room_capacity.csv` | `python scripts/seed_venues.py` | `venues` (upsert) |
| 4 | Faculty / staff / scholars | university website (scraped) | `make seed` · `python scripts/seed_scholars.py` | `faculty`, `staff`, `doctoral_scholars` (replaced) |
| 5 | Academic documents | intranet listing in `config/document_collections.yaml` | `python scripts/seed_documents.py` | `documents`, `document_chunks` (merged by checksum) |
| 6 | Library | `data/library_data.csv` | `python scripts/seed_library.py` | `library_books` (upsert on `Acc_No`) |
| 7 | Running server | — | restart the API server | in-memory caches |

---

## 0. Before you start

Run everything from the repo root with the virtualenv active and `.env`
pointing at the target database.

```bash
git switch develop && git pull
source .venv/bin/activate
export $(grep -E '^DB_[A-Z]+=' .env | xargs)   # database settings only
PGPASSWORD="$DB_PASSWORD" pg_dump -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" "$DB_NAME" \
  > ~/dau-buddy-backup-$(date +%F).sql   # outside the repo: the dump holds personal contact data
```

Two helpers used by every check below — paste them into the shell once:

```bash
# Call any MCP tool exactly as web chat does.
ask() { python -c "import sys, json; from api.services.tool_bridge import dispatch; print(dispatch(sys.argv[1], json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}))" "$@"; }

# Row counts per table.
rows() { python -c "
import sys
from core.database import db_connection
with db_connection() as conn, conn.cursor() as cur:
    for table in sys.argv[1:]:
        cur.execute(f'SELECT count(*) FROM {table}')
        print(f'{table:20} {cur.fetchone()[0]}')" "$@"; }

# Baseline — keep this output to compare against after each step.
rows holiday_calendar academic_calendar timetables venues faculty staff doctoral_scholars documents document_chunks library_books
```

---

## 1. Holidays and academic calendar

**Both come from the academic-calendar page.** `seed_calendar.py` downloads
the newest "Holidays <year>" circular linked in its footer and parses the
page's semester tables. Every row is validated first, and both tables are
replaced in one transaction, so a bad source leaves the previous calendar in
place and exits 1.

- [ ] Preview the holidays the seed will write. Only rows whose weekday matches their date are taken:

```bash
python scripts/extract_holidays.py
```

- [ ] Exit code 2 means the circular is a scan with no text. Type its rows into a CSV (`holiday_date,holiday_name`), then pass it: `python scripts/seed_calendar.py --holidays FILE.csv`.
- [ ] To correct OCR slips in holiday names (`Eid-UI-Fitr` → `Eid-ul-Fitr`), write the rows out, edit them, and pass the CSV the same way: `python scripts/extract_holidays.py --out FILE.csv`.
- [ ] Academic-calendar dates written without a year take it from their semester heading: Autumn 2026-27 → 2026, Winter and Summer 2026-27 → 2027.
- [ ] Run and check:

```bash
python scripts/seed_calendar.py
rows holiday_calendar academic_calendar
ask get_upcoming_holidays '{"limit": 5}'
ask get_midsem_dates
ask get_endsem_dates
ask get_next_academic_event
```

**Done when** the next holiday is a real upcoming date, and mid-sem and
end-sem dates fall inside the new semester.

---

## 2. Curriculum and timetable

**Order matters**: the timetable seed reads `data/curriculum.json` to map
course codes to programs and semesters, so the curriculum goes first.

- [ ] Replace `data/Core & Electives.xlsx` with the new semester's workbook. It must keep the `Core` and `Elective` sheets.
- [ ] Rebuild the curriculum JSON:

```bash
python scripts/parse_curriculum.py      # logs "Parsed N courses into curriculum.json"
```

- [ ] Replace the timetable workbooks, using **exactly** these names:
  - `data/Lecture Data.xlsx`
  - `data/Lab Data.xlsx`
- [ ] Delete any other `*lecture*.xlsx` / `*lab*.xlsx` in `data/`. The seed takes the exact names first, then the **first** filename containing `lecture` or `lab`, so a stale file can be picked.
- [ ] Run and check:

```bash
python scripts/seed_timetable.py
rows timetables venues
ask list_programs
ask get_program_timetable '{"program_name": "B Tech (CS)", "day": "Monday"}'
ask get_electives '{"program_name": "B Tech (CS)"}'
```

**Done when** `list_programs` shows the new batches, and one program's Monday
matches the published PDF timetable.

---

## 3. Venues

`seed_timetable.py` already inserts every room it finds in the timetable.
This step adds capacity, type and booking contact.

- [ ] Update `data/room_capacity.csv` (gitignored; start from `data/room_capacity.csv.example`) for new or renamed rooms.
- [ ] Run and check:

```bash
python scripts/seed_venues.py
ask get_venue_info '{"venue_id": "CEP-102"}'     # any room from the new timetable
```

Rooms removed from the CSV stay in `venues`; delete them by hand if they are gone.

---

## 4. Faculty, staff and doctoral scholars

**Scraped live from the university website and replaced wholesale.** The
three seeds exit without writing when a scrape returns nothing,
but a *partial* scrape (one listing page down) still replaces the table.

```bash
make seed                               # faculty, then staff
python scripts/seed_scholars.py
rows faculty staff doctoral_scholars    # compare with the baseline
```

- [ ] Counts are within a few of the baseline. A large drop means a listing page failed — restore from the backup and rerun.
- [ ] Spot-check one new joiner and one person who left:

```bash
ask search_faculty '{"query": "<new faculty name>"}'
ask search_staff '{"query": "<new staff name>"}'
```

- [ ] A new faculty **category** (a new listing page on the website) needs a `(url, category)` line in `_FACULTY_CATEGORIES` in `scrapers/faculty_scraper.py`.

---

## 5. Academic documents

**Synced from the intranet directory listing.** Unchanged files are skipped by
checksum; changed files are re-chunked; for each program the document with the
newest effective year is marked `is_latest` and answers questions by default.

- [ ] Open the listing URL in `config/document_collections.yaml` and look for new or revised PDFs.
- [ ] A new **kind** of document (a new folder or filename prefix) needs a new entry under `collections:` in that file.
- [ ] Run and check:

```bash
python scripts/seed_documents.py
rows documents document_chunks
ask list_academic_documents
ask search_academic_requirements '{"query": "minimum credits to graduate"}'
```

**Done when** each new PDF appears in `list_academic_documents`, and the
search cites the new edition.

A PDF deleted from the intranet keeps its row; set its `status` to something
other than `active` to take it out of search.

---

## 6. Library catalogue

- [ ] Get a fresh catalogue export from the library with the **same columns** as the current header:

```
Acc_Date,Acc_No,Title,ISBN,Author_Editor,Edition_Volume,Place_Publisher,Year,Pages,Class_No,description,poster_url,book_url
```

- [ ] Replace `data/library_data.csv`, then run and check:

```bash
python scripts/seed_library.py
rows library_books
ask search_library_books '{"query": "<title of a book added this semester>"}'
```

Rows are upserted on `Acc_No`: new accessions are added, existing ones are
updated, and **withdrawn books stay** until deleted by hand.

---

## 7. Restart, test, commit

- [ ] Restart the API server so no process keeps serving the old data.
- [ ] Run the test suite:

```bash
make test
```

- [ ] In web chat, ask one question per dataset: today's timetable, the next holiday, a new faculty member's office, a programme's credit requirement, a book title.
- [ ] Commit the tracked inputs that changed — `data/Core & Electives.xlsx`, `data/curriculum.json`, `data/Lecture Data.xlsx`, `data/Lab Data.xlsx`, `data/library_data.csv` — on a branch, and open a PR against `develop`.

---

## Why

- **The scripts trust their inputs.** None of them compares the new data with
  the old, so a wrong file or a half-failed scrape replaces good rows
  silently. The row counts and the `ask` checks are the only guard.
- **Wrong dates are worse than missing ones.** A holiday stored in the wrong
  year answers "when is the next holiday?" confidently and incorrectly.
