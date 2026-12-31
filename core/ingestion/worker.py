"""
Ingestion worker: executes one job.

    python -m core.ingestion.worker <job_id>

core.ingestion.jobs starts it in its own process, so a long scrape or upsert
never holds the API's single uvicorn worker. Its log is the job's job.log.
"""
import logging
import os
import sys
import traceback
from typing import Any, Dict, List, Optional

import psycopg2.extras

from core import config
from core.database import db_connection
from core.ingestion import backup, datasets, storage
from core.ingestion.jobs import _later_applies, record_event, table_counts

logger = config.get_logger("core.ingestion.worker")


def _job(cur, job_id: int) -> Dict[str, Any]:
    cur.execute("SELECT id, kind, status, dataset, refresh_id, preview_job_id, upload_ids, params, staged_sha256, "
                "requested_by FROM ingestion_jobs WHERE id = %s;", (job_id,))
    row = cur.fetchone()
    if not row:
        raise LookupError(f"job {job_id} does not exist")
    keys = ["id", "kind", "status", "dataset", "refresh_id", "preview_job_id", "upload_ids", "params",
            "staged_sha256", "requested_by"]
    return dict(zip(keys, row))


def _job_row(job_id: int) -> Dict[str, Any]:
    with db_connection() as conn, conn.cursor() as cur:
        return _job(cur, job_id)


def _set_step(cur, job: Dict[str, Any], state: str) -> None:
    if job["refresh_id"] is None or job["dataset"] is None:
        return
    cur.execute("UPDATE ingestion_steps SET state = %s, last_job_id = %s, skip_reason = NULL, updated_by = %s, "
                "updated_at = now() WHERE refresh_id = %s AND dataset = %s;",
                (state, job["id"], job["requested_by"], job["refresh_id"], job["dataset"]))


def _finish(job: Dict[str, Any], status: str, *, summary=None, checks=None, error=None,
            staged_sha256=None, step_state: Optional[str] = None) -> None:
    with db_connection() as conn, conn.cursor() as cur:
        # Only a running job finishes: one that startup recovery already failed keeps that verdict.
        cur.execute(
            "UPDATE ingestion_jobs SET status = %s, summary = COALESCE(%s, summary), checks = %s, error = %s, "
            "staged_sha256 = COALESCE(%s, staged_sha256), finished_at = now() WHERE id = %s AND status = 'running' "
            "RETURNING id;",
            (status, psycopg2.extras.Json(summary) if summary is not None else None,
             psycopg2.extras.Json(checks) if checks is not None else None, error, staged_sha256, job["id"]))
        if not cur.fetchone():
            logger.error(f"job {job['id']} was no longer running; its {status} result is not recorded")
            return
        if step_state:
            _set_step(cur, job, step_state)
        record_event(cur, job["requested_by"], f"{job['kind']}_{status}", job["refresh_id"], job["id"],
                     dataset=job["dataset"], error=error)


def _email(subject: str, lines: List[str]) -> None:
    from core.email_service import send_ingestion_email
    send_ingestion_email(subject, lines)


# ── Kinds ─────────────────────────────────────────────────────────────────────
def _run_backup(job):
    path = storage.refresh_dir(job["refresh_id"]) / "backup.dump"
    logger.info(f"Backing up the database to {path}")
    backup.dump(str(path))
    tables = datasets.all_tables()
    with db_connection() as conn, conn.cursor() as cur:
        baseline = table_counts(cur, tables)
        cur.execute("UPDATE ingestion_refreshes SET backup_path = %s, baseline = %s WHERE id = %s;",
                    (str(path), psycopg2.extras.Json(baseline), job["refresh_id"]))
    logger.info(f"Baseline: {baseline}")
    _finish(job, "succeeded", summary={"backup": str(path), "baseline": baseline})


def _run_preview(job):
    dataset = datasets.get(job["dataset"])
    inputs = {}
    if job["upload_ids"]:
        with db_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT upload_name, path FROM ingestion_uploads WHERE id = ANY(%s);", (job["upload_ids"],))
            inputs = dict(cur.fetchall())
    logger.info(f"Parsing {dataset.key} from {inputs or 'its fetched source'}")
    staged = dataset.parse(inputs)
    for table in dataset.tables:
        logger.info(f"Staged {staged.count(table)} rows for {table}")
    with db_connection() as conn, conn.cursor() as cur:
        summary = dataset.summarise(staged, cur)
        conn.rollback()  # summarise reads only; nothing it touched is kept
    summary["warnings"] = staged.warnings
    sha = storage.write_staged(job["id"], staged)
    _finish(job, "succeeded", summary=summary, staged_sha256=sha, step_state="previewed")


def _run_apply(job):
    dataset = datasets.get(job["dataset"])
    with db_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT staged_sha256 FROM ingestion_jobs WHERE id = %s;", (job["preview_job_id"],))
        expected = cur.fetchone()[0]
        refresh_baseline = None
        if job["refresh_id"] is not None:
            cur.execute("SELECT baseline FROM ingestion_refreshes WHERE id = %s;", (job["refresh_id"],))
            refresh_baseline = cur.fetchone()[0]
    staged = storage.read_staged(job["preview_job_id"], expected)

    backup_path = storage.job_dir(job["id"]) / "backup.dump"
    logger.info(f"Backing up {', '.join(dataset.tables)} to {backup_path}")
    backup.dump(str(backup_path), dataset.tables)

    with db_connection() as conn, conn.cursor() as cur:
        before = table_counts(cur, dataset.tables)
        logger.info(f"Writing {dataset.key} ({dataset.mode})")
        dataset.write(staged, cur)
        # Same transaction as the write: wrote_at is set exactly when the rows are live.
        cur.execute("UPDATE ingestion_jobs SET wrote_at = now() WHERE id = %s;", (job["id"],))
    with db_connection() as conn, conn.cursor() as cur:
        after = table_counts(cur, dataset.tables)
        baseline = {**before, **(refresh_baseline or {})}
        checks = [c.as_dict() for c in dataset.checks(cur, staged, baseline)]
    for c in checks:
        logger.info(f"[{'PASS' if c['passed'] else 'FAIL'}] {c['rule']} {c['detail']}")

    summary = {"before": before, "after": after}
    failed = [c for c in checks if not c["passed"]]
    counts = [f"{t}: {before[t]} -> {after[t]}" for t in dataset.tables]
    if failed:
        error = "check failed: " + "; ".join(c["rule"] for c in failed)
        _finish(job, "failed", summary=summary, checks=checks, error=error, step_state="failed")
        _email(f"{dataset.title} apply FAILED a check",
               [f"Applied by {job['requested_by']}; the data is written.", error, *counts, "",
                f"Restore from the maintainer page: apply job {job['id']}."])
    else:
        _finish(job, "succeeded", summary=summary, checks=checks, step_state="applied")
        _email(f"{dataset.title} applied", [f"Applied by {job['requested_by']}.", *counts])


def _run_restore(job):
    dataset = datasets.get(job["dataset"])
    apply_job_id = job["params"]["apply_job_id"]
    path = storage.job_dir(apply_job_id) / "backup.dump"
    with db_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT wrote_at FROM ingestion_jobs WHERE id = %s;", (apply_job_id,))
        undone = _later_applies(cur, dataset.tables, cur.fetchone()[0])
        cur.execute("SELECT refresh_id, dataset FROM ingestion_jobs WHERE id = ANY(%s);", (undone,))
        undone_steps = [r for r in cur.fetchall() if r[0] is not None]
    logger.info(f"Restoring {', '.join(dataset.tables)} from {path}")
    backup.restore(str(path), dataset.tables)
    with db_connection() as conn, conn.cursor() as cur:
        after = table_counts(cur, dataset.tables)
        # Applies after the restored one lost their rows too: their steps need applying again.
        for refresh_id, key in undone_steps:
            cur.execute("UPDATE ingestion_steps SET state = 'pending', updated_by = %s, updated_at = now() "
                        "WHERE refresh_id = %s AND dataset = %s AND state = 'applied';",
                        (job["requested_by"], refresh_id, key))
    if undone:
        logger.info(f"Steps of undone apply job(s) {undone} set back to pending")
    _finish(job, "succeeded", summary={"restored_from_apply": apply_job_id, "after": after, "undone_applies": undone},
            step_state="pending")
    _email(f"{dataset.title} restored", [f"Restored by {job['requested_by']} from apply job {apply_job_id}.",
                                         *[f"{t}: {n} rows" for t, n in after.items()]])


RUNNERS = {"backup": _run_backup, "preview": _run_preview, "apply": _run_apply, "restore": _run_restore}


def run_job(job_id: int) -> str:
    """Execute job `job_id`; return its final status."""
    with db_connection() as conn, conn.cursor() as cur:
        job = _job(cur, job_id)
        if job["status"] != "queued":
            raise RuntimeError(f"job {job_id} is {job['status']}, not queued")
        cur.execute("UPDATE ingestion_jobs SET status = 'running', started_at = now() WHERE id = %s AND status = 'queued' "
                    "RETURNING id;", (job_id,))
        if not cur.fetchone():
            raise RuntimeError(f"job {job_id} stopped being queued before it started")
    (storage.job_dir(job_id) / "worker.pid").write_text(str(os.getpid()))

    handler = logging.FileHandler(storage.job_log(job_id), encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    try:
        if job["dataset"] is not None and datasets.get(job["dataset"]) is None:
            raise LookupError(f"dataset {job['dataset']!r} is not registered")
        RUNNERS[job["kind"]](job)
    except Exception as e:
        logger.error(traceback.format_exc())
        _finish(job, "failed", error=f"{type(e).__name__}: {e}",
                step_state="failed" if job["kind"] in ("preview", "apply") else None)
        if job["kind"] in ("apply", "restore"):
            _email(f"{job['dataset']} {job['kind']} FAILED", [f"Requested by {job['requested_by']}.", f"{type(e).__name__}: {e}"])
    finally:
        root.removeHandler(handler)
        handler.close()
    with db_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT status FROM ingestion_jobs WHERE id = %s;", (job_id,))
        return cur.fetchone()[0]


def main() -> int:
    if len(sys.argv) != 2 or not sys.argv[1].isdigit():
        print("usage: python -m core.ingestion.worker <job_id>", file=sys.stderr)
        return 2
    from core.ingestion import load_datasets
    load_datasets()
    return 0 if run_job(int(sys.argv[1])) == "succeeded" else 1


if __name__ == "__main__":
    sys.exit(main())
