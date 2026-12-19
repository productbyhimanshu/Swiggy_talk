"""Compare time-to-ready-basket on Swiggy and Bhook.

    python3 scripts/study_results.py

Reads Bhook timings from .memory/study.db (recorded by study links) and
hand-timed rows from .memory/study_times.csv:

    participant,task,app,seconds,completed
    P1,specific,swiggy,480,yes

app is swiggy or bhook; completed is yes or no. Rows with no seconds and no
completed value are treated as not filled in yet. A hand-timed Bhook row is
used only when the app recorded nothing for that person and task.

Tests where only the group average is known go in .memory/study_averages.csv
(task,people,swiggy_seconds,bhook_seconds). They are shown separately: without
each person's time there is no median, range or luck check.
"""

from __future__ import annotations

import argparse
import csv
import math
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[1]
Key = tuple[str, str]               # (participant, task)
Times = dict[Key, float | None]     # None = didn't finish


def load_csv(path: Path) -> dict[str, Times]:
    out: dict[str, Times] = {"swiggy": {}, "bhook": {}}
    if not path.exists():
        return out
    with path.open(newline="", encoding="utf-8-sig") as f:
        for n, row in enumerate(csv.DictReader(f), start=2):
            r = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items() if isinstance(v, str)}
            secs, done = r.get("seconds", ""), r.get("completed", "").lower()
            if not secs and not done:
                continue
            app = r.get("app", "").lower()
            if app not in out or done not in ("yes", "no") or (done == "yes" and not secs):
                raise SystemExit(f"{path.name} line {n}: need app swiggy/bhook, completed yes/no, and seconds if yes")
            key = (r.get("participant", "").upper(), r.get("task", "").lower())
            if not all(key):
                raise SystemExit(f"{path.name} line {n}: participant and task are required")
            if key in out[app]:
                raise SystemExit(f"{path.name} line {n}: {key[0]}/{key[1]} on {app} is listed twice")
            if done == "no":
                out[app][key] = None
                continue
            try:
                value = float(secs)
            except ValueError:
                value = -1.0
            if not (math.isfinite(value) and value > 0):
                raise SystemExit(f"{path.name} line {n}: seconds must be a positive number")
            out[app][key] = value
    return out


def load_db(path: Path) -> tuple[Times, int]:
    """First run per person + task (repeats are practice). Returns (times, repeats)."""
    if not path.exists():
        return {}, 0
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as c:
        rows = c.execute(
            "SELECT run_id, participant, task, event, elapsed_ms FROM study_events ORDER BY created_at"
        ).fetchall()
    runs: dict[str, dict] = {}
    for run_id, participant, task, event, ms in rows:
        run = runs.setdefault(run_id, {"key": (participant.upper(), task.lower())})
        run[event] = ms
    times: Times = {}
    repeats = 0
    for run in runs.values():
        if run["key"] in times:
            repeats += 1
            continue
        ms = run.get("review_ready")
        times[run["key"]] = ms / 1000 if ms is not None else None
    return times, repeats


def sign_test(savings: list[float]) -> float:
    """Two-sided exact sign test: chance of a split this lopsided if neither app is faster."""
    faster, slower = sum(s > 0 for s in savings), sum(s < 0 for s in savings)
    n = faster + slower
    if n == 0:
        return 1.0
    return min(1.0, 2 * sum(math.comb(n, i) for i in range(max(faster, slower), n + 1)) / 2**n)


def fmt(seconds: float) -> str:
    m, s = divmod(round(seconds), 60)
    return f"{m}m {s:02d}s"


def report(swiggy: Times, bhook: Times, repeats: int = 0) -> str:
    both = sorted(set(swiggy) & set(bhook))
    lines: list[str] = []
    if not both:
        return "No person has the same task timed on both apps yet."

    per_person: dict[str, list[float]] = defaultdict(list)
    for task in sorted({t for _, t in both}):
        keys = [k for k in both if k[1] == task]
        done = [k for k in keys if swiggy[k] is not None and bhook[k] is not None]
        lines.append(f"\nTASK: {task}")
        lines.append(f"  finished     Swiggy {sum(swiggy[k] is not None for k in keys)}/{len(keys)}"
                     f"   Bhook {sum(bhook[k] is not None for k in keys)}/{len(keys)}")
        if not done:
            continue
        saved = {k: (swiggy[k] - bhook[k]) / swiggy[k] * 100 for k in done}
        for k in done:
            per_person[k[0]].append(saved[k])
            lines.append(f"  {k[0]:<6} Swiggy {fmt(swiggy[k]):>8}   Bhook {fmt(bhook[k]):>8}   saved {saved[k]:+.0f}%")
        vals = list(saved.values())
        lines.append(f"  median       Swiggy {fmt(median(swiggy[k] for k in done))}   "
                     f"Bhook {fmt(median(bhook[k] for k in done))}   "
                     f"saved {median(vals):+.0f}% (range {min(vals):+.0f}% to {max(vals):+.0f}%)")

    if per_person:
        people = [median(v) for v in per_person.values()]
        p = sign_test(people)
        lines.append(f"\nOVERALL: {len(people)} people, faster on Bhook: {sum(s > 0 for s in people)}/{len(people)}, "
                     f"median saving {median(people):+.0f}%")
        lines.append(f"  sign test p = {p:.3f} " + (
            "(unlikely to be luck alone)" if p < 0.05 else "(not enough to rule out luck; test more people)"))
    unpaired = len(set(swiggy) ^ set(bhook))
    if unpaired:
        lines.append(f"  {unpaired} result(s) left out: timed on one app only")
    if repeats:
        lines.append(f"  {repeats} repeat Bhook run(s) ignored: only the first try counts")
    return "\n".join(lines).strip()


def averages_report(path: Path) -> str:
    if not path.exists():
        return ""
    lines = ["GROUP AVERAGES (no individual times, so no median, range or luck check)"]
    with path.open(newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            people, s, b = int(r["people"]), float(r["swiggy_seconds"]), float(r["bhook_seconds"])
            lines.append(f"  {r['task']} ({people} people): Swiggy {fmt(s)}   Bhook {fmt(b)}   "
                         f"saved {fmt(abs(s - b)) if s >= b else '-' + fmt(b - s)} ({(s - b) / s * 100:+.1f}%), {s / b:.1f}x speed")
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--csv", type=Path, default=ROOT / ".memory" / "study_times.csv")
    ap.add_argument("--db", type=Path, default=ROOT / ".memory" / "study.db")
    ap.add_argument("--averages", type=Path, default=ROOT / ".memory" / "study_averages.csv")
    a = ap.parse_args()
    print(averages_report(a.averages))
    hand = load_csv(a.csv)
    recorded, repeats = load_db(a.db)
    print(report(hand["swiggy"], {**hand["bhook"], **recorded}, repeats))


if __name__ == "__main__":
    main()
