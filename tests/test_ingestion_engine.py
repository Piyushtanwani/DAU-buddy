"""
Test the Admin Data Ingestion Engine
====================================
Preview → Apply → checks → Restore, Refreshes, the one-job lock and the
Maintainer gate, against a live PostgreSQL (docs/admin-ingestion.md).

Fake Datasets write two throwaway tables, ingestion_test_items and
ingestion_test_dep, created and dropped here. Jobs run in-process so each test
sees their final state. Every ingestion row the tests create is deleted after
each test. Skipped when no database with the ingestion tables is reachable
(scripts/migrate_add_ingestion.sql).

Run with:
    python -m pytest tests/test_ingestion_engine.py -v
"""
import csv
import io
import os
import shutil
from unittest.mock import patch

import pytest

from core.ingestion import datasets, jobs, storage, worker
from core.ingestion.datasets import Check, Dataset, Staged, UploadSpec

ACTOR = "ingestion-test@dau.ac.in"
ITEMS = "ingestion_test_items"
DEP = "ingestion_test_dep"


def _probe():
    if not shutil.which("pg_dump"):
        return "pg_dump not on PATH"
    try:
        from core.database import db_connection
        with db_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass('ingestion_jobs');")
            if cur.fetchone()[0] is None:
                return "ingestion tables absent: run scripts/migrate_add_ingestion.sql"
    except Exception as e:
        return f"no database reachable ({type(e).__name__})"
    return None


SKIP_REASON = _probe()
pytestmark = pytest.mark.skipif(SKIP_REASON is not None, reason=str(SKIP_REASON))


class FakeItems(Dataset):
    key = "test_items"
    title = "Test items"
    step = 1
    tables = (ITEMS,)
    uploads = (UploadSpec("items", "Items CSV", (".csv",)),)
    min_rows = 1

    def parse(self, inputs):
        with open(inputs["items"], newline="", encoding="utf-8") as f:
            rows = [[int(r["id"]), r["name"]] for r in csv.DictReader(f)]
        return Staged(columns={ITEMS: ["id", "name"]}, rows={ITEMS: rows},
                      warnings=["row 2 has a short name"] if any(len(r[1]) < 2 for r in rows) else [])

    def checks(self, cur, staged, baseline):
        cur.execute(f"SELECT count(*) FROM {ITEMS};")
        n = cur.fetchone()[0]
        return [Check(f"{ITEMS} holds at least {self.min_rows} rows", n >= self.min_rows, f"{n} rows")]


class FakeDependent(Dataset):
    key = "test_dependent"
    title = "Test dependent"
    step = 2
    tables = (DEP,)
    requires = ("test_items",)

    def parse(self, inputs):
        return Staged(columns={DEP: ["id"]}, rows={DEP: [[1], [2]]})


@pytest.fixture
def engine(tmp_path, monkeypatch):
    from core.database import db_connection
    with db_connection() as conn, conn.cursor() as cur:
        cur.execute(f"DROP TABLE IF EXISTS {ITEMS}, {DEP};")
        cur.execute(f"CREATE TABLE {ITEMS} (id INTEGER PRIMARY KEY, name TEXT NOT NULL);")
        cur.execute(f"CREATE TABLE {DEP} (id INTEGER PRIMARY KEY);")
        cur.execute(f"INSERT INTO {ITEMS} VALUES (1, 'old one'), (2, 'old two');")
        cur.execute("SELECT count(*) FROM ingestion_jobs WHERE status IN ('queued', 'running');")
        if cur.fetchone()[0]:
            pytest.skip("another ingestion job is active on this database")
        cur.execute("SELECT count(*) FROM ingestion_refreshes WHERE status = 'open';")
        if cur.fetchone()[0]:
            pytest.skip("a refresh is open on this database")

    saved = dict(datasets.REGISTRY)
    datasets.REGISTRY.clear()
    datasets.register(FakeItems)
    datasets.register(FakeDependent)
    monkeypatch.setenv("INGESTION_DIR", str(tmp_path / "ingestion"))
    monkeypatch.setattr(jobs, "LAUNCHER", worker.run_job)
    emails = []
    with patch("core.email_service.send_ingestion_email", lambda subject, lines: emails.append(subject)):
        yield emails
    datasets.REGISTRY.clear()
    datasets.REGISTRY.update(saved)

    with db_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT id FROM ingestion_refreshes WHERE opened_by = %s;", (ACTOR,))
        refresh_ids = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT id FROM ingestion_jobs WHERE requested_by = %s OR refresh_id = ANY(%s);", (ACTOR, refresh_ids))
        job_ids = [r[0] for r in cur.fetchall()]
        cur.execute("DELETE FROM ingestion_events WHERE actor = %s OR job_id = ANY(%s) OR refresh_id = ANY(%s);",
                    (ACTOR, job_ids, refresh_ids))
        cur.execute("DELETE FROM ingestion_steps WHERE refresh_id = ANY(%s);", (refresh_ids,))
        cur.execute("UPDATE ingestion_jobs SET preview_job_id = NULL WHERE id = ANY(%s);", (job_ids,))
        cur.execute("DELETE FROM ingestion_jobs WHERE id = ANY(%s);", (job_ids,))
        cur.execute("DELETE FROM ingestion_uploads WHERE uploaded_by = %s;", (ACTOR,))
        cur.execute("DELETE FROM ingestion_refreshes WHERE id = ANY(%s);", (refresh_ids,))
        cur.execute(f"DROP TABLE IF EXISTS {ITEMS}, {DEP};")


def _upload(rows):
    body = "id,name\n" + "".join(f"{i},{n}\n" for i, n in rows)
    return jobs.register_upload("test_items", "items", io.BytesIO(body.encode()), "items.csv", ACTOR)


def _items():
    from core.database import db_connection
    with db_connection() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT id, name FROM {ITEMS} ORDER BY id;")
        return [tuple(r) for r in cur.fetchall()]


# ── Preview → Apply ───────────────────────────────────────────────────────────
class TestPreviewApply:

    def test_preview_stages_rows_and_leaves_live_tables_alone(self, engine):
        _upload([(10, "new ten"), (11, "new eleven")])
        job = jobs.get_job(jobs.queue_preview("test_items", ACTOR))
        assert job["status"] == "succeeded"
        assert job["summary"][ITEMS] == {"live": 2, "staged": 2}
        assert _items() == [(1, "old one"), (2, "old two")]

    def test_apply_writes_exactly_the_previewed_rows(self, engine):
        _upload([(10, "new ten"), (11, "new eleven")])
        preview_id = jobs.queue_preview("test_items", ACTOR)
        _upload([(99, "a later upload the preview never saw")])
        apply = jobs.get_job(jobs.queue_apply(preview_id, ACTOR))
        assert apply["status"] == "succeeded", apply["error"]
        assert _items() == [(10, "new ten"), (11, "new eleven")]
        assert apply["summary"] == {"before": {ITEMS: 2}, "after": {ITEMS: 2}}
        assert all(c["passed"] for c in apply["checks"])
        assert engine == ["Test items applied"]

    def test_preview_uses_the_newest_upload_unless_one_is_chosen(self, engine):
        first = _upload([(10, "first")])
        _upload([(20, "second")])
        newest = jobs.get_job(jobs.queue_preview("test_items", ACTOR))
        chosen = jobs.get_job(jobs.queue_preview("test_items", ACTOR, upload_ids=[first]))
        assert newest["upload_ids"] != chosen["upload_ids"] == [first]

    def test_tampered_staged_rows_are_refused(self, engine):
        _upload([(10, "new ten")])
        preview_id = jobs.queue_preview("test_items", ACTOR)
        path = storage.job_dir(preview_id) / "staged.jsonl.gz"
        path.write_bytes(path.read_bytes() + b"\x00")
        apply = jobs.get_job(jobs.queue_apply(preview_id, ACTOR))
        assert apply["status"] == "failed"
        assert "StagedMismatch" in apply["error"]
        assert _items() == [(1, "old one"), (2, "old two")]

    def test_a_preview_applies_once(self, engine):
        _upload([(10, "new ten")])
        preview_id = jobs.queue_preview("test_items", ACTOR)
        jobs.queue_apply(preview_id, ACTOR)
        with pytest.raises(jobs.Refused, match="already applied"):
            jobs.queue_apply(preview_id, ACTOR)

    def test_apply_is_refused_after_a_later_apply_on_the_same_tables(self, engine):
        _upload([(10, "ten")])
        stale = jobs.queue_preview("test_items", ACTOR)
        fresh = jobs.queue_preview("test_items", ACTOR)
        jobs.queue_apply(fresh, ACTOR)
        with pytest.raises(jobs.Refused, match="preview again"):
            jobs.queue_apply(stale, ACTOR)

    def test_rejected_preview_cannot_be_applied(self, engine):
        _upload([(10, "ten")])
        preview_id = jobs.queue_preview("test_items", ACTOR)
        jobs.reject_preview(preview_id, ACTOR)
        with pytest.raises(jobs.Refused, match="rejected"):
            jobs.queue_apply(preview_id, ACTOR)

    def test_preview_without_an_upload_is_refused(self, engine):
        with pytest.raises(jobs.Refused, match="needs an upload: Items CSV"):
            jobs.queue_preview("test_items", ACTOR)

    def test_preview_warnings_reach_the_summary(self, engine):
        _upload([(10, "x")])
        job = jobs.get_job(jobs.queue_preview("test_items", ACTOR))
        assert job["summary"]["warnings"] == ["row 2 has a short name"]


# ── Checks and Restore ────────────────────────────────────────────────────────
class TestChecksAndRestore:

    def test_failed_check_fails_the_apply_and_restore_puts_rows_back(self, engine, monkeypatch):
        monkeypatch.setattr(FakeItems, "min_rows", 5)
        _upload([(10, "new ten")])
        apply = jobs.get_job(jobs.queue_apply(jobs.queue_preview("test_items", ACTOR), ACTOR))
        assert apply["status"] == "failed"
        assert apply["error"].startswith("check failed")
        assert _items() == [(10, "new ten")]
        assert engine == ["Test items apply FAILED a check"]

        assert jobs.restore_preview(apply["id"]) == {"tables": [ITEMS], "later_applies": []}
        restore = jobs.get_job(jobs.queue_restore(apply["id"], ACTOR))
        assert restore["status"] == "succeeded", restore["error"]
        assert _items() == [(1, "old one"), (2, "old two")]

    def test_restore_names_later_applies_it_would_undo(self, engine):
        _upload([(10, "ten")])
        first = jobs.queue_apply(jobs.queue_preview("test_items", ACTOR), ACTOR)
        _upload([(20, "twenty")])
        second = jobs.queue_apply(jobs.queue_preview("test_items", ACTOR), ACTOR)
        assert jobs.restore_preview(first)["later_applies"] == [second]

    def test_unparseable_upload_fails_the_preview(self, engine):
        jobs.register_upload("test_items", "items", io.BytesIO(b"id,name\nnot-a-number,x\n"), "bad.csv", ACTOR)
        job = jobs.get_job(jobs.queue_preview("test_items", ACTOR))
        assert job["status"] == "failed"
        assert "ValueError" in job["error"]
        assert "ValueError" in storage.read_log(job["id"])[0]


# ── Uploads ───────────────────────────────────────────────────────────────────
class TestUploads:

    def test_wrong_extension_is_refused(self, engine):
        with pytest.raises(jobs.Refused, match="must be one of .csv"):
            jobs.register_upload("test_items", "items", io.BytesIO(b"x"), "items.xlsx", ACTOR)

    def test_oversized_upload_is_refused_and_leaves_no_file(self, engine, monkeypatch):
        monkeypatch.setattr(FakeItems, "uploads", (UploadSpec("items", "Items CSV", (".csv",), max_bytes=10),))
        with pytest.raises(jobs.Refused, match="exceeds"):
            jobs.register_upload("test_items", "items", io.BytesIO(b"x" * 11), "items.csv", ACTOR)
        assert os.listdir(storage.root() / "tmp") == []

    def test_optional_upload_is_read_only_when_chosen(self, engine, monkeypatch):
        monkeypatch.setattr(FakeItems, "uploads", (UploadSpec("items", "Items CSV", (".csv",), optional=True),))
        monkeypatch.setattr(FakeItems, "parse", lambda self, inputs: Staged(
            columns={ITEMS: ["id", "name"]}, rows={ITEMS: [[1, "from upload" if inputs else "fetched"]]}))
        upload_id = _upload([(10, "ten")])
        unchosen = jobs.get_job(jobs.queue_preview("test_items", ACTOR))
        chosen = jobs.get_job(jobs.queue_preview("test_items", ACTOR, upload_ids=[upload_id]))
        assert (unchosen["upload_ids"], chosen["upload_ids"]) == ([], [upload_id])

    def test_upload_path_ignores_directories_in_the_name(self, engine):
        upload_id = jobs.register_upload("test_items", "items", io.BytesIO(b"id,name\n"), "../../etc/passwd.csv", ACTOR)
        files = os.listdir(storage.root() / "uploads" / str(upload_id))
        assert files == ["passwd.csv"]


# ── Refreshes ─────────────────────────────────────────────────────────────────
class TestRefreshes:

    def test_open_backs_up_records_baseline_and_creates_steps(self, engine):
        opened = jobs.open_refresh("Test refresh", ACTOR)
        refresh = jobs.get_refresh(opened["refresh_id"])
        assert jobs.get_job(opened["job_id"])["status"] == "succeeded"
        assert refresh["backed_up"] is True
        assert refresh["backup_job_id"] == opened["job_id"]
        assert refresh["baseline"] == {DEP: 0, ITEMS: 2}
        assert [(s["dataset"], s["state"]) for s in refresh["steps"]] == [
            ("test_items", "pending"), ("test_dependent", "pending")]

    def test_only_one_refresh_is_open(self, engine):
        jobs.open_refresh("Test refresh", ACTOR)
        with pytest.raises(jobs.Refused, match="still open"):
            jobs.open_refresh("Test refresh 2", ACTOR)

    def test_required_dataset_must_be_applied_first(self, engine):
        refresh_id = jobs.open_refresh("Test refresh", ACTOR)["refresh_id"]
        with pytest.raises(jobs.Refused, match="needs test_items applied first"):
            jobs.queue_preview("test_dependent", ACTOR, refresh_id)
        _upload([(10, "ten")])
        jobs.queue_apply(jobs.queue_preview("test_items", ACTOR, refresh_id), ACTOR)
        assert jobs.get_job(jobs.queue_preview("test_dependent", ACTOR, refresh_id))["status"] == "succeeded"

    def test_steps_track_preview_apply_and_skip_then_close(self, engine):
        refresh_id = jobs.open_refresh("Test refresh", ACTOR)["refresh_id"]
        _upload([(10, "ten")])
        preview_id = jobs.queue_preview("test_items", ACTOR, refresh_id)
        assert jobs.get_refresh(refresh_id)["steps"][0]["state"] == "previewed"
        with pytest.raises(jobs.Refused, match="steps still open"):
            jobs.close_refresh(refresh_id, ACTOR)
        jobs.queue_apply(preview_id, ACTOR)
        with pytest.raises(jobs.Refused, match="needs a reason"):
            jobs.skip_step(refresh_id, "test_dependent", " ", ACTOR)
        jobs.skip_step(refresh_id, "test_dependent", "source not ready", ACTOR)
        steps = {s["dataset"]: s for s in jobs.get_refresh(refresh_id)["steps"]}
        assert steps["test_items"]["state"] == "applied"
        assert (steps["test_dependent"]["state"], steps["test_dependent"]["skip_reason"]) == ("skipped", "source not ready")

        counts = jobs.close_refresh(refresh_id, ACTOR)
        assert counts[ITEMS] == {"before": 2, "after": 1}
        assert jobs.get_refresh(refresh_id)["status"] == "closed"
        kinds = [e["kind"] for e in jobs.list_events(refresh_id)]
        assert kinds[0] == "refresh_closed" and "step_skipped" in kinds and "apply_succeeded" in kinds

    def test_closed_refresh_refuses_work(self, engine):
        refresh_id = jobs.open_refresh("Test refresh", ACTOR)["refresh_id"]
        jobs.skip_step(refresh_id, "test_items", "n/a", ACTOR)
        jobs.skip_step(refresh_id, "test_dependent", "n/a", ACTOR)
        jobs.close_refresh(refresh_id, ACTOR)
        with pytest.raises(jobs.Refused, match="closed"):
            jobs.skip_step(refresh_id, "test_items", "again", ACTOR)


# ── The one-job lock and interrupted jobs ─────────────────────────────────────
class TestJobLock:

    def test_second_job_while_one_is_active_is_busy(self, engine, monkeypatch):
        monkeypatch.setattr(jobs, "LAUNCHER", lambda job_id: None)   # leave the first job queued
        _upload([(10, "ten")])
        first = jobs.queue_preview("test_items", ACTOR)
        with pytest.raises(jobs.Busy, match=f"job {first}"):
            jobs.queue_preview("test_items", ACTOR)
        assert jobs.mark_interrupted() >= 1
        job = jobs.get_job(first)
        assert (job["status"], job["error"]) == ("failed", "interrupted")
        jobs.queue_preview("test_items", ACTOR)   # the lock is free again

    def test_job_log_holds_only_its_own_thread(self, engine):
        import logging
        import threading
        _upload([(10, "ten")])
        noise = threading.Event()

        def chat_request():
            while not noise.is_set():
                logging.getLogger("api.routes.chat").warning("chat request noise")
        thread = threading.Thread(target=chat_request)
        thread.start()
        try:
            job_id = jobs.queue_preview("test_items", ACTOR)
        finally:
            noise.set()
            thread.join()
        log = storage.read_log(job_id)[0]
        assert "Staged 1 rows" in log and "chat request noise" not in log

    def test_the_api_runs_jobs_on_a_thread(self, engine, monkeypatch):
        import threading
        started = []
        monkeypatch.setattr(threading.Thread, "start", lambda self: started.append(self.name))
        monkeypatch.setattr(jobs, "LAUNCHER", jobs.start_thread)
        _upload([(10, "ten")])
        job_id = jobs.queue_preview("test_items", ACTOR)
        assert started == [f"ingestion-job-{job_id}"]
        jobs.mark_interrupted()


# ── The Maintainer gate ───────────────────────────────────────────────────────
class TestApiGate:

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient
        from api.main import create_app
        return TestClient(create_app())

    def test_missing_credential_is_401(self, client):
        assert client.get("/api/admin/ingestion/refreshes").status_code == 401

    def test_non_maintainer_is_403(self, client):
        with patch("api.routes.ingestion.verify_google_token", return_value="someone@dau.ac.in"), \
             patch("core.config.get_feedback_recipient_emails", return_value=[ACTOR]):
            r = client.get("/api/admin/ingestion/refreshes", headers={"Authorization": "Bearer x"})
        assert r.status_code == 403

    def test_maintainer_reaches_the_api_and_refusals_are_409(self, client, engine):
        with patch("api.routes.ingestion.verify_google_token", return_value=ACTOR), \
             patch("core.config.get_feedback_recipient_emails", return_value=[ACTOR]):
            h = {"Authorization": "Bearer x"}
            assert client.get("/api/admin/ingestion/datasets", headers=h).json()[0]["key"] == "test_items"
            r = client.post("/api/admin/ingestion/uploads", headers=h,
                            data={"dataset": "test_items", "upload_name": "items"},
                            files={"file": ("items.csv", b"id,name\n10,ten\n", "text/csv")})
            assert r.status_code == 200, r.text
            job_id = client.post("/api/admin/ingestion/datasets/test_items/preview", headers=h, json={}).json()["job_id"]
            job = client.get(f"/api/admin/ingestion/jobs/{job_id}", headers=h).json()
            assert job["status"] == "succeeded"
            assert "Staged 1 rows" in client.get(f"/api/admin/ingestion/jobs/{job_id}/log", headers=h).json()["text"]
            assert client.post("/api/admin/ingestion/refreshes", headers=h, json={"name": " "}).status_code == 409


# ── Refresh and job state stay consistent ─────────────────────────────────────
def _db(sql, params=()):
    from core.database import db_connection
    with db_connection() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall() if cur.description else None


class TestStateConsistency:

    def test_the_database_admits_one_open_refresh(self, engine):
        import psycopg2
        jobs.open_refresh("Test refresh", ACTOR)
        with pytest.raises(psycopg2.errors.UniqueViolation):
            _db("INSERT INTO ingestion_refreshes (name, opened_by) VALUES ('Test refresh 2', %s);", (ACTOR,))

    def test_work_waits_for_the_backup_and_a_failed_backup_is_retried(self, engine, monkeypatch):
        monkeypatch.setattr(jobs, "LAUNCHER", lambda job_id: None)
        opened = jobs.open_refresh("Test refresh", ACTOR)
        _upload([(10, "ten")])
        with pytest.raises(jobs.Refused, match="still taking its backup"):
            jobs.queue_preview("test_items", ACTOR, opened["refresh_id"])
        jobs.mark_interrupted()
        for attempt in (lambda: jobs.queue_preview("test_items", ACTOR, opened["refresh_id"]),
                        lambda: jobs.skip_step(opened["refresh_id"], "test_items", "n/a", ACTOR),
                        lambda: jobs.close_refresh(opened["refresh_id"], ACTOR)):
            with pytest.raises(jobs.Refused, match="no backup: retry the backup"):
                attempt()
        monkeypatch.setattr(jobs, "LAUNCHER", worker.run_job)
        retry = jobs.get_job(jobs.retry_backup(opened["refresh_id"], ACTOR))
        assert retry["status"] == "succeeded"
        assert jobs.get_refresh(opened["refresh_id"])["backup_job_id"] == retry["id"]
        with pytest.raises(jobs.Refused, match="already has its backup"):
            jobs.retry_backup(opened["refresh_id"], ACTOR)
        assert jobs.get_job(jobs.queue_preview("test_items", ACTOR, opened["refresh_id"]))["status"] == "succeeded"

    def test_skip_and_close_wait_for_a_running_job(self, engine, monkeypatch):
        refresh_id = jobs.open_refresh("Test refresh", ACTOR)["refresh_id"]
        _upload([(10, "ten")])
        preview_id = jobs.queue_preview("test_items", ACTOR, refresh_id)
        monkeypatch.setattr(jobs, "LAUNCHER", lambda job_id: None)   # the Apply stays queued
        apply_id = jobs.queue_apply(preview_id, ACTOR)
        with pytest.raises(jobs.Refused, match=f"job {apply_id} is still running"):
            jobs.skip_step(refresh_id, "test_items", "changed my mind", ACTOR)
        jobs.skip_step(refresh_id, "test_dependent", "n/a", ACTOR)
        with pytest.raises(jobs.Refused, match=f"job {apply_id} is still running"):
            jobs.close_refresh(refresh_id, ACTOR)
        jobs.mark_interrupted()

    def test_a_skipped_step_takes_no_preview_or_apply(self, engine):
        refresh_id = jobs.open_refresh("Test refresh", ACTOR)["refresh_id"]
        _upload([(10, "ten")])
        preview_id = jobs.queue_preview("test_items", ACTOR, refresh_id)
        jobs.reject_preview(preview_id, ACTOR)
        jobs.skip_step(refresh_id, "test_items", "not this semester", ACTOR)
        with pytest.raises(jobs.Refused, match="was skipped"):
            jobs.queue_preview("test_items", ACTOR, refresh_id)

    def test_an_apply_that_failed_its_check_still_counts_as_written(self, engine, monkeypatch):
        _upload([(10, "ten")])
        stale = jobs.queue_preview("test_items", ACTOR)
        fresh = jobs.queue_preview("test_items", ACTOR)
        monkeypatch.setattr(FakeItems, "min_rows", 5)
        failed = jobs.get_job(jobs.queue_apply(fresh, ACTOR))
        assert failed["status"] == "failed" and failed["wrote_at"] is not None
        with pytest.raises(jobs.Refused, match=f"apply job\\(s\\) \\[{failed['id']}\\]"):
            jobs.queue_apply(stale, ACTOR)
        with pytest.raises(jobs.Refused, match="already applied"):
            jobs.queue_apply(fresh, ACTOR)

    def test_an_apply_that_wrote_nothing_has_nothing_to_restore(self, engine):
        _upload([(10, "ten")])
        preview_id = jobs.queue_preview("test_items", ACTOR)
        path = storage.job_dir(preview_id) / "staged.jsonl.gz"
        path.write_bytes(path.read_bytes() + b"\x00")
        apply_id = jobs.queue_apply(preview_id, ACTOR)
        with pytest.raises(jobs.Refused, match="wrote nothing"):
            jobs.restore_preview(apply_id)

    def test_restore_sets_the_steps_it_undoes_back_to_pending(self, engine):
        class FakeMirror(FakeItems):
            key = "test_mirror"
            title = "Test mirror"
            step = 3
            uploads = ()

            def parse(self, inputs):
                return Staged(columns={ITEMS: ["id", "name"]}, rows={ITEMS: [[30, "mirror"]]})
        datasets.register(FakeMirror)
        refresh_id = jobs.open_refresh("Test refresh", ACTOR)["refresh_id"]
        _upload([(10, "ten")])
        first = jobs.queue_apply(jobs.queue_preview("test_items", ACTOR, refresh_id), ACTOR)
        jobs.queue_apply(jobs.queue_preview("test_mirror", ACTOR, refresh_id), ACTOR)
        restore = jobs.get_job(jobs.queue_restore(first, ACTOR))
        assert restore["status"] == "succeeded", restore["error"]
        assert _items() == [(1, "old one"), (2, "old two")]
        steps = {s["dataset"]: s["state"] for s in jobs.get_refresh(refresh_id)["steps"]}
        assert steps["test_items"] == steps["test_mirror"] == "pending"

    def test_recovered_jobs_keep_their_verdict(self, engine, monkeypatch):
        monkeypatch.setattr(jobs, "LAUNCHER", lambda job_id: None)
        _upload([(10, "ten")])
        job_id = jobs.queue_preview("test_items", ACTOR)
        jobs.mark_interrupted()
        with pytest.raises(RuntimeError, match="not queued"):
            worker.run_job(job_id)
        worker._finish(worker._job_row(job_id), "succeeded")
        assert jobs.get_job(job_id)["status"] == "failed"

    def test_interrupted_jobs_fail_their_step_and_say_when_rows_went_live(self, engine, monkeypatch):
        refresh_id = jobs.open_refresh("Test refresh", ACTOR)["refresh_id"]
        _upload([(10, "ten")])
        preview_id = jobs.queue_preview("test_items", ACTOR, refresh_id)
        monkeypatch.setattr(jobs, "LAUNCHER", lambda job_id: None)
        apply_id = jobs.queue_apply(preview_id, ACTOR)
        _db("UPDATE ingestion_jobs SET status = 'running', wrote_at = now() WHERE id = %s;", (apply_id,))
        jobs.mark_interrupted()
        job = jobs.get_job(apply_id)
        assert job["status"] == "failed" and "restore it" in job["error"]
        step = next(s for s in jobs.get_refresh(refresh_id)["steps"] if s["dataset"] == "test_items")
        assert (step["state"], step["last_job_id"]) == ("failed", apply_id)
