"""Join a group / follow a page (Round 2, Part B).

Source status values (sources.status): joined | not-joined | requested
(request sent, waiting for an admin) | following | questions (the group
asks join questions - the OWNER types the answers; the agent never
answers on his behalf).

A small daily cap (settings "joinCap", default 5) and human delays keep
this safe. Runs as a normal background job on the single browser.
"""

from __future__ import annotations

import json
import random
import time
from datetime import datetime, timezone

DEFAULT_JOIN_CAP = 5
RECHECK_HOURS = 6

STATUS_LABELS = {
    "not-joined": "Not joined",
    "requested": "Request sent",
    "joined": "Joined",
    "following": "Following",
    "questions": "Join questions need your answer",
}


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def join_cap(db) -> int:
    try:
        return max(0, int(db.get_setting("joinCap", str(DEFAULT_JOIN_CAP)) or DEFAULT_JOIN_CAP))
    except (TypeError, ValueError):
        return DEFAULT_JOIN_CAP


def joins_today(db) -> int:
    with db._connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM sources WHERE substr(join_requested_at, 1, 10)=?",
            (_today(),),
        ).fetchone()
    return int(row["n"]) if row else 0


def needs_recheck(source: dict, now=None) -> bool:
    """A 'requested' source is looked at again every few hours."""
    if (source.get("status") or "") != "requested":
        return False
    last = source.get("join_checked_at") or source.get("join_requested_at")
    if not last:
        return True
    try:
        t = datetime.fromisoformat(last)
    except ValueError:
        return True
    now = now or datetime.now(timezone.utc)
    return (now - t).total_seconds() >= RECHECK_HOURS * 3600


def parse_answers(raw) -> list[str]:
    if isinstance(raw, list):
        return [str(a) for a in raw]
    try:
        v = json.loads(raw or "[]")
        return [str(a) for a in v] if isinstance(v, list) else []
    except ValueError:
        return []


def run_join(worker, page, db, job, should_stop, note=None):
    """Job body. payload: mode = join | check; answers optional."""
    note = note or (lambda m: None)
    job_id = job["id"]
    source = db.get_source_by_id(job.get("source_id") or "")
    now_iso = datetime.now(timezone.utc).isoformat()

    def fail(msg):
        db.update_job(job_id, status="failed", finished_at=now_iso, error=msg, message=msg)

    if not source:
        return fail("source not found")
    url = source.get("url") or ""
    kind = source.get("type") or "group"
    mode = job.get("mode") or "join"
    ctx = {"should_stop": should_stop, "note": note, "pace": lambda: time.sleep(random.uniform(2, 4))}
    try:
        state = worker.verify_session(page, ctx, target_url=url)
    except Exception as exc:  # noqa: BLE001
        return fail(f"session check failed: {exc}")
    if state != "ok":
        return fail("Facebook session is not ready (" + state + ")")
    if mode == "check":
        res = worker.check_join_state(page, url, kind, ctx)
        db.set_source_fields(source["id"], join_checked_at=now_iso)
        new = res.get("state") or "requested"
        if new in ("joined", "following"):
            db.set_source_fields(source["id"], status=new)
        db.update_job(job_id, status="done", finished_at=now_iso, message=f"state: {STATUS_LABELS.get(new, new)}")
        return
    if joins_today(db) >= join_cap(db):
        return fail(f"daily join limit reached ({join_cap(db)}) - try tomorrow")
    answers = parse_answers(source.get("join_answers"))
    res = worker.join_source(page, url, kind, answers, ctx)
    new = res.get("state") or "not-joined"
    fields = {"status": new, "join_requested_at": now_iso, "join_checked_at": now_iso}
    if new == "questions":
        fields["join_questions"] = json.dumps(res.get("questions") or [])
    db.set_source_fields(source["id"], **fields)
    msg = {
        "joined": "Joined",
        "following": "Following",
        "requested": "Request sent - waiting for the admin to approve",
        "questions": "This group asks join questions - please type your answers",
    }.get(new, "Could not join: " + (res.get("detail") or "no Join button found"))
    if new == "not-joined":
        return fail(msg)
    db.update_job(job_id, status="done", finished_at=now_iso, message=msg)
