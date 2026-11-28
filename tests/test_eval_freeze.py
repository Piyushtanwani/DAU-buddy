"""
Offline checks for the frozen suite: the recorded tool schema and the
runner's refusal to score a frozen run against a different one.
"""
import copy
import json
import sys

import pytest

from evals import freeze, run_eval

RECORDED_TOOLS = json.loads(freeze.TOOL_SCHEMA_FILE.read_text(encoding="utf-8"))


def _serve(monkeypatch, tools):
    monkeypatch.setattr(freeze.tool_bridge, "list_tools", lambda: tools)


def test_freeze_record_hashes_the_committed_schema_file():
    record = freeze.read_freeze_record()
    assert record["suite"] == "suite-v1"
    assert len(record["suite_commit"]) == 40
    assert record["tool_schema_sha256"] == freeze.sha256(freeze.TOOL_SCHEMA_FILE.read_bytes())


def test_serialisation_ignores_key_order():
    tools = [{"name": "t", "parameters": {"type": "object", "properties": {}}, "description": "d"}]
    reordered = [{"description": "d", "parameters": {"properties": {}, "type": "object"}, "name": "t"}]
    assert freeze.serialize_tool_schema(tools) == freeze.serialize_tool_schema(reordered)


def test_recorded_schema_passes(monkeypatch):
    _serve(monkeypatch, copy.deepcopy(RECORDED_TOOLS))
    assert freeze.schema_mismatch() is None


@pytest.mark.parametrize("change", [
    lambda tools: tools[0].update(description=tools[0]["description"] + "."),
    lambda tools: tools.pop(),
    lambda tools: tools.reverse(),
])
def test_any_schema_change_is_a_mismatch(monkeypatch, change):
    tools = copy.deepcopy(RECORDED_TOOLS)
    change(tools)
    _serve(monkeypatch, tools)
    assert "does not match" in freeze.schema_mismatch()


def test_missing_freeze_record_is_a_mismatch(tmp_path):
    assert "no freeze record" in freeze.schema_mismatch(tmp_path / "freeze.json")


def _frozen_argv(monkeypatch, tmp_path, *extra):
    monkeypatch.setattr(sys, "argv", ["run_eval", "--frozen", "--provider", "openai", *extra])
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(run_eval.openai_service, "call_openai_api",
                        lambda *a: pytest.fail("a refused frozen run called the model"))


def test_frozen_run_refuses_a_changed_schema_before_calling_a_model(monkeypatch, tmp_path, capsys):
    tools = copy.deepcopy(RECORDED_TOOLS)
    tools[0]["description"] += " changed"
    _serve(monkeypatch, tools)
    _frozen_argv(monkeypatch, tmp_path, "--out", str(tmp_path / "out"))

    assert run_eval.main() == 2
    assert "Refusing a frozen run" in capsys.readouterr().out
    assert not (tmp_path / "out").exists()


def test_frozen_run_records_the_freeze_in_its_summary(monkeypatch, tmp_path):
    _serve(monkeypatch, copy.deepcopy(RECORDED_TOOLS))
    cases = tmp_path / "cases.yaml"
    cases.write_text("- {id: probe, turns: [{user: hi}]}\n")
    out = tmp_path / "out"
    monkeypatch.setattr(run_eval, "CASES_FILE", cases)
    monkeypatch.setattr(run_eval, "execute_case", lambda case, *a, rep=1, **k: run_eval.CaseResult(
        case["id"], rep, "PASS", [], "completed", False, 0, []))
    _frozen_argv(monkeypatch, tmp_path, "--out", str(out))

    assert run_eval.main() == 0

    summary = json.loads((out / "summary.json").read_text())
    assert summary["frozen"] == freeze.read_freeze_record()
