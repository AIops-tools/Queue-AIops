"""Sensitive payloads reach operations while new audit rows retain metadata only."""

from __future__ import annotations

import importlib
import json
import os
import sqlite3
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = (
    os.environ.get("AIOPS_AUDIT_PACKAGE")
    or tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["hatch"]["build"][
        "targets"
    ]["wheel"]["packages"][0]
)
CASE_FILE = Path(
    os.environ.get("AIOPS_AUDIT_CASES")
    or ROOT / "tests/fixtures/audit_sensitive_inputs.json"
)
SPEC = json.loads(CASE_FILE.read_text())
MARKER = "private-audit-fixture-83b6"


def substitute(value):
    if isinstance(value, str):
        return value.replace("__PRIVATE_INPUT__", MARKER)
    if isinstance(value, dict):
        return {k: substitute(v) for k, v in value.items()}
    if isinstance(value, list):
        return [substitute(v) for v in value]
    return value


def rows(home):
    path = home / "audit.db"
    if not path.exists():
        return []
    with sqlite3.connect(path) as db:
        return db.execute(
            "SELECT tool,params,result,status FROM audit_log ORDER BY id"
        ).fetchall()


@pytest.fixture
def home(tmp_path, monkeypatch):
    suffix = "" if PACKAGE.endswith("_aiops") else "_AIOPS"
    monkeypatch.setenv(PACKAGE.upper() + suffix + "_HOME", str(tmp_path))
    resets = []
    for name, method in [
        ("audit", "reset_engine"),
        ("budget", "reset_budget"),
        ("policy", "reset_policy_engine"),
        ("undo", "reset_undo_store"),
    ]:
        fn = getattr(importlib.import_module(PACKAGE + ".governance." + name), method)
        fn()
        resets.append(fn)
    yield tmp_path
    for fn in resets:
        fn()


MCP_CASES = [
    (case, mode)
    for case in SPEC["mcp"]
    for mode in case.get("outcomes", ["ok", "error", "unknown"])
]


@pytest.mark.parametrize(
    "case,outcome",
    MCP_CASES,
    ids=[c["function"] + "/" + c["field"] + "/" + mode for c, mode in MCP_CASES],
)
def test_mcp_payload_is_redacted_before_operation_and_after_completion(
    home,
    monkeypatch,
    case,
    outcome,
):
    module = importlib.import_module(PACKAGE + ".mcp_server.tools." + case["module"])
    fn = getattr(module, case["function"])
    kwargs = substitute(case["kwargs"])
    field, value, calls = case["field"], kwargs[case["field"]], []
    for name in ["_target", "_get_connection", "_get_config", "_get_store"]:
        if hasattr(module, name):
            monkeypatch.setattr(module, name, lambda *a, **kw: object())
    for name in case.get("guards", []):
        monkeypatch.setattr(module.ops, name, lambda *a, **kw: None)
    expected = {
        "ok": {"accepted": True},
        "error": {"error": "synthetic refusal"},
        "unknown": {"error": "synthetic lost response", "outcomeUnknown": True},
    }[outcome]

    def operation(*args, **options):
        calls.append((args, options))
        assert value in args or value in options.values()
        current = rows(home)
        if fn._risk_level != "low":
            assert len(current) == 1 and current[0][3] == "pending"
            assert json.loads(current[0][1])[field] == "***"
            assert MARKER not in json.dumps(current)
        if case.get("raises"):
            raise ValueError("synthetic refusal")
        return dict(expected)

    monkeypatch.setattr(
        getattr(module, case.get("operation_owner", "ops")),
        case["operation"],
        operation,
    )
    result = fn(**kwargs)
    if case.get("raises"):
        assert result.get("error") and not result.get("outcomeUnknown")
    else:
        if "_undo_id" in result:
            assert outcome == "ok" and isinstance(result["_undo_id"], str)
            assert result["_undo_id"]
        assert {k: v for k, v in result.items() if k != "_undo_id"} == expected
    assert len(calls) == 1
    current = rows(home)
    assert len(current) == 1 and current[0][3] == outcome
    assert json.loads(current[0][1])[field] == "***"
    assert MARKER not in json.dumps(current)


@pytest.mark.parametrize(
    "case", SPEC["cli"], ids=lambda c: c["function"] + "/" + c["field"]
)
def test_cli_read_payload_uses_the_same_existing_redactor(home, monkeypatch, case):
    module = importlib.import_module(PACKAGE + ".cli." + case["module"])
    operation_module = importlib.import_module(PACKAGE + ".ops." + case["ops_module"])
    kwargs, calls = substitute(case["kwargs"]), []
    value = kwargs[case["field"]]
    monkeypatch.setattr(module, "get_connection", lambda *a, **kw: (object(), None))
    if hasattr(module, "console"):
        monkeypatch.setattr(module.console, "print_json", lambda *a, **kw: None)
    if hasattr(module, "print_result"):
        monkeypatch.setattr(module, "print_result", lambda *a, **kw: None)
    if case.get("rca"):
        queries = importlib.import_module(PACKAGE + ".ops.queries")
        analysis = importlib.import_module(PACKAGE + ".ops.analysis")
        monkeypatch.setattr(
            queries,
            "top_queries",
            lambda *a, **kw: {"statements": [], "truncated": False, "limit": 20},
        )
        monkeypatch.setattr(
            analysis, "slow_query_rca", lambda *a, **kw: {"accepted": True}
        )

    def operation(*args, **options):
        calls.append((args, options))
        assert value in args or value in options.values()
        return {"accepted": True}

    monkeypatch.setattr(operation_module, case["operation"], operation)
    getattr(module, case["function"])(**kwargs)
    assert len(calls) == 1
    current = rows(home)
    assert len(current) == 1 and current[0][3] == "ok"
    assert json.loads(current[0][1])[case["field"]] == "***"
    assert MARKER not in json.dumps(current)
