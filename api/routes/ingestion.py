"""
Admin data ingestion API — docs/admin-ingestion.md.

Every route takes the Google Credential as `Authorization: Bearer <credential>`
and answers 403 to anyone not on the Maintainer list. Routes only queue work:
jobs run in core.ingestion.worker processes.
"""
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from api.auth import verify_google_token
from core import config
from core.ingestion import datasets, jobs, storage

logger = config.get_logger("api.routes.ingestion")
router = APIRouter()


def require_maintainer(request: Request) -> str:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    email = verify_google_token(auth.split(" ", 1)[1].strip())
    if email not in config.get_feedback_recipient_emails():
        raise HTTPException(status_code=403, detail="Maintainer access required")
    return email


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except jobs.NotFound as e:
        raise HTTPException(status_code=404, detail=f"Not found: {e}")
    except jobs.Refused as e:
        raise HTTPException(status_code=409, detail=str(e))


class RefreshIn(BaseModel):
    name: str


class PreviewIn(BaseModel):
    upload_ids: Optional[List[int]] = None


class SkipIn(BaseModel):
    reason: str


# ── Datasets and Uploads ──────────────────────────────────────────────────────
@router.get("/datasets")
def list_datasets(actor: str = Depends(require_maintainer)):
    out = []
    for d in sorted(datasets.REGISTRY.values(), key=lambda d: (d.step, d.key)):
        last = jobs.list_jobs(d.key, limit=20)
        out.append({
            "key": d.key, "title": d.title, "step": d.step, "tables": list(d.tables), "mode": d.mode,
            "requires": list(d.requires),
            "uploads": [{"name": u.name, "label": u.label, "extensions": list(u.extensions),
                         "max_bytes": u.max_bytes, "optional": u.optional} for u in d.uploads],
            "last_apply": next((j for j in last if j["kind"] == "apply" and j["status"] == "succeeded"), None),
        })
    return out


@router.get("/datasets/{key}/uploads")
def list_uploads(key: str, actor: str = Depends(require_maintainer)):
    return jobs.list_uploads(key)


@router.post("/uploads")
async def upload(dataset: str = Form(...), upload_name: str = Form(...), file: UploadFile = File(...),
                 actor: str = Depends(require_maintainer)):
    upload_id = await run_in_threadpool(_call, jobs.register_upload, dataset, upload_name, file.file,
                                        file.filename, actor)
    return {"upload_id": upload_id}


@router.post("/datasets/{key}/preview")
def preview_outside_refresh(key: str, body: PreviewIn, actor: str = Depends(require_maintainer)):
    return {"job_id": _call(jobs.queue_preview, key, actor, None, body.upload_ids)}


# ── Refreshes ─────────────────────────────────────────────────────────────────
@router.get("/refreshes")
def list_refreshes(actor: str = Depends(require_maintainer)):
    return jobs.list_refreshes()


@router.post("/refreshes")
def open_refresh(body: RefreshIn, actor: str = Depends(require_maintainer)):
    return _call(jobs.open_refresh, body.name, actor)


@router.get("/refreshes/{refresh_id}")
def get_refresh(refresh_id: int, actor: str = Depends(require_maintainer)):
    return _call(jobs.get_refresh, refresh_id)


@router.post("/refreshes/{refresh_id}/datasets/{key}/preview")
def preview_in_refresh(refresh_id: int, key: str, body: PreviewIn, actor: str = Depends(require_maintainer)):
    return {"job_id": _call(jobs.queue_preview, key, actor, refresh_id, body.upload_ids)}


@router.post("/refreshes/{refresh_id}/datasets/{key}/skip")
def skip(refresh_id: int, key: str, body: SkipIn, actor: str = Depends(require_maintainer)):
    _call(jobs.skip_step, refresh_id, key, body.reason, actor)
    return {"skipped": key}


@router.post("/refreshes/{refresh_id}/backup")
def retry_backup(refresh_id: int, actor: str = Depends(require_maintainer)):
    return {"job_id": _call(jobs.retry_backup, refresh_id, actor)}


@router.post("/refreshes/{refresh_id}/close")
def close(refresh_id: int, actor: str = Depends(require_maintainer)):
    return {"counts": _call(jobs.close_refresh, refresh_id, actor)}


# ── Jobs ──────────────────────────────────────────────────────────────────────
@router.get("/jobs")
def list_all_jobs(dataset: Optional[str] = None, actor: str = Depends(require_maintainer)):
    return jobs.list_jobs(dataset)


@router.get("/jobs/{job_id}")
def get_job(job_id: int, actor: str = Depends(require_maintainer)):
    return _call(jobs.get_job, job_id)


@router.get("/jobs/{job_id}/log")
def get_log(job_id: int, offset: int = 0, actor: str = Depends(require_maintainer)):
    _call(jobs.get_job, job_id)
    text, next_offset = storage.read_log(job_id, offset)
    return {"text": text, "next_offset": next_offset}


@router.post("/jobs/{job_id}/apply")
def apply(job_id: int, actor: str = Depends(require_maintainer)):
    return {"job_id": _call(jobs.queue_apply, job_id, actor)}


@router.post("/jobs/{job_id}/reject")
def reject(job_id: int, actor: str = Depends(require_maintainer)):
    _call(jobs.reject_preview, job_id, actor)
    return {"rejected": job_id}


@router.get("/jobs/{job_id}/restore")
def restore_plan(job_id: int, actor: str = Depends(require_maintainer)):
    """What Restore would undo, for the confirmation dialog."""
    return _call(jobs.restore_preview, job_id)


@router.post("/jobs/{job_id}/restore")
def restore(job_id: int, actor: str = Depends(require_maintainer)):
    return {"job_id": _call(jobs.queue_restore, job_id, actor)}


# ── Audit ─────────────────────────────────────────────────────────────────────
@router.get("/events")
def events(refresh_id: Optional[int] = None, actor: str = Depends(require_maintainer)):
    return jobs.list_events(refresh_id)
