"""
pg_dump / pg_restore for ingestion. Needs the PostgreSQL client tools on PATH
(postgresql-client in the image).

Dumps use the custom format, so tables restore one set at a time.
"""
import os
import shutil
import subprocess
import tempfile
from typing import Iterable, List


class BackupError(Exception):
    pass


def _conn_args() -> List[str]:
    return [
        "-h", os.getenv("DB_HOST", "localhost"),
        "-p", os.getenv("DB_PORT", "5432"),
        "-U", os.getenv("DB_USER", "postgres"),
    ]


def _env() -> dict:
    return dict(os.environ, PGPASSWORD=os.getenv("DB_PASSWORD", ""))


def _db() -> str:
    return os.getenv("DB_NAME", "daiict_db")


def _tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise BackupError(f"{name} is not on PATH: install postgresql-client")
    return path


def _run(cmd: List[str]) -> None:
    result = subprocess.run(cmd, env=_env(), capture_output=True, text=True)
    if result.returncode != 0:
        raise BackupError(f"{os.path.basename(cmd[0])} exited {result.returncode}: {result.stderr.strip()[:2000]}")


def dump(path: str, tables: Iterable[str] = ()) -> None:
    """Dump the whole database, or only `tables` (with the sequences they own)."""
    cmd = [_tool("pg_dump"), "-Fc", *_conn_args(), "-f", str(path)]
    for table in tables:
        cmd += ["-t", table]
    _run(cmd + [_db()])
    os.chmod(path, 0o600)


def restore(path: str, tables: Iterable[str]) -> None:
    """Replace the contents of `tables` with their rows in the dump at `path`.

    One transaction: the tables are emptied together and refilled together, so a
    failed restore leaves them as they were, and foreign keys between them hold.
    """
    tables = list(tables)
    if not tables:
        raise BackupError("no tables to restore")
    with tempfile.NamedTemporaryFile("w", suffix=".sql", delete=False) as sql:
        sql_path = sql.name
    try:
        os.chmod(sql_path, 0o600)
        cmd = [_tool("pg_restore"), "--data-only", "-f", sql_path]
        for table in tables:
            cmd += ["-t", table]
        _run(cmd + [str(path)])
        _run([
            _tool("psql"), *_conn_args(), "-d", _db(), "-X", "-q",
            "-v", "ON_ERROR_STOP=1", "--single-transaction",
            "-c", "TRUNCATE " + ", ".join(tables) + ";",
            "-f", sql_path,
        ])
    finally:
        os.unlink(sql_path)
