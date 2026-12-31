"""
semester_refresh.py — Semester Data Refresh Runner
==================================================
Runs docs/semester-checklist.md from a shell, step by step, asking before each.
The first failed check stops the run and prints how to restore and resume.

A step whose Datasets are registered in core.ingestion runs exactly as the
maintainer page runs it: Preview, a summary to read, Apply, checks, all
recorded in the same Refresh. The other steps run their seed scripts and check
row counts against the Refresh's baseline.

Usage:
    python scripts/semester_refresh.py                 # every step, asking before each
    python scripts/semester_refresh.py --from 4        # resume at step 4
    python scripts/semester_refresh.py --only 1        # one step
    python scripts/semester_refresh.py --dry-run       # parse and summarise every input; write nothing
    python scripts/semester_refresh.py --yes           # no prompts
    python scripts/semester_refresh.py --upload holidays.circular=F.csv   # a Dataset's optional Upload

Steps:
    0 open refresh (backup + baseline)   1 calendar   2 curriculum + timetable   3 venues
    4 people   5 documents   6 library   7 tests + close

Step 0 opens a Refresh, or resumes the one already open: its backup and
baseline are taken once, so a resumed run is compared with the database as it
was before the refresh began.
"""
import argparse
import csv
import datetime
import getpass
import glob
import json
import os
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

# Tables each seed-script step writes; a failed step prints the commands that
# restore them together from the Refresh's backup. personal_schedule_modifications
# holds a foreign key to timetables, so the two are emptied and refilled together.
STEP_TABLES = {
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

ACTOR = f"shell:{getpass.getuser()}"
SUMMARY_ROWS = 25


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
    check(table in baseline, f"the refresh baseline counts {table} (open the refresh from this runner)")
    now, before = count(table), baseline[table]
    floor = int(before * (1 - max_drop))
    check(now >= floor, f"{table}: {before} -> {now} (must stay >= {floor})")


def run_script(ctx, number, script, label, *args):
    if ctx.refresh and ctx.refresh.get("backup_path"):
        ctx.restore_from = (STEP_TABLES[number], ctx.refresh["backup_path"])
    if args:
        print(INFO(f"{label} ..."))
        result = subprocess.run([sys.executable, os.path.join(SCRIPTS, script), *args], cwd=ROOT)
        check(result.returncode == 0, f"{label} exited 0")
    else:
        check(run(script, label), f"{label} exited 0")


# ── Engine steps ──────────────────────────────────────────────────────────────
def step_refresh(ctx):
    from core.ingestion import jobs
    if ctx.dry_run:
        for table in TABLES:
            print(INFO(f"{table}: {count(table)} rows now"))
        return
    open_refresh = next((r for r in jobs.list_refreshes() if r["status"] == "open"), None)
    if open_refresh:
        print(OK(f"resuming refresh {open_refresh['name']!r} (id {open_refresh['id']})"))
        refresh_id = open_refresh["id"]
        if not jobs.get_refresh(refresh_id)["backed_up"]:
            print(INFO("its backup failed: taking it again ..."))
            jobs.retry_backup(refresh_id, ACTOR)
    else:
        name = ctx.name or f"Refresh {datetime.date.today().isoformat()}"
        print(INFO(f"opening refresh {name!r}: backing up the database ..."))
        refresh_id = jobs.open_refresh(name, ACTOR, baseline_tables=TABLES)["refresh_id"]
    refresh = jobs.get_refresh(refresh_id)
    check(refresh["backed_up"], "backup and baseline recorded")
    ctx.refresh = refresh


def print_summary(summary):
    if summary.get("source"):
        print(INFO(f"source: {summary['source']}"))
    for table, value in summary.items():
        if isinstance(value, dict) and "live" in value and "staged" in value:
            print(INFO(f"{table}: {value['live']} rows now -> {value['staged']} staged"))
    for warning in summary.get("warnings", []):
        print(_c("33;1", f"[WARN] {warning}"))
    for section in summary.get("sections", []):
        print(_c("2", f"      {section['title']} ({len(section['rows'])}): {' | '.join(section['columns'])}"))
        for row in section["rows"][:SUMMARY_ROWS]:
            print(_c("2", f"      {' | '.join(str(c) for c in row)}"))
        if len(section["rows"]) > SUMMARY_ROWS:
            print(_c("2", f"      ... {len(section['rows']) - SUMMARY_ROWS} more"))


def run_dataset(ctx, dataset):
    from core.database import db_connection
    from core.ingestion import jobs
    print(_c("1", f"  {dataset.title}"))
    paths = {name: path for (key, name), path in ctx.uploads.items() if key == dataset.key}
    if ctx.dry_run:
        staged = dataset.parse(paths)
        with db_connection() as conn, conn.cursor() as cur:
            summary = dataset.summarise(staged, cur)
            conn.rollback()
        print_summary({**summary, "warnings": staged.warnings})
        return
    step = next(s for s in jobs.get_refresh(ctx.refresh["id"])["steps"] if s["dataset"] == dataset.key)
    if step["state"] in ("applied", "skipped"):
        print(OK(f"{dataset.title} already {step['state']} in this refresh"))
        return
    try:
        upload_ids = [jobs.register_upload(dataset.key, name, open(path, "rb"), os.path.basename(path), ACTOR)
                      for name, path in paths.items()]
        preview = jobs.get_job(jobs.queue_preview(dataset.key, ACTOR, ctx.refresh["id"], upload_ids))
        check(preview["status"] == "succeeded", f"{dataset.title} preview ({preview['error'] or 'ok'})")
        print_summary(preview["summary"])
        if not ctx.confirm(f"Apply {dataset.title}?"):
            jobs.reject_preview(preview["id"], ACTOR)
            raise StepFailed(f"{dataset.title} not applied")
        applied = jobs.get_job(jobs.queue_apply(preview["id"], ACTOR))
    except jobs.Refused as e:
        check(False, str(e))
    for c in applied["checks"] or []:
        print((OK if c["passed"] else FAIL)(f"{c['rule']} — {c['detail']}"))
    if applied["status"] != "succeeded":
        if applied["wrote_at"]:
            from core.ingestion import storage
            ctx.restore_from = (list(dataset.tables), str(storage.job_dir(applied["id"]) / "backup.dump"))
        check(False, f"{dataset.title} apply ({applied['error']})")


def dataset_step(number):
    def run_step(ctx):
        from core.ingestion import datasets
        for dataset in sorted((d for d in datasets.REGISTRY.values() if d.step == number), key=lambda d: d.key):
            run_dataset(ctx, dataset)
    return run_step


# ── Seed-script steps ─────────────────────────────────────────────────────────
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
    if ctx.dry_run:
        return
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", "tests"], cwd=ROOT)
    check(result.returncode == 0, "test suite passes")
    changed = subprocess.run(["git", "status", "--short", "--", *TRACKED_INPUTS],
                             cwd=ROOT, capture_output=True, text=True).stdout.strip()
    print(INFO("Tracked inputs to commit:" if changed else "No tracked inputs changed."))
    if changed:
        print(changed)
    if ctx.refresh and ctx.confirm(f"Close refresh {ctx.refresh['name']!r}?"):
        from core.ingestion import jobs
        try:
            for table, c in jobs.close_refresh(ctx.refresh["id"], ACTOR).items():
                print(INFO(f"{table}: {c['before']} -> {c['after']}"))
        except jobs.Refused as e:
            check(False, str(e))


STEP_TITLES = {
    0: "Open refresh: backup and baseline", 1: "Holidays and academic calendar", 2: "Curriculum and timetable",
    3: "Venues", 4: "Faculty, staff and doctoral scholars", 5: "Academic documents", 6: "Library catalogue",
    7: "Tests and close",
}
SCRIPT_STEPS = {2: step_timetable, 3: step_venues, 4: step_people, 5: step_documents, 6: step_library}


def steps():
    """(number, title, fn): a step with registered Datasets runs through the engine."""
    from core.ingestion import datasets
    with_datasets = {d.step for d in datasets.REGISTRY.values()}
    out = [(0, STEP_TITLES[0], step_refresh)]
    for number in range(1, 7):
        fn = dataset_step(number) if number in with_datasets else SCRIPT_STEPS.get(number)
        if fn:
            out.append((number, STEP_TITLES[number], fn))
    return out + [(7, STEP_TITLES[7], step_tests)]


# ── Runner ────────────────────────────────────────────────────────────────────
class Context:
    def __init__(self, args):
        self.dry_run = args.dry_run
        self.assume_yes = args.yes
        self.name = args.name
        self.uploads = {}
        for spec in args.upload or []:
            key, _, path = spec.partition("=")
            dataset, _, name = key.partition(".")
            if not (dataset and name and path):
                raise SystemExit(f"--upload takes DATASET.NAME=PATH, got {spec!r}")
            self.uploads[(dataset, name)] = path
        self.refresh = None
        self.restore_from = None   # (tables, backup) a failed step wrote

    @property
    def baseline(self):
        if not self.refresh:
            raise StepFailed("no open refresh: run step 0 first")
        return self.refresh["baseline"] or {}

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


def skip_datasets(ctx, number):
    """Record a skipped engine step in the Refresh, with the reason."""
    from core.ingestion import datasets, jobs
    keys = [d.key for d in datasets.REGISTRY.values() if d.step == number]
    if ctx.dry_run or not ctx.refresh or not keys:
        return
    reason = input(_c("1", "  Reason, for the audit log: ")).strip() or "skipped from the shell"
    for key in keys:
        try:
            jobs.skip_step(ctx.refresh["id"], key, reason, ACTOR)
        except jobs.Refused as e:
            print(INFO(str(e)))


def print_recovery(ctx, number):
    print(_c("31;1", f"\nStopped at step {number}."))
    if ctx.restore_from:
        tables, backup = ctx.restore_from
        sql = os.path.join(os.path.dirname(backup), "restore.sql")
        print(f"Step {number} wrote {', '.join(tables)}. Restore them together from {backup}:")
        print(f"  pg_restore --data-only {' '.join('-t ' + t for t in tables)} -f {sql} {backup}")
        print(f'  psql -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -X -v ON_ERROR_STOP=1 --single-transaction '
              f'-c "TRUNCATE {", ".join(tables)}" -f {sql}')
        if number == 2:
            print("  git checkout -- data/curriculum.json")
    print(f"Fix the cause, then resume:\n  python scripts/semester_refresh.py --from {number}")


def main():
    parser = argparse.ArgumentParser(description="Run the semester data refresh checklist.")
    parser.add_argument("--from", dest="start", type=int, default=0, help="first step to run (0-7)")
    parser.add_argument("--only", type=int, help="run just this step")
    parser.add_argument("--dry-run", action="store_true", help="parse and summarise every input; write nothing")
    parser.add_argument("--yes", action="store_true", help="answer yes to every prompt")
    parser.add_argument("--name", help="name of a new refresh (default: 'Refresh <date>')")
    parser.add_argument("--upload", action="append", metavar="DATASET.NAME=PATH",
                        help="a file for a Dataset's Upload, e.g. holidays.circular=typed.csv")
    args = parser.parse_args()

    load_dotenv_if_available()
    from core.ingestion import jobs, load_datasets, worker
    load_datasets()
    jobs.LAUNCHER = worker.run_job   # jobs run inline: each call returns once its job has finished

    ctx = Context(args)
    print(_c("34;1", f"\nSemester data refresh — {'dry run' if ctx.dry_run else 'live'}\n"))
    all_steps = steps()
    if not ctx.dry_run and (args.only or args.start) and (args.only != 0):
        step_refresh(ctx)   # a resumed run needs the open refresh's baseline and backup
    selected = [s for s in all_steps if (s[0] == args.only if args.only is not None else s[0] >= args.start)]

    for number, title, fn in selected:
        print(_c("34;1", f"── Step {number}: {title} " + "─" * max(0, 50 - len(title))))
        choice = ctx.choose(number, title)
        if choice == "s":
            skip_datasets(ctx, number)
            print(SKIP(f"step {number}"))
            continue
        if choice == "q":
            print(f"Quit. Resume with: python scripts/semester_refresh.py --from {number}")
            sys.exit(0)
        ctx.restore_from = None
        try:
            fn(ctx)
        except StepFailed:
            print_recovery(ctx, number)
            sys.exit(1)
        print()

    print(_c("32;1", "All selected steps passed." if not ctx.dry_run else "Dry run finished: inputs and current state checked."))


if __name__ == "__main__":
    main()
