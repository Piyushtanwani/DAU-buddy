"""
Dataset interface and registry.

A Dataset is one ingestible source and the tables it writes. Ingestion runs it
in two jobs: a Preview calls `parse` and `summarise` and stages the rows; an
Apply calls `write` with exactly those staged rows, then `checks`.
"""
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

import psycopg2.extras

MAX_UPLOAD_BYTES = 50 * 1024 * 1024


@dataclass(frozen=True)
class UploadSpec:
    """One file a Dataset reads. `name` keys the file in `parse(inputs)`. An
    optional Upload is read only when the Preview names it; a required one
    defaults to the newest Upload of that name."""
    name: str
    label: str
    extensions: Sequence[str]
    max_bytes: int = MAX_UPLOAD_BYTES
    optional: bool = False


@dataclass
class Staged:
    """Rows to write, per table, in the column order `columns[table]` names."""
    columns: Dict[str, List[str]]
    rows: Dict[str, List[list]]
    warnings: List[str] = field(default_factory=list)
    meta: Dict[str, Any] = field(default_factory=dict)   # for summarise only; never staged

    def count(self, table: str) -> int:
        return len(self.rows.get(table, []))


@dataclass
class Check:
    rule: str
    passed: bool
    detail: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {"rule": self.rule, "passed": self.passed, "detail": self.detail}


class Dataset:
    key: str = ""
    title: str = ""
    step: int = 0                       # wizard step that groups this Dataset
    tables: Sequence[str] = ()          # every table `write` changes
    mode: str = "replace"               # "replace": TRUNCATE + insert; "upsert": subclass writes
    uploads: Sequence[UploadSpec] = ()  # empty when the source is fetched
    requires: Sequence[str] = ()        # Dataset keys applied first in the same Refresh

    def parse(self, inputs: Dict[str, str]) -> Staged:
        """Read the Uploads (`inputs[spec.name]` is a file path) or fetch the source."""
        raise NotImplementedError

    def summarise(self, staged: Staged, cur) -> Dict[str, Any]:
        """What the Preview shows. Reads live tables; never writes."""
        return {table: {"live": _count(cur, table), "staged": staged.count(table)} for table in self.tables}

    def write(self, staged: Staged, cur) -> None:
        """Runs inside the Apply's transaction."""
        if self.mode != "replace":
            raise NotImplementedError(f"{self.key}: mode {self.mode!r} needs its own write()")
        cur.execute("TRUNCATE " + ", ".join(self.tables) + ";")
        for table in self.tables:
            rows = staged.rows.get(table, [])
            if rows:
                columns = ", ".join(staged.columns[table])
                psycopg2.extras.execute_values(
                    cur, f"INSERT INTO {table} ({columns}) VALUES %s", rows, page_size=500
                )

    def checks(self, cur, staged: Staged, baseline: Dict[str, int]) -> List[Check]:
        """Fixed rules run after `write`. `baseline` holds row counts before the Apply
        (or before the Refresh opened, inside a Refresh)."""
        return []


def _count(cur, table: str) -> int:
    cur.execute(f"SELECT count(*) FROM {table};")
    return cur.fetchone()[0]


REGISTRY: Dict[str, Dataset] = {}


def register(cls):
    """Class decorator: `@register class Holidays(Dataset): ...`."""
    dataset = cls()
    if not dataset.key:
        raise ValueError(f"{cls.__name__} has no key")
    if dataset.key in REGISTRY:
        raise ValueError(f"Dataset {dataset.key!r} registered twice")
    REGISTRY[dataset.key] = dataset
    return cls


def unregister(key: str) -> None:
    REGISTRY.pop(key, None)


def get(key: str) -> Optional[Dataset]:
    return REGISTRY.get(key)


def all_tables() -> List[str]:
    return sorted({t for d in REGISTRY.values() for t in d.tables})
