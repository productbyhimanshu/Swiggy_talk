"""Usability-study timings: how long from reading a task to a ready basket.

Rows are sent only by browsers opened with a study link (?p=P1&task=vague).
Stored: participant code, task label, random run id, event name, elapsed ms
and message count. Never chat text, names, phone numbers or Swiggy ids.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/study", tags=["study"])

_DB_PATH = Path(__file__).resolve().parents[3] / ".memory" / "study.db"
_MAX_ROWS = 20_000  # the endpoint is public, so cap what it can store

_SCHEMA = """
CREATE TABLE IF NOT EXISTS study_events (
    run_id      TEXT NOT NULL,
    event       TEXT NOT NULL,
    participant TEXT NOT NULL,
    task        TEXT NOT NULL,
    elapsed_ms  INTEGER NOT NULL,
    messages    INTEGER NOT NULL,
    created_at  REAL NOT NULL,
    PRIMARY KEY (run_id, event)
)
"""


class StudyEvent(BaseModel):
    run_id: str = Field(pattern=r"^[A-Za-z0-9-]{8,64}$")
    participant: str = Field(pattern=r"^[A-Za-z0-9_-]{1,12}$")
    task: str = Field(pattern=r"^[A-Za-z0-9_-]{1,24}$")
    event: Literal["start", "first_message", "first_dishes", "first_add", "review_ready", "gave_up"]
    elapsed_ms: int = Field(ge=0, le=4 * 60 * 60 * 1000)
    messages: int = Field(default=0, ge=0, le=1000)


@router.post("/event")
def record_event(ev: StudyEvent) -> dict:
    """Store one timing. Repeats of the same run + event keep the first value."""
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(_DB_PATH), timeout=2.0)) as c, c:
        c.execute(_SCHEMA)
        if c.execute("SELECT COUNT(*) FROM study_events").fetchone()[0] >= _MAX_ROWS:
            raise HTTPException(507, "Study storage is full.")
        c.execute(
            "INSERT OR IGNORE INTO study_events VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ev.run_id, ev.event, ev.participant, ev.task, ev.elapsed_ms, ev.messages, time.time()),
        )
    return {"ok": True}
