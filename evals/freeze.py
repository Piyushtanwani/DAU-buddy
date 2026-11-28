"""
The frozen suite's tool schema: what a frozen run is scored against.

Every model-size result is comparable only if it saw the same tools, so a
frozen run checks the live schema against the one recorded at the suite
commit before it calls a model.

    python -m evals.freeze           # compare the live schema with the record
    python -m evals.freeze --write   # record the live schema (re-freezes the suite)

`evals/tool_schema.json` is `tool_bridge.list_tools()` serialised by
`serialize_tool_schema`; `evals/freeze.json` holds the suite tag, its commit
and that file's sha256. The database snapshot is recorded in the
capability-floor README's freeze record, outside this repository.
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from api.services import tool_bridge

EVALS_DIR = Path(__file__).parent
TOOL_SCHEMA_FILE = EVALS_DIR / "tool_schema.json"
FREEZE_FILE = EVALS_DIR / "freeze.json"


def serialize_tool_schema(tools: list) -> bytes:
    """The exact bytes that are hashed. Sorted keys and a fixed indent make the
    hash depend on the tools alone; the list keeps registration order, so a
    reordered tool list is a schema change."""
    return (json.dumps(tools, indent=2, sort_keys=True) + "\n").encode("utf-8")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def live_schema_sha256() -> str:
    return sha256(serialize_tool_schema(tool_bridge.list_tools()))


def read_freeze_record(path: Path = FREEZE_FILE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def schema_mismatch(path: Path = FREEZE_FILE) -> str | None:
    """Why a frozen run must not start, or None when the live tool schema is
    the recorded one."""
    try:
        record = read_freeze_record(path)
    except FileNotFoundError:
        return f"no freeze record at {path}"
    recorded = record.get("tool_schema_sha256")
    live = live_schema_sha256()
    if live != recorded:
        return (
            f"live tool schema sha256 {live[:12]} does not match {recorded and recorded[:12]} "
            f"recorded for {record.get('suite')}; results would not compare with earlier "
            f"frozen runs (diff against {TOOL_SCHEMA_FILE.name} to see what changed)"
        )
    return None


def write_freeze(suite: str, suite_commit: str) -> str:
    data = serialize_tool_schema(tool_bridge.list_tools())
    TOOL_SCHEMA_FILE.write_bytes(data)
    digest = sha256(data)
    FREEZE_FILE.write_text(json.dumps({
        "suite": suite,
        "suite_commit": suite_commit,
        "tool_schema_sha256": digest,
    }, indent=2) + "\n", encoding="utf-8")
    return digest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--write", action="store_true",
                        help="record the live schema in tool_schema.json and freeze.json")
    parser.add_argument("--suite", help="suite tag to record with --write, e.g. suite-v1")
    parser.add_argument("--suite-commit", help="full commit sha the suite tag points at")
    args = parser.parse_args()

    if args.write:
        if not (args.suite and args.suite_commit):
            print("--write needs --suite and --suite-commit.")
            return 2
        digest = write_freeze(args.suite, args.suite_commit)
        print(f"{TOOL_SCHEMA_FILE.name} sha256 {digest}")
        return 0

    problem = schema_mismatch()
    if problem:
        print(f"MISMATCH  {problem}")
        return 1
    print(f"OK  live tool schema matches {read_freeze_record()['suite']} "
          f"({read_freeze_record()['tool_schema_sha256']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
