"""
Files under INGESTION_DIR: Uploads, Refresh backups, and each job's log,
staged rows and pre-Apply backup.

    <INGESTION_DIR>/uploads/<upload_id>/<original name>
    <INGESTION_DIR>/refreshes/<refresh_id>/backup.dump
    <INGESTION_DIR>/jobs/<job_id>/{job.log, staged.jsonl.gz, backup.dump}

Everything is created 0700: backups and staged rows hold personal contact data.
"""
import gzip
import hashlib
import json
import os
import shutil
import tempfile
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import BinaryIO, Tuple

from core.ingestion.datasets import Staged

_REPO_ROOT = Path(__file__).resolve().parents[2]


def root() -> Path:
    return Path(os.getenv("INGESTION_DIR") or _REPO_ROOT / "var" / "ingestion")


def ensure(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    return path


def upload_dir(upload_id: int) -> Path:
    return ensure(root() / "uploads" / str(upload_id))


def refresh_dir(refresh_id: int) -> Path:
    return ensure(root() / "refreshes" / str(refresh_id))


def job_dir(job_id: int) -> Path:
    return ensure(root() / "jobs" / str(job_id))


def job_log(job_id: int) -> Path:
    return job_dir(job_id) / "job.log"


def safe_name(original_name: str) -> str:
    name = os.path.basename(original_name or "").strip().replace("\x00", "")
    return name or "upload"


class TooLarge(Exception):
    pass


def stream_to_temp(source: BinaryIO, max_bytes: int) -> Tuple[str, str, int]:
    """Copy `source` to a temp file under INGESTION_DIR; return (path, sha256, size).
    Raises TooLarge past `max_bytes`, leaving nothing behind."""
    digest = hashlib.sha256()
    size = 0
    fd, tmp = tempfile.mkstemp(dir=ensure(root() / "tmp"))
    try:
        with os.fdopen(fd, "wb") as out:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                size += len(chunk)
                if size > max_bytes:
                    raise TooLarge(f"file exceeds {max_bytes // (1024 * 1024)} MB")
                digest.update(chunk)
                out.write(chunk)
    except BaseException:
        os.unlink(tmp)
        raise
    return tmp, digest.hexdigest(), size


def place_upload(tmp_path: str, upload_id: int, original_name: str) -> str:
    dest = upload_dir(upload_id) / safe_name(original_name)
    shutil.move(tmp_path, dest)
    os.chmod(dest, 0o600)
    return str(dest)


# ── Staged rows ───────────────────────────────────────────────────────────────
def _jsonable(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"cannot stage {type(value).__name__}")


def write_staged(job_id: int, staged: Staged) -> str:
    """Write `staged` to the job folder; return the file's sha256."""
    path = job_dir(job_id) / "staged.jsonl.gz"
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write(json.dumps({"columns": staged.columns, "warnings": staged.warnings}) + "\n")
        for table, rows in staged.rows.items():
            for row in rows:
                f.write(json.dumps({"t": table, "r": row}, default=_jsonable) + "\n")
    os.chmod(path, 0o600)
    return file_sha256(path)


class StagedMismatch(Exception):
    pass


def read_staged(job_id: int, expected_sha256: str) -> Staged:
    """Read a Preview's staged rows, refusing a file whose sha256 differs from the
    one recorded when the Preview wrote it."""
    path = job_dir(job_id) / "staged.jsonl.gz"
    actual = file_sha256(path)
    if actual != expected_sha256:
        raise StagedMismatch(f"staged rows of job {job_id} changed since its Preview ({actual[:12]} != {expected_sha256[:12]})")
    with gzip.open(path, "rt", encoding="utf-8") as f:
        header = json.loads(f.readline())
        rows = {table: [] for table in header["columns"]}
        for line in f:
            item = json.loads(line)
            rows[item["t"]].append(item["r"])
    return Staged(columns=header["columns"], rows=rows, warnings=header.get("warnings", []))


def file_sha256(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_log(job_id: int, offset: int = 0, limit: int = 64 * 1024) -> Tuple[str, int]:
    """Return log text from byte `offset` and the offset to poll from next."""
    path = root() / "jobs" / str(job_id) / "job.log"
    if not path.exists():
        return "", offset
    with open(path, "rb") as f:
        f.seek(max(0, offset))
        data = f.read(limit)
    return data.decode("utf-8", errors="replace"), offset + len(data)
