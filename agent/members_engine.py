"""Data Sourcing "People": open a group's member list, read each member's
public profile, and judge them against the owner's query.

Safety first (this touches the Facebook account):
- never runs by itself: the owner starts it per source ("Scan members");
- a daily limit per account (default 30 profiles, setting ``members_daily_cap``);
- 20-60 seconds of pause between two profiles;
- stops AT ONCE on the first login wall, checkpoint or block;
- a person is read once per source (never again);
- only what is publicly visible is read; nothing is clicked, sent or followed.

The judging uses the LOCAL model only (Ollama). Every person is stored with
a verdict: match / maybe / no / none (nothing public to read), plus a short
reason, so the owner can look at them like posts.
"""

from __future__ import annotations

import json
import random
import re
import time
from urllib.parse import urlparse

import local_llm

DEFAULT_DAILY_CAP = 30
PAUSE_MIN, PAUSE_MAX = 20.0, 60.0
MAX_PROFILE_TEXT = 3000
MIN_USEFUL_CHARS = 60
SETTING_CAP = "members_daily_cap"

_RESERVED = {
    "groups", "pages", "watch", "marketplace", "events", "gaming", "reel", "reels", "stories", "help",
    "policies", "privacy", "login", "photo", "photos", "videos", "hashtag", "share", "settings", "friends",
    "messages", "notifications", "bookmarks", "ads", "business", "public", "l.php", "permalink.php", "story.php",
}


# ------------------------------------------------------------------ urls ---


def members_url(source_url: str) -> str:
    """The member-list address of a group url."""
    u = urlparse(source_url or "")
    path = (u.path or "").rstrip("/")
    path = re.sub(r"/(members|about|posts|discussion)$", "", path)
    return f"https://www.facebook.com{path}/members"


def canonical_profile(href: str) -> str:
    """One stable profile link for a member link (group-scoped /user/<id> links included), or ''."""
    try:
        u = urlparse(href if "://" in href else "https://www.facebook.com" + href)
    except Exception:  # noqa: BLE001
        return ""
    host = (u.netloc or "").lower()
    if host and "facebook.com" not in host:
        return ""
    path = (u.path or "").rstrip("/")
    m = re.search(r"/user/(\d+)", path)
    if m:
        return f"https://www.facebook.com/profile.php?id={m.group(1)}"
    if path == "/profile.php":
        m = re.search(r"(?:^|&)id=(\d+)", u.query or "")
        return f"https://www.facebook.com/profile.php?id={m.group(1)}" if m else ""
    parts = [p for p in path.split("/") if p]
    if len(parts) == 1 and parts[0].lower() not in _RESERVED and re.fullmatch(r"[\w.\-]{3,}", parts[0]):
        return f"https://www.facebook.com/{parts[0]}"
    return ""


# -------------------------------------------------------------- page JS ----

_MEMBER_LINKS_JS = r"""
() => {
  const SKIP = /^(add friend|message|follow|admin|moderator|invite|see all|members?|new to the group|friends|you|family|contributors?)$/i;
  const root = document.querySelector('[role="main"]') || document.body;
  const out = [], seen = new Set();
  for (const a of root.querySelectorAll('a[href]')) {
    const href = a.getAttribute('href') || '';
    if (!/\/user\/\d+|profile\.php\?id=\d+/.test(href)) continue;
    let name = (a.innerText || a.getAttribute('aria-label') || '').trim().split('\n')[0].trim();
    if (!name || name.length > 80 || SKIP.test(name)) continue;
    if (seen.has(href)) continue;
    seen.add(href);
    out.push({href: a.href, name});
  }
  return out;
}
"""

_PROFILE_JS = r"""
() => {
  const main = document.querySelector('[role="main"]') || document.body;
  const h1 = main.querySelector('h1');
  const name = h1 ? (h1.innerText || '').trim() : '';
  const NOISE = /^(add friend|message|follow|following|friends|more|posts|about|photos|videos|reels|check-ins|see all|like|comment|share|send message|all|top|edit profile|add to story|public|only me)$/i;
  const lines = (main.innerText || '').split('\n').map(s => s.trim()).filter(s => s && s.length > 1 && !NOISE.test(s));
  const unavailable = /isn.t available|this content isn.t available|page isn.t available/i.test(main.innerText || '');
  return {name, text: lines.join('\n'), unavailable};
}
"""

_SCROLL_JS = "() => { window.scrollBy(0, Math.round(window.innerHeight * 0.9)); return document.body.scrollHeight; }"


# --------------------------------------------------------------- judging ---


def clean_profile_text(text: str, name: str = "") -> str:
    out, seen = [], set()
    for ln in (text or "").splitlines():
        ln = re.sub(r"\s+", " ", ln).strip()
        if not ln or ln == name or ln in seen:
            continue
        seen.add(ln)
        out.append(ln)
    return "\n".join(out)[:MAX_PROFILE_TEXT]


def parse_verdict(text: str) -> tuple[str, str]:
    """(verdict, reason) from the model's JSON answer. Unclear means 'no' - a person is never
    called a match on a broken answer."""
    m = re.search(r"\{.*\}", text or "", re.S)
    data = {}
    if m:
        try:
            data = json.loads(m.group(0))
        except ValueError:
            data = {}
    if not isinstance(data, dict):
        data = {}
    v = str(data.get("verdict") or "").strip().lower()
    verdict = v if v in ("match", "maybe", "no") else "no"
    reason = re.sub(r"\s+", " ", str(data.get("reason") or "")).strip()[:200]
    return verdict, reason or ("Could not read the answer" if not data else "")


def judge_member(query: str, name: str, text: str, model: str = "", ollama_url: str = "", generate=None) -> tuple[str, str]:
    """('match'|'maybe'|'no'|'none', reason). 'none' = nothing public to judge."""
    if len(re.sub(r"\s+", "", text or "")) < MIN_USEFUL_CHARS:
        return "none", "Nothing public to read on this profile"
    prompt = (
        "You decide whether a Facebook person fits what the owner is looking for.\n\n"
        f"WHAT THE OWNER IS LOOKING FOR:\n{query.strip()}\n\n"
        f"PUBLIC PROFILE TEXT of {name or 'the person'} (intro and recent public posts, may be short):\n{text[:2500]}\n\n"
        "Use ONLY this text. 'match' = it clearly shows this person has the interest, need or behaviour "
        "described. 'maybe' = related interests but no clear sign. 'no' = unrelated.\n"
        'Return ONLY JSON: {"verdict": "match" or "maybe" or "no", "reason": "max 15 words"}'
    )
    gen = generate or local_llm.generate
    try:
        out, err = gen(prompt, model, ollama_url, num_ctx=3072, num_predict=90, temperature=0, timeout=300)
    except Exception:  # noqa: BLE001
        return "no", "The AI could not be reached"
    if err or not out:
        return "no", "The AI could not be reached"
    return parse_verdict(out)


# ------------------------------------------------------------------ run ----


def daily_cap(db) -> int:
    try:
        v = int(db.get_setting(SETTING_CAP, "") or DEFAULT_DAILY_CAP)
    except (TypeError, ValueError):
        v = DEFAULT_DAILY_CAP
    return max(1, min(v, 200))


def _wait(seconds: float, should_stop, sleep=time.sleep) -> None:
    left = seconds
    while left > 0 and not should_stop():
        step = min(1.0, left)
        sleep(step)
        left -= step


def _blocked_reason(worker, page, ctx) -> str:
    """'' when fine; otherwise why the job must stop NOW."""
    try:
        url = (page.url or "").lower()
    except Exception:  # noqa: BLE001
        url = ""
    if "/login" in url or "checkpoint" in url:
        return "Facebook asked to log in or verify the account"
    try:
        marker = worker._check_block(page, ctx)
    except Exception:  # noqa: BLE001
        marker = None
    return f"Facebook block or warning ({marker})" if marker else ""


def collect_links(worker, page, known: set, want: int, note, should_stop, sleep=time.sleep, rounds: int = 40) -> list[dict]:
    """New member links from the open member list, scrolling slowly."""
    found: list[dict] = []
    seen: set = set()
    no_growth = 0
    for _ in range(rounds):
        if should_stop() or len(found) >= want:
            break
        try:
            rows = page.evaluate(_MEMBER_LINKS_JS) or []
        except Exception:  # noqa: BLE001
            rows = []
        before = len(seen)
        for r in rows:
            url = canonical_profile(r.get("href") or "")
            if not url or url in seen:
                continue
            seen.add(url)
            if url in known:
                continue
            found.append({"url": url, "name": r.get("name") or ""})
        no_growth = no_growth + 1 if len(seen) == before else 0
        if no_growth >= 5:
            break
        try:
            page.evaluate(_SCROLL_JS)
        except Exception:  # noqa: BLE001
            pass
        sleep(random.uniform(1.5, 3.0))
    note(f"member list: {len(found)} new people found")
    return found[:want]


def read_profile(worker, page, url: str, ctx, sleep=time.sleep) -> dict:
    """Open one profile; returns {name, text, unavailable, stop} ('stop' = why the job must end)."""
    if not worker._load(page, url, ctx, "member_profile"):
        reason = _blocked_reason(worker, page, ctx)
        return {"name": "", "text": "", "unavailable": True, "stop": reason or "page did not load - check the account session"}
    reason = _blocked_reason(worker, page, ctx)
    if reason:
        return {"name": "", "text": "", "unavailable": True, "stop": reason}
    sleep(random.uniform(1.5, 3.0))
    parts = []
    name = ""
    unavailable = False
    for i in range(3):  # intro first, then two short scrolls for recent public posts
        try:
            got = page.evaluate(_PROFILE_JS) or {}
        except Exception:  # noqa: BLE001
            got = {}
        name = name or got.get("name") or ""
        unavailable = unavailable or bool(got.get("unavailable"))
        if got.get("text"):
            parts.append(got["text"])
        if i < 2:
            try:
                page.evaluate(_SCROLL_JS)
            except Exception:  # noqa: BLE001
                pass
            sleep(random.uniform(1.2, 2.2))
    text = clean_profile_text("\n".join(parts), name)
    return {"name": name, "text": text, "unavailable": unavailable, "stop": ""}


def run_members(worker, page, db, job, should_stop, note=None, generate=None, sleep=time.sleep) -> None:
    """The ``members`` job. Progress: posts_total = people to read, posts_processed = read, new_posts = matches."""
    from sourcing_engine import _fail, _finish, _note_fn, _safe_point

    job_id = job["id"]
    note = _note_fn(note)
    try:
        source_id = job.get("source_id") or ""
        src = db.get_source_by_id(source_id) if source_id else None
        if not src or not src.get("url"):
            return _fail(db, job_id, "source not found")
        query = (job.get("query") or db.get_source_members_query(source_id) or "").strip()
        if not query:
            return _fail(db, job_id, "Write who you are looking for first (the AI judges each person against it)")
        account_id = job.get("account_id") or src.get("joined_by_account_id") or ""
        cap = daily_cap(db)
        left = cap - db.members_scanned_today(account_id)
        asked = int(job.get("limit") or cap)
        want = min(max(1, asked), left)
        if want <= 0:
            return _finish(db, job_id, "done", f"Daily limit reached ({cap} profiles per account per day). It continues tomorrow.")
        db.update_job(job_id, posts_total=want, posts_processed=0, new_posts=0)
        ctx = {"note": note, "should_stop": should_stop, "pace": lambda: None}
        if not worker._load(page, members_url(src["url"]), ctx, "members_list"):
            return _fail(db, job_id, _blocked_reason(worker, page, ctx) or "the member list did not load - check the account session")
        why = _blocked_reason(worker, page, ctx)
        if why:
            return _fail(db, job_id, why)
        known = {m["profile_url"] for m in db.list_members(source_id, limit=100000)}
        links = collect_links(worker, page, known, want, note, should_stop, sleep)
        if not links:
            return _finish(db, job_id, "done", "No new people were found in the member list (it may be hidden or all are already read).")
        done = matches = 0
        stopped_why = ""
        for n, link in enumerate(links):
            _safe_point(job)
            if should_stop():
                stopped_why = "stopped"
                break
            got = read_profile(worker, page, link["url"], ctx, sleep)
            if got["stop"]:
                stopped_why = got["stop"]
                break
            name = got["name"] or link["name"]
            if got["unavailable"] and not got["text"]:
                verdict, reason = "none", "Profile is not visible"
            else:
                verdict, reason = judge_member(query, name, got["text"], generate=generate)
            db.save_member(source_id, account_id, link["url"], name, got["text"], verdict, reason, query)
            done += 1
            matches += 1 if verdict == "match" else 0
            db.update_job(job_id, posts_processed=done, new_posts=matches)
            note(f"member {name or link['url']}: {verdict}")
            if n < len(links) - 1:
                _wait(random.uniform(PAUSE_MIN, PAUSE_MAX), should_stop, sleep)
        msg = f"{done} people read, {matches} match"
        if stopped_why and stopped_why != "stopped":
            msg += f". STOPPED: {stopped_why}. Open Agent Control, check the session, and try again later."
        status = "failed" if stopped_why and stopped_why != "stopped" else ("stopped" if stopped_why else "done")
        if status == "failed":
            db.update_job(job_id, error=stopped_why)
        _finish(db, job_id, status, msg, posts_processed=done, new_posts=matches)
    except Exception as exc:  # noqa: BLE001
        _fail(db, job_id, exc)
