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


VALID_STATUS = ("not-joined", "requested", "joined", "following", "questions")


def classify_membership(texts, kind: str = "group") -> str:
    """Real status from the visible button texts at the top of a group / page:
    joined | requested | not-joined | following, or '' when it cannot tell.
    Group: "Joined" / "Join group" / "Cancel request". Page: "Following" / "Follow"."""
    low = [" ".join(str(t or "").lower().split()) for t in (texts or [])]
    low = [t for t in low if t]
    if kind in ("page", "profile"):
        if any(t.startswith("following") or t == "liked" for t in low):
            return "following"
        if any(t == "follow" or t.startswith("follow ") or t == "like" for t in low):
            return "not-joined"
        return ""
    if any(t in ("cancel request", "cancel join request", "request sent", "requested") or t.startswith("cancel request") for t in low):
        return "requested"
    if any(t == "joined" or t.startswith("joined ") for t in low):
        return "joined"
    if any(t == "join group" or t.startswith("join group") for t in low):
        return "not-joined"
    if any(t == "join" for t in low):
        return "not-joined"
    return ""


def apply_status(db, source: dict, new: str, now_iso: str | None = None) -> bool:
    """Write a status that was READ from the page. A fresh 'requested' (the
    owner pressed Join minutes ago) is not flipped back by a lagging page.
    Returns True when the status changed."""
    if new not in VALID_STATUS or not source:
        return False
    now_iso = now_iso or datetime.now(timezone.utc).isoformat()
    old = source.get("status") or ""
    fields = {"join_checked_at": now_iso}
    changed = False
    if new != old:
        recent = False
        try:
            t = datetime.fromisoformat(source.get("join_requested_at") or "")
            recent = (datetime.now(timezone.utc) - t).total_seconds() < 600
        except ValueError:
            pass
        if not (old == "requested" and new == "not-joined" and recent):
            fields["status"] = new
            changed = True
    db.set_source_fields(source["id"], **fields)
    return changed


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
    """A 'requested' source is looked at again every few hours, a 'not-joined'
    one about once a day (low priority, rare)."""
    status = source.get("status") or ""
    if status not in ("requested", "not-joined"):
        return False
    hours = RECHECK_HOURS if status == "requested" else 24
    last = source.get("join_checked_at") or source.get("join_requested_at")
    if not last:
        return True
    try:
        t = datetime.fromisoformat(last)
    except ValueError:
        return True
    now = now or datetime.now(timezone.utc)
    return (now - t).total_seconds() >= hours * 3600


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
        new = res.get("state") or ""
        if res.get("detail") and not new:
            return fail("Could not read the status: " + str(res.get("detail")))
        apply_status(db, source, new, now_iso)
        db.update_job(job_id, status="done", finished_at=now_iso, message=f"Status: {STATUS_LABELS.get(new, new or 'unknown')}")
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
