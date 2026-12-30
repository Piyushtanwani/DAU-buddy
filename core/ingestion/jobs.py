"""
Ingestion service: Refreshes, Uploads, jobs and the audit log.

The API and scripts/semester_refresh.py both call these functions; neither
writes ingestion tables directly. Queueing a job inserts its row and hands its
id to LAUNCHER, which starts `python -m core.ingestion.worker <job_id>`.
"""
import os
import subprocess
import sys
from typing import Any, BinaryIO, Callable, Dict, List, Optional

import psycopg2
import psycopg2.errors
import psycopg2.extras

from core.database import db_connection
from core.ingestion import datasets, storage

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class Refused(Exception):
    """The request breaks an ingestion rule; the message says which (HTTP 409)."""


class Busy(Refused):
    """Another job is queued or running."""


class NotFound(Exception):
    pass


# ── Launching ─────────────────────────────────────────────────────────────────
def spawn_worker(job_id: int) -> None:
    """Run the job in its own process, detached from the API's request.
    The worker logs to job.log itself; worker.out keeps anything printed
    before its logging starts, such as an import error."""
    log = open(storage.job_dir(job_id) / "worker.out", "ab")
    process = subprocess.Popen(
        [sys.executable, "-m", "core.ingestion.worker", str(job_id)],
        cwd=_REPO_ROOT, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    # Written at launch, so startup recovery never mistakes a starting worker for a dead one.
    (storage.job_dir(job_id) / "worker.pid").write_text(str(process.pid))


LAUNCHER: Callable[[int], None] = spawn_worker


# ── Audit ─────────────────────────────────────────────────────────────────────
def record_event(cur, actor: str, kind: str, refresh_id: Optional[int] = None,
                 job_id: Optional[int] = None, **detail) -> None:
    cur.execute(
        "INSERT INTO ingestion_events (actor, refresh_id, job_id, kind, detail) VALUES (%s, %s, %s, %s, %s);",
        (actor, refresh_id, job_id, kind, psycopg2.extras.Json(detail)),
    )


def list_events(refresh_id: Optional[int] = None, limit: int = 200) -> List[Dict[str, Any]]:
    sql = "SELECT id, at, actor, refresh_id, job_id, kind, detail FROM ingestion_events"
    params: list = []
    if refresh_id is not None:
        sql += " WHERE refresh_id = %s"
        params.append(refresh_id)
    sql += " ORDER BY at DESC, id DESC LIMIT %s;"
    params.append(limit)
    return _fetch(sql, params)


# ── Helpers ───────────────────────────────────────────────────────────────────
def _fetch(sql: str, params=()) -> List[Dict[str, Any]]:
    with db_connection() as conn, conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


def _one(sql: str, params=()) -> Dict[str, Any]:
    rows = _fetch(sql, params)
    if not rows:
        raise NotFound(sql.split("FROM", 1)[-1].split()[0] + f" {params}")
    return rows[0]


def _dataset(key: str) -> datasets.Dataset:
    dataset = datasets.get(key)
    if dataset is None:
        raise NotFound(f"dataset {key!r}")
    return dataset


def _insert_job(cur, *, kind: str, actor: str, refresh_id=None, dataset=None,
                preview_job_id=None, upload_ids=(), params=None) -> int:
    try:
        cur.execute("SAVEPOINT queue_job;")
        cur.execute(
            """INSERT INTO ingestion_jobs (kind, requested_by, refresh_id, dataset, preview_job_id, upload_ids, params)
               VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id;""",
            (kind, actor, refresh_id, dataset, preview_job_id, list(upload_ids), psycopg2.extras.Json(params or {})),
        )
        job_id = cur.fetchone()[0]
        cur.execute("RELEASE SAVEPOINT queue_job;")
    except psycopg2.errors.UniqueViolation:
        cur.execute("ROLLBACK TO SAVEPOINT queue_job;")
        cur.execute("SELECT id, kind, dataset FROM ingestion_jobs WHERE status IN ('queued', 'running');")
        active = cur.fetchone()
        raise Busy(f"job {active[0]} ({active[1]} {active[2] or ''}) is still running".replace("  ", " "))
    return job_id


def table_counts(cur, tables) -> Dict[str, int]:
    out = {}
    for table in tables:
        cur.execute(f"SELECT count(*) FROM {table};")
        out[table] = cur.fetchone()[0]
    return out


def _require_open(cur, refresh_id: int) -> None:
    """The Refresh is open and its backup and baseline are recorded."""
    cur.execute("SELECT status, backup_path IS NOT NULL AND baseline IS NOT NULL FROM ingestion_refreshes "
                "WHERE id = %s;", (refresh_id,))
    row = cur.fetchone()
    if not row:
        raise NotFound(f"refresh {refresh_id}")
    if row[0] != "open":
        raise Refused(f"refresh {refresh_id} is closed")
    if not row[1]:
        cur.execute("SELECT status FROM ingestion_jobs WHERE refresh_id = %s AND kind = 'backup' "
                    "ORDER BY id DESC LIMIT 1;", (refresh_id,))
        backup = cur.fetchone()
        if backup and backup[0] in ("queued", "running"):
            raise Refused(f"refresh {refresh_id} is still taking its backup")
        raise Refused(f"refresh {refresh_id} has no backup: retry the backup first")


def _lock_step(cur, refresh_id: int, dataset_key: str) -> str:
    """Lock a step row for this transaction, so a skip and a queued job on the
    same step never interleave; return its state."""
    cur.execute("SELECT state FROM ingestion_steps WHERE refresh_id = %s AND dataset = %s FOR UPDATE;",
                (refresh_id, dataset_key))
    row = cur.fetchone()
    if not row:
        raise NotFound(f"step {dataset_key} of refresh {refresh_id}")
    return row[0]


def _active_job(cur, refresh_id: int, dataset_key: Optional[str] = None) -> Optional[int]:
    sql = "SELECT id FROM ingestion_jobs WHERE refresh_id = %s AND status IN ('queued', 'running')"
    params = [refresh_id]
    if dataset_key is not None:
        sql += " AND dataset = %s"
        params.append(dataset_key)
    cur.execute(sql + " LIMIT 1;", params)
    row = cur.fetchone()
    return row[0] if row else None


# ── Refreshes ─────────────────────────────────────────────────────────────────
def open_refresh(name: str, actor: str) -> Dict[str, int]:
    """Open a Refresh: one step row per registered Dataset, and a backup job that
    records the backup and the baseline row counts."""
    name = (name or "").strip()
    if not name:
        raise Refused("a refresh needs a name, e.g. 'Winter 2026-27'")
    with db_connection() as conn, conn.cursor() as cur:
        try:
            cur.execute("SAVEPOINT open_refresh;")
            cur.execute("INSERT INTO ingestion_refreshes (name, opened_by) VALUES (%s, %s) RETURNING id;", (name, actor))
            refresh_id = cur.fetchone()[0]
            cur.execute("RELEASE SAVEPOINT open_refresh;")
        except psycopg2.errors.UniqueViolation as e:
            cur.execute("ROLLBACK TO SAVEPOINT open_refresh;")
            if e.diag.constraint_name == "idx_ingestion_refreshes_one_open":
                cur.execute("SELECT id FROM ingestion_refreshes WHERE status = 'open';")
                raise Refused(f"refresh {cur.fetchone()[0]} is still open: close it first")
            raise Refused(f"a refresh named {name!r} already exists")
        for dataset in datasets.REGISTRY.values():
            cur.execute(
                "INSERT INTO ingestion_steps (refresh_id, step, dataset) VALUES (%s, %s, %s);",
                (refresh_id, dataset.step, dataset.key),
            )
        job_id = _insert_job(cur, kind="backup", actor=actor, refresh_id=refresh_id)
        record_event(cur, actor, "refresh_opened", refresh_id, job_id, name=name)
    LAUNCHER(job_id)
    return {"refresh_id": refresh_id, "job_id": job_id}


def retry_backup(refresh_id: int, actor: str) -> int:
    """Queue the backup again for an open Refresh whose backup failed."""
    with db_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT status, backup_path IS NOT NULL AND baseline IS NOT NULL FROM ingestion_refreshes "
                    "WHERE id = %s FOR UPDATE;", (refresh_id,))
        row = cur.fetchone()
        if not row:
            raise NotFound(f"refresh {refresh_id}")
        if row[0] != "open":
            raise Refused(f"refresh {refresh_id} is closed")
        if row[1]:
            raise Refused(f"refresh {refresh_id} already has its backup")
        job_id = _insert_job(cur, kind="backup", actor=actor, refresh_id=refresh_id)
        record_event(cur, actor, "backup_retried", refresh_id, job_id)
    LAUNCHER(job_id)
    return job_id


def list_refreshes() -> List[Dict[str, Any]]:
    return _fetch(
        "SELECT id, name, status, opened_by, opened_at, closed_by, closed_at FROM ingestion_refreshes ORDER BY opened_at DESC;"
    )


def get_refresh(refresh_id: int) -> Dict[str, Any]:
    refresh = _one(
        "SELECT id, name, status, backup_path IS NOT NULL AS backed_up, baseline, opened_by, opened_at, "
        "closed_by, closed_at FROM ingestion_refreshes WHERE id = %s;", (refresh_id,))
    refresh["steps"] = _fetch(
        "SELECT step, dataset, state, last_job_id, skip_reason, updated_by, updated_at FROM ingestion_steps "
        "WHERE refresh_id = %s ORDER BY step, dataset;", (refresh_id,))
    for step in refresh["steps"]:
        dataset = datasets.get(step["dataset"])
        step["title"] = dataset.title if dataset else step["dataset"]
    backup = _fetch("SELECT id FROM ingestion_jobs WHERE refresh_id = %s AND kind = 'backup' ORDER BY id DESC LIMIT 1;",
                    (refresh_id,))
    refresh["backup_job_id"] = backup[0]["id"] if backup else None
    return refresh


def skip_step(refresh_id: int, dataset_key: str, reason: str, actor: str) -> None:
    reason = (reason or "").strip()
    if not reason:
        raise Refused("skipping a step needs a reason")
    with db_connection() as conn, conn.cursor() as cur:
        _require_open(cur, refresh_id)
        if _lock_step(cur, refresh_id, dataset_key) in ("applied", "skipped"):
            raise Refused(f"{dataset_key} is not a pending step of refresh {refresh_id}")
        active = _active_job(cur, refresh_id, dataset_key)
        if active:
            raise Refused(f"job {active} is still running for {dataset_key}: wait for it to finish")
        cur.execute(
            "UPDATE ingestion_steps SET state = 'skipped', skip_reason = %s, updated_by = %s, updated_at = now() "
            "WHERE refresh_id = %s AND dataset = %s;",
            (reason, actor, refresh_id, dataset_key))
        record_event(cur, actor, "step_skipped", refresh_id, dataset=dataset_key, reason=reason)


def close_refresh(refresh_id: int, actor: str) -> Dict[str, Any]:
    """Close a Refresh once every step is applied or skipped; return before/after counts."""
    with db_connection() as conn, conn.cursor() as cur:
        _require_open(cur, refresh_id)
        cur.execute("SELECT id FROM ingestion_refreshes WHERE id = %s FOR UPDATE;", (refresh_id,))
        active = _active_job(cur, refresh_id)
        if active:
            raise Refused(f"job {active} is still running: wait for it to finish")
        cur.execute("SELECT dataset, state FROM ingestion_steps WHERE refresh_id = %s "
                    "AND state NOT IN ('applied', 'skipped') ORDER BY step;", (refresh_id,))
        pending = cur.fetchall()
        if pending:
            raise Refused("steps still open: " + ", ".join(f"{d} ({s})" for d, s in pending))
        cur.execute("SELECT name, baseline FROM ingestion_refreshes WHERE id = %s;", (refresh_id,))
        name, baseline = cur.fetchone()
        baseline = baseline or {}
        after = table_counts(cur, baseline.keys())
        summary = {t: {"before": baseline[t], "after": after[t]} for t in baseline}
        cur.execute("UPDATE ingestion_refreshes SET status = 'closed', closed_by = %s, closed_at = now() WHERE id = %s;",
                    (actor, refresh_id))
        record_event(cur, actor, "refresh_closed", refresh_id, counts=summary)
    from core.email_service import send_ingestion_email
    send_ingestion_email(f"refresh {name!r} closed", [f"Closed by {actor}.", ""] +
                         [f"{t}: {c['before']} -> {c['after']}" for t, c in summary.items()])
    return summary


# ── Uploads ───────────────────────────────────────────────────────────────────
def register_upload(dataset_key: str, upload_name: str, source: BinaryIO, original_name: str, actor: str) -> int:
    dataset = _dataset(dataset_key)
    spec = next((u for u in dataset.uploads if u.name == upload_name), None)
    if spec is None:
        raise Refused(f"{dataset_key} takes no upload named {upload_name!r}")
    ext = os.path.splitext(original_name or "")[1].lower()
    if ext not in [e.lower() for e in spec.extensions]:
        raise Refused(f"{spec.label} must be one of {', '.join(spec.extensions)}, got {ext or 'no extension'}")
    try:
        tmp, sha, size = storage.stream_to_temp(source, spec.max_bytes)
    except storage.TooLarge as e:
        raise Refused(f"{spec.label}: {e}")
    with db_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO ingestion_uploads (dataset, upload_name, original_name, path, sha256, size_bytes, uploaded_by)
               VALUES (%s, %s, %s, '', %s, %s, %s) RETURNING id;""",
            (dataset_key, upload_name, storage.safe_name(original_name), sha, size, actor))
        upload_id = cur.fetchone()[0]
        path = storage.place_upload(tmp, upload_id, original_name)
        cur.execute("UPDATE ingestion_uploads SET path = %s WHERE id = %s;", (path, upload_id))
        record_event(cur, actor, "upload", dataset=dataset_key, upload_id=upload_id,
                     upload_name=upload_name, original_name=storage.safe_name(original_name), sha256=sha, size_bytes=size)
    return upload_id


def list_uploads(dataset_key: str) -> List[Dict[str, Any]]:
    return _fetch("SELECT id, upload_name, original_name, sha256, size_bytes, uploaded_by, uploaded_at "
                  "FROM ingestion_uploads WHERE dataset = %s ORDER BY uploaded_at DESC, id DESC;", (dataset_key,))


def _resolve_uploads(cur, dataset: datasets.Dataset, upload_ids: Optional[List[int]]) -> List[int]:
    """The chosen Uploads, plus each required spec's newest Upload when none was chosen."""
    chosen: Dict[str, int] = {}
    if upload_ids:
        cur.execute("SELECT id, dataset, upload_name FROM ingestion_uploads WHERE id = ANY(%s);", (list(upload_ids),))
        for upload_id, key, name in cur.fetchall():
            if key != dataset.key:
                raise Refused(f"upload {upload_id} belongs to {key}, not {dataset.key}")
            chosen[name] = upload_id
    for spec in dataset.uploads:
        if spec.name in chosen or spec.optional:
            continue
        cur.execute("SELECT id FROM ingestion_uploads WHERE dataset = %s AND upload_name = %s "
                    "ORDER BY uploaded_at DESC, id DESC LIMIT 1;", (dataset.key, spec.name))
        row = cur.fetchone()
        if not row:
            raise Refused(f"{dataset.title} needs an upload: {spec.label}")
        chosen[spec.name] = row[0]
    return [chosen[s.name] for s in dataset.uploads if s.name in chosen]


# ── Jobs ──────────────────────────────────────────────────────────────────────
def queue_preview(dataset_key: str, actor: str, refresh_id: Optional[int] = None,
                  upload_ids: Optional[List[int]] = None) -> int:
    dataset = _dataset(dataset_key)
    with db_connection() as conn, conn.cursor() as cur:
        if refresh_id is not None:
            _require_open(cur, refresh_id)
            if _lock_step(cur, refresh_id, dataset_key) == "skipped":
                raise Refused(f"{dataset_key} was skipped in refresh {refresh_id}")
            for required in dataset.requires:
                cur.execute("SELECT state FROM ingestion_steps WHERE refresh_id = %s AND dataset = %s;",
                            (refresh_id, required))
                row = cur.fetchone()
                if not row or row[0] != "applied":
                    raise Refused(f"{dataset.title} needs {required} applied first in this refresh")
        uploads = _resolve_uploads(cur, dataset, upload_ids)
        job_id = _insert_job(cur, kind="preview", actor=actor, refresh_id=refresh_id,
                             dataset=dataset_key, upload_ids=uploads)
        record_event(cur, actor, "preview_queued", refresh_id, job_id, dataset=dataset_key, upload_ids=uploads)
    LAUNCHER(job_id)
    return job_id


def _later_applies(cur, tables, since) -> List[int]:
    """Applies whose rows went live in any of `tables` after `since`, whatever
    their checks said: a failed check leaves the written rows in place."""
    keys = [d.key for d in datasets.REGISTRY.values() if set(d.tables) & set(tables)]
    cur.execute("SELECT id FROM ingestion_jobs WHERE kind = 'apply' AND wrote_at IS NOT NULL "
                "AND dataset = ANY(%s) AND wrote_at > %s ORDER BY id;", (keys, since))
    return [r[0] for r in cur.fetchall()]


def queue_apply(preview_job_id: int, actor: str) -> int:
    with db_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT kind, status, dataset, refresh_id, finished_at, staged_sha256 FROM ingestion_jobs WHERE id = %s;",
                    (preview_job_id,))
        row = cur.fetchone()
        if not row or row[0] != "preview":
            raise NotFound(f"preview job {preview_job_id}")
        kind, status, dataset_key, refresh_id, finished_at, staged_sha = row
        if status != "succeeded" or not staged_sha:
            raise Refused(f"preview {preview_job_id} is {status}: only a succeeded preview can be applied")
        cur.execute("SELECT id FROM ingestion_jobs WHERE preview_job_id = %s AND kind = 'apply' "
                    "AND (status IN ('queued', 'running', 'succeeded') OR wrote_at IS NOT NULL);", (preview_job_id,))
        done = cur.fetchone()
        if done:
            raise Refused(f"preview {preview_job_id} was already applied by job {done[0]}")
        if refresh_id is not None:
            _require_open(cur, refresh_id)
            if _lock_step(cur, refresh_id, dataset_key) == "skipped":
                raise Refused(f"{dataset_key} was skipped in refresh {refresh_id}")
        dataset = _dataset(dataset_key)
        later = _later_applies(cur, dataset.tables, finished_at)
        if later:
            raise Refused(f"apply job(s) {later} changed {', '.join(dataset.tables)} after this preview: preview again")
        job_id = _insert_job(cur, kind="apply", actor=actor, refresh_id=refresh_id, dataset=dataset_key,
                             preview_job_id=preview_job_id)
        record_event(cur, actor, "apply_queued", refresh_id, job_id, dataset=dataset_key, preview_job_id=preview_job_id)
    LAUNCHER(job_id)
    return job_id


def reject_preview(preview_job_id: int, actor: str) -> None:
    with db_connection() as conn, conn.cursor() as cur:
        cur.execute("UPDATE ingestion_jobs SET status = 'rejected' WHERE id = %s AND kind = 'preview' "
                    "AND status = 'succeeded' RETURNING refresh_id, dataset;", (preview_job_id,))
        row = cur.fetchone()
        if not row:
            raise Refused(f"preview {preview_job_id} is not awaiting a decision")
        refresh_id, dataset_key = row
        if refresh_id is not None:
            cur.execute("UPDATE ingestion_steps SET state = 'pending', updated_by = %s, updated_at = now() "
                        "WHERE refresh_id = %s AND dataset = %s AND last_job_id = %s;",
                        (actor, refresh_id, dataset_key, preview_job_id))
        record_event(cur, actor, "preview_rejected", refresh_id, preview_job_id, dataset=dataset_key)


def restore_preview(apply_job_id: int) -> Dict[str, Any]:
    """What a Restore of this Apply would undo: its tables, and later Applies whose rows it removes."""
    job = _one("SELECT kind, status, dataset, finished_at, wrote_at FROM ingestion_jobs WHERE id = %s;", (apply_job_id,))
    if job["kind"] != "apply" or job["finished_at"] is None:
        raise Refused(f"job {apply_job_id} is not a finished apply")
    if job["wrote_at"] is None:
        raise Refused(f"apply {apply_job_id} wrote nothing: there is nothing to restore")
    dataset = _dataset(job["dataset"])
    with db_connection() as conn, conn.cursor() as cur:
        later = _later_applies(cur, dataset.tables, job["wrote_at"])
    return {"tables": list(dataset.tables), "later_applies": later}


def queue_restore(apply_job_id: int, actor: str) -> int:
    plan = restore_preview(apply_job_id)
    if not (storage.root() / "jobs" / str(apply_job_id) / "backup.dump").exists():
        raise Refused(f"apply {apply_job_id} has no backup to restore from")
    job = _one("SELECT refresh_id, dataset FROM ingestion_jobs WHERE id = %s;", (apply_job_id,))
    with db_connection() as conn, conn.cursor() as cur:
        job_id = _insert_job(cur, kind="restore", actor=actor, refresh_id=job["refresh_id"], dataset=job["dataset"],
                             params={"apply_job_id": apply_job_id})
        record_event(cur, actor, "restore_queued", job["refresh_id"], job_id, dataset=job["dataset"],
                     apply_job_id=apply_job_id, **plan)
    LAUNCHER(job_id)
    return job_id


def get_job(job_id: int) -> Dict[str, Any]:
    return _one("SELECT id, refresh_id, dataset, kind, status, preview_job_id, upload_ids, params, summary, checks, "
                "error, requested_by, created_at, started_at, finished_at, wrote_at FROM ingestion_jobs WHERE id = %s;", (job_id,))


def list_jobs(dataset_key: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    sql = ("SELECT id, refresh_id, dataset, kind, status, preview_job_id, error, requested_by, created_at, finished_at "
           "FROM ingestion_jobs")
    params: list = []
    if dataset_key:
        sql += " WHERE dataset = %s"
        params.append(dataset_key)
    return _fetch(sql + " ORDER BY id DESC LIMIT %s;", params + [limit])


def _worker_alive(job_id: int) -> bool:
    pid_file = storage.root() / "jobs" / str(job_id) / "worker.pid"
    try:
        os.kill(int(pid_file.read_text().strip()), 0)
    except (OSError, ValueError):
        return False
    return True


def mark_interrupted() -> int:
    """Fail jobs left queued or running whose worker process is gone. Called at API
    startup; a worker that outlived an API restart keeps its job."""
    with db_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, refresh_id, dataset, kind, wrote_at IS NOT NULL FROM ingestion_jobs "
                    "WHERE status IN ('queued', 'running');")
        dead = [row for row in cur.fetchall() if not _worker_alive(row[0])]
        for job_id, refresh_id, dataset_key, kind, wrote in dead:
            error = ("interrupted after its rows went live: restore it, or preview again" if wrote
                     else "interrupted")
            cur.execute("UPDATE ingestion_jobs SET status = 'failed', error = %s, finished_at = now() "
                        "WHERE id = %s;", (error, job_id))
            if refresh_id is not None and kind in ("preview", "apply"):
                cur.execute("UPDATE ingestion_steps SET state = 'failed', last_job_id = %s, updated_by = 'system', "
                            "updated_at = now() WHERE refresh_id = %s AND dataset = %s;",
                            (job_id, refresh_id, dataset_key))
            record_event(cur, "system", "job_interrupted", refresh_id, job_id, dataset=dataset_key, wrote=wrote)
    return len(dead)
