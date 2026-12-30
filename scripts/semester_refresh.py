"""
semester_refresh.py — Semester Data Refresh Runner
==================================================
Runs docs/semester-checklist.md step by step: checks each step's inputs, asks
before running it, runs the seed scripts, then checks the database against
fixed rules. The first failed check stops the run and prints the restore and
resume commands.

Usage:
    python scripts/semester_refresh.py                 # every step, asking before each
    python scripts/semester_refresh.py --from 4        # resume at step 4
    python scripts/semester_refresh.py --only 1        # one step
    python scripts/semester_refresh.py --dry-run       # inputs and current state only; writes nothing
    python scripts/semester_refresh.py --yes           # no prompts
    python scripts/semester_refresh.py --holidays F.csv  # holidays typed from a scanned circular

Steps:
    0 backup + baseline   1 calendar          2 curriculum + timetable   3 venues
    4 people              5 documents         6 library                  7 tests

State for one refresh lives in ~/dau-buddy-refresh/<date>/: the pg_dump backup
(custom format, restorable per table) and baseline.json, the row counts taken
before step 1. A later run on the same day reuses both, so a resumed run is
compared with the database as it was before the refresh began. A dry run
reads and validates every input, writes no file and changes no table.
"""
import argparse
import csv
import datetime
import glob
import json
import os
import shutil
import subprocess
import sys

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(SCRIPTS)
DATA = os.path.join(ROOT, "data")
sys.path.insert(0, ROOT)
sys.path.insert(0, SCRIPTS)

from setup_db import FAIL, INFO, OK, SKIP, _c, load_dotenv_if_available, run  # noqa: E402

TABLES = [
    "holiday_calendar", "academic_calendar", "timetables", "venues", "faculty",
    "staff", "doctoral_scholars", "documents", "document_chunks", "library_books",
]

# A replaced directory table may shrink by this fraction before the step fails:
# staff leave between semesters, a failed listing page drops far more.
PEOPLE_MAX_DROP = 0.10

# An input file older than this was probably not replaced for the new semester.
STALE_INPUT_DAYS = 90

LIBRARY_HEADER = [
    "Acc_Date", "Acc_No", "Title", "ISBN", "Author_Editor", "Edition_Volume",
    "Place_Publisher", "Year", "Pages", "Class_No", "description", "poster_url", "book_url",
]

# Tables each step writes; a failed step prints the commands that restore them
# together from the backup. personal_schedule_modifications holds a foreign key
# to timetables, so the two are emptied and refilled in the same transaction.
STEP_TABLES = {
    1: ["holiday_calendar", "academic_calendar"],
    2: ["timetables", "personal_schedule_modifications", "venues"],
    3: ["venues"],
    4: ["faculty", "staff", "doctoral_scholars"],
    5: ["documents", "document_chunks"],
    6: ["library_books"],
}

TRACKED_INPUTS = [
    "data/Core & Electives.xlsx", "data/curriculum.json",
    "data/Lecture Data.xlsx", "data/Lab Data.xlsx", "data/library_data.csv",
]


class StepFailed(Exception):
    pass


# ── Database helpers ──────────────────────────────────────────────────────────
def query(sql, params=()):
    from core.database import db_connection
    with db_connection() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def count(table):
    return query(f"SELECT count(*) FROM {table}")[0][0]


def counts():
    return {table: count(table) for table in TABLES}


def ask_tool(name, args=None, chars=400):
    """Print a tool's answer, as web chat would receive it, for a human to read."""
    from api.services.tool_bridge import dispatch
    text = dispatch(name, args or {})
    print(_c("2", f"    {name}({json.dumps(args or {})}):"))
    for line in text[:chars].splitlines():
        print(_c("2", f"      {line}"))


# ── Checks ────────────────────────────────────────────────────────────────────
def check(condition, message):
    if condition:
        print(OK(message))
    else:
        print(FAIL(message))
        raise StepFailed(message)


def require_file(path):
    check(os.path.exists(path), f"{os.path.relpath(path, ROOT)} exists")


def warn_if_stale(path, confirm):
    age = (datetime.datetime.now() - datetime.datetime.fromtimestamp(os.path.getmtime(path))).days
    name = os.path.relpath(path, ROOT)
    if age <= STALE_INPUT_DAYS:
        print(OK(f"{name} modified {age} day(s) ago"))
        return
    print(_c("33;1", f"[WARN] {name} was modified {age} days ago — replaced for this semester?"))
    if not confirm(f"Continue with this {name}?"):
        raise StepFailed(f"{name} not confirmed")


def no_drop(table, baseline, max_drop=0.0):
    now, before = count(table), baseline[table]
    floor = int(before * (1 - max_drop))
    check(now >= floor, f"{table}: {before} -> {now} (must stay >= {floor})")


def run_script(ctx, number, script, label, *args):
    ctx.wrote_step = number
    if args:
        print(INFO(f"{label} ..."))
        result = subprocess.run([sys.executable, os.path.join(SCRIPTS, script), *args], cwd=ROOT)
        check(result.returncode == 0, f"{label} exited 0")
    else:
        check(run(script, label), f"{label} exited 0")


# ── Steps ─────────────────────────────────────────────────────────────────────
def step_backup(ctx):
    if os.path.exists(ctx.backup) and os.path.exists(ctx.baseline_path):
        print(OK(f"reusing today's backup {ctx.backup}"))
        print(OK(f"reusing today's baseline {ctx.baseline_path}"))
        return
    if ctx.dry_run:
        print(SKIP("backup and baseline are taken on a real run"))
        return
    os.makedirs(ctx.state_dir, mode=0o700, exist_ok=True)
    check(shutil.which("pg_dump") is not None, "pg_dump is on PATH")
    env = dict(os.environ, PGPASSWORD=os.getenv("DB_PASSWORD", ""))
    print(INFO(f"pg_dump -> {ctx.backup} ..."))
    result = subprocess.run(
        ["pg_dump", "-Fc", "-h", os.getenv("DB_HOST", "localhost"), "-p", os.getenv("DB_PORT", "5432"),
         "-U", os.getenv("DB_USER", "postgres"), "-f", ctx.backup, os.getenv("DB_NAME", "daiict_db")],
        env=env,
    )
    check(result.returncode == 0 and os.path.getsize(ctx.backup) > 0, "backup written")
    with open(ctx.baseline_path, "w") as f:
        json.dump(counts(), f, indent=2)
    print(OK(f"baseline written to {ctx.baseline_path}"))


def step_calendar(ctx):
    import extract_holidays
    import seed_calendar
    try:
        page_html = extract_holidays.fetch(extract_holidays.ACADEMIC_CAL_URL).decode("utf-8", "replace")
        source = ctx.holidays or extract_holidays.find_circular_url(page_html)
        _, rows = extract_holidays.load(source)
    except extract_holidays.InvalidRows as e:
        for error in e.errors:
            print(FAIL(error))
        raise StepFailed("holiday rows failed validation")
    except extract_holidays.NoRows as e:
        print(FAIL(f"{e}: a scanned circular has no text layer"))
        print(INFO("Type its rows into a CSV (holiday_date,holiday_name), then pass --holidays FILE.csv"))
        raise StepFailed("no holiday rows")
    except Exception as e:
        check(False, f"holiday circular read ({type(e).__name__}: {e})")
    years = sorted({str(day.year) for day, _ in rows})
    print(OK(f"{len(rows)} holidays, year(s) {', '.join(years)}, from {source}"))
    for day, name in rows:
        print(_c("2", f"      {day:%Y-%m-%d} {day:%a}  {name}"))
    try:
        academic = seed_calendar.parse_academic_calendar(page_html)
    except ValueError as e:
        check(False, str(e))
    semesters = sorted({r[4] for r in academic})
    print(OK(f"{len(academic)} academic calendar rows: {', '.join(semesters)}"))
    if not ctx.dry_run:
        if not ctx.confirm("Replace holiday_calendar and academic_calendar with these?"):
            raise StepFailed("calendar not confirmed")
        run_script(ctx, 1, "seed_calendar.py", "Holidays and academic calendar",
                   *(["--holidays", ctx.holidays] if ctx.holidays else []))
        check(count("holiday_calendar") == len(rows), f"holiday_calendar has the {len(rows)} holidays read")
    today = datetime.date.today()
    check(query("SELECT count(*) FROM holiday_calendar WHERE holiday_date >= %s", (today,))[0][0] > 0,
          "an upcoming holiday exists")
    check(query("SELECT count(*) FROM academic_calendar WHERE start_date >= %s", (today,))[0][0] > 0,
          "an upcoming academic-calendar event exists")
    ask_tool("get_next_holiday")
    ask_tool("get_next_academic_event")


def step_timetable(ctx):
    inputs = [os.path.join(DATA, n) for n in ("Core & Electives.xlsx", "Lecture Data.xlsx", "Lab Data.xlsx")]
    for path in inputs:
        require_file(path)
        warn_if_stale(path, ctx.confirm)
    expected = {os.path.basename(p) for p in inputs[1:]}
    strays = [os.path.basename(p) for p in glob.glob(os.path.join(DATA, "*.xlsx"))
              if os.path.basename(p) not in expected | {"Core & Electives.xlsx"}
              and any(k in os.path.basename(p).lower() for k in ("lecture", "lab"))]
    check(not strays, f"no other lecture/lab workbooks in data/ {strays if strays else ''}".rstrip())
    if not ctx.dry_run:
        if not ctx.confirm("Rebuild curriculum.json and replace the timetable?"):
            raise StepFailed("timetable not confirmed")
        run_script(ctx, 2, "parse_curriculum.py", "Curriculum")
        run_script(ctx, 2, "seed_timetable.py", "Timetable")
        no_drop("venues", ctx.baseline)
    check(count("timetables") > 0, "timetables is not empty")
    ask_tool("list_programs")


def step_venues(ctx):
    path = os.path.join(DATA, "room_capacity.csv")
    require_file(path)
    warn_if_stale(path, ctx.confirm)
    if not ctx.dry_run:
        if not ctx.confirm("Upsert venues from room_capacity.csv?"):
            raise StepFailed("venues not confirmed")
        run_script(ctx, 3, "seed_venues.py", "Venues")
        no_drop("venues", ctx.baseline)


def step_people(ctx):
    if ctx.dry_run:
        for table in ("faculty", "staff", "doctoral_scholars"):
            print(INFO(f"{table}: {count(table)} rows now"))
        return
    if not ctx.confirm("Scrape the website and replace faculty, staff and doctoral_scholars?"):
        raise StepFailed("people not confirmed")
    for script, label, table in (("seed_faculty.py", "Faculty", "faculty"),
                                 ("seed_staff.py", "Staff", "staff"),
                                 ("seed_scholars.py", "Doctoral scholars", "doctoral_scholars")):
        run_script(ctx, 4, script, label)
        no_drop(table, ctx.baseline, PEOPLE_MAX_DROP)


def step_documents(ctx):
    require_file(os.path.join(ROOT, "config", "document_collections.yaml"))
    if not ctx.dry_run:
        if not ctx.confirm("Sync academic documents from the intranet?"):
            raise StepFailed("documents not confirmed")
        run_script(ctx, 5, "seed_documents.py", "Academic documents")
        no_drop("documents", ctx.baseline)
    check(count("document_chunks") > 0, "document_chunks is not empty")
    ask_tool("list_academic_documents", chars=600)


def step_library(ctx):
    path = os.path.join(DATA, "library_data.csv")
    require_file(path)
    warn_if_stale(path, ctx.confirm)
    with open(path, newline="", encoding="utf-8") as f:
        header = next(csv.reader(f))
    check(header == LIBRARY_HEADER, "library_data.csv header matches the expected columns")
    if not ctx.dry_run:
        if not ctx.confirm("Upsert library_books from library_data.csv?"):
            raise StepFailed("library not confirmed")
        run_script(ctx, 6, "seed_library.py", "Library")
        no_drop("library_books", ctx.baseline)


def step_tests(ctx):
    if not ctx.dry_run:
        result = subprocess.run([sys.executable, "-m", "pytest", "-q", "tests"], cwd=ROOT)
        check(result.returncode == 0, "test suite passes")
    print(INFO("Restart the API server so it serves the new data."))
    changed = subprocess.run(["git", "status", "--short", "--", *TRACKED_INPUTS],
                             cwd=ROOT, capture_output=True, text=True).stdout.strip()
    print(INFO("Tracked inputs to commit:" if changed else "No tracked inputs changed."))
    if changed:
        print(changed)


STEPS = [
    (0, "Backup and baseline", step_backup),
    (1, "Holidays and academic calendar", step_calendar),
    (2, "Curriculum and timetable", step_timetable),
    (3, "Venues", step_venues),
    (4, "Faculty, staff and doctoral scholars", step_people),
    (5, "Academic documents", step_documents),
    (6, "Library catalogue", step_library),
    (7, "Tests and wrap-up", step_tests),
]


# ── Runner ────────────────────────────────────────────────────────────────────
class Context:
    def __init__(self, args):
        self.dry_run = args.dry_run
        self.assume_yes = args.yes
        self.holidays = args.holidays
        self.state_dir = os.path.expanduser(os.path.join("~", "dau-buddy-refresh", datetime.date.today().isoformat()))
        self.backup = os.path.join(self.state_dir, "backup.dump")
        self.baseline_path = os.path.join(self.state_dir, "baseline.json")
        self.wrote_step = None
        self._baseline = None

    @property
    def baseline(self):
        if self._baseline is None:
            if not os.path.exists(self.baseline_path):
                raise StepFailed(f"no baseline at {self.baseline_path}: run step 0 first")
            with open(self.baseline_path) as f:
                self._baseline = json.load(f)
        return self._baseline

    def confirm(self, prompt):
        if self.assume_yes:
            return True
        return input(_c("1", f"  {prompt} [y/N] ")).strip().lower() == "y"

    def choose(self, number, title):
        """y runs the step, s skips it, anything else quits."""
        if self.assume_yes or self.dry_run:
            return "y"
        answer = input(_c("1", f"Step {number} — {title}: [y]es / [s]kip / [q]uit? ")).strip().lower()
        return answer if answer in ("y", "s") else "q"


def print_recovery(ctx, number):
    print(_c("31;1", f"\nStopped at step {number}."))
    tables = STEP_TABLES.get(ctx.wrote_step, [])
    if tables and os.path.exists(ctx.backup):
        sql = os.path.join(ctx.state_dir, f"restore-step{ctx.wrote_step}.sql")
        print(f"Step {ctx.wrote_step} wrote {', '.join(tables)}. Restore them together from the backup:")
        print(f"  pg_restore --data-only {' '.join('-t ' + t for t in tables)} -f {sql} {ctx.backup}")
        print(f'  psql -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -X -v ON_ERROR_STOP=1 --single-transaction '
              f'-c "TRUNCATE {", ".join(tables)}" -f {sql}')
        if ctx.wrote_step == 2:
            print("  git checkout -- data/curriculum.json")
    print(f"Fix the cause, then resume:\n  python scripts/semester_refresh.py --from {number}")


def main():
    parser = argparse.ArgumentParser(description="Run the semester data refresh checklist.")
    parser.add_argument("--from", dest="start", type=int, default=0, help="first step to run (0-7)")
    parser.add_argument("--only", type=int, help="run just this step")
    parser.add_argument("--dry-run", action="store_true", help="check inputs and current state; write nothing")
    parser.add_argument("--yes", action="store_true", help="answer yes to every prompt")
    parser.add_argument("--holidays", help="step 1's holiday source: a CSV, or a circular PDF URL or path; "
                                           "default: the circular linked from the academic-calendar page")
    args = parser.parse_args()

    load_dotenv_if_available()
    ctx = Context(args)
    selected = [s for s in STEPS if (s[0] == args.only if args.only is not None else s[0] >= args.start)]
    print(_c("34;1", f"\nSemester data refresh — {'dry run' if ctx.dry_run else 'live'} — state in {ctx.state_dir}\n"))

    for number, title, fn in selected:
        print(_c("34;1", f"── Step {number}: {title} " + "─" * max(0, 50 - len(title))))
        choice = ctx.choose(number, title)
        if choice == "s":
            print(SKIP(f"step {number}"))
            continue
        if choice == "q":
            print(f"Quit. Resume with: python scripts/semester_refresh.py --from {number}")
            sys.exit(0)
        ctx.wrote_step = None
        try:
            fn(ctx)
        except StepFailed:
            print_recovery(ctx, number)
            sys.exit(1)
        print()

    print(_c("32;1", "All selected steps passed." if not ctx.dry_run else "Dry run finished: inputs and current state checked."))


if __name__ == "__main__":
    main()
