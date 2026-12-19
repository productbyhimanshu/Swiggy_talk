"""Study timings: what is stored, and how the two apps are compared."""

import importlib.util
import sqlite3
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from phases.phase_12.routes import study

_spec = importlib.util.spec_from_file_location(
    "study_results", Path(__file__).resolve().parents[3] / "scripts" / "study_results.py")
sr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sr)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(study, "_DB_PATH", tmp_path / "study.db")
    app = FastAPI()
    app.include_router(study.router)
    return TestClient(app)


def _send(client, run="run-00000001", event="start", ms=0, p="P1", task="specific", **extra):
    return client.post("/api/study/event", json={
        "run_id": run, "participant": p, "task": task, "event": event, "elapsed_ms": ms, **extra})


def test_first_value_wins_and_extra_fields_are_not_stored(client):
    assert _send(client, event="review_ready", ms=5000, message="my phone is 99999").status_code == 200
    assert _send(client, event="review_ready", ms=9000).status_code == 200
    rows = sqlite3.connect(study._DB_PATH).execute("SELECT * FROM study_events").fetchall()
    assert len(rows) == 1 and 5000 in rows[0] and "99999" not in str(rows)


@pytest.mark.parametrize("bad", [{"event": "other"}, {"p": "a@b.com"}, {"task": "two words"}, {"ms": -1}, {"run": "x"}])
def test_bad_input_rejected(client, bad):
    assert _send(client, **bad).status_code == 422


def test_storage_is_capped(client, monkeypatch):
    monkeypatch.setattr(study, "_MAX_ROWS", 1)
    assert _send(client).status_code == 200
    assert _send(client, event="first_add").status_code == 507


def test_db_uses_first_run_and_unfinished_is_a_failure(client):
    _send(client, run="run-00000001", event="review_ready", ms=300_000)
    _send(client, run="run-00000002", event="review_ready", ms=60_000)        # repeat try
    _send(client, run="run-00000003", event="gave_up", ms=90_000, p="P2")
    _send(client, run="run-00000004", event="start", p="P3")                  # closed the tab
    times, repeats = sr.load_db(study._DB_PATH)
    assert times == {("P1", "specific"): 300.0, ("P2", "specific"): None, ("P3", "specific"): None}
    assert repeats == 1


def test_report_counts_failures_but_not_in_times():
    out = sr.report({("P1", "vague"): 480.0, ("P2", "vague"): 400.0},
                    {("P1", "vague"): 300.0, ("P2", "vague"): None, ("P3", "vague"): 10.0})
    assert "Swiggy 2/2   Bhook 1/2" in out
    assert "median saving +38%" in out
    assert "1 result(s) left out" in out


def test_sign_test_values():
    assert sr.sign_test([1] * 5) == pytest.approx(0.0625)   # 5 of 5 still isn't < 0.05
    assert sr.sign_test([1] * 6) == pytest.approx(0.03125)
    assert sr.sign_test([0, 0]) == 1.0


def test_csv_skips_blank_rows_and_names_bad_lines(tmp_path):
    f = tmp_path / "t.csv"
    f.write_text("participant,task,app,seconds,completed\nP1,specific,swiggy,480,yes\n"
                 "P2,specific,swiggy,,\nP3,specific,bhook,,no\n")
    got = sr.load_csv(f)
    assert got == {"swiggy": {("P1", "specific"): 480.0}, "bhook": {("P3", "specific"): None}}
    f.write_text("participant,task,app,seconds,completed\nP1,specific,swiggy,eight,yes\n")
    with pytest.raises(SystemExit, match="line 2"):
        sr.load_csv(f)


def test_group_averages_are_reported_separately(tmp_path):
    f = tmp_path / "avg.csv"
    f.write_text("task,people,swiggy_seconds,bhook_seconds\npilot,5,480,300\n")
    out = sr.averages_report(f)
    assert "saved 3m 00s (+37.5%), 1.6x speed" in out and "no individual times" in out
    assert sr.averages_report(tmp_path / "missing.csv") == ""
