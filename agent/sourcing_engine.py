"""Data Sourcing engine: find groups/pages, judge them, scrape posts,
sync posts. Self-contained: it uses only a Playwright ``page`` and the
db module, never the older scraper code.

Every function is defensive: a failure becomes a job message, never a
crash. When a page does not look as expected (no posts, no comments
found while Facebook says there are some) a debug snapshot (png +
html) is written to ``agent/debug/`` so the extraction can be fixed
from a real page.
"""

from __future__ import annotations

import random
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import geo

BASE = "https://www.facebook.com"
DEBUG_DIR = Path(__file__).resolve().parent / "debug"

_RESERVED = {
    "search",
    "groups",
    "watch",
    "marketplace",
    "gaming",
    "events",
    "friends",
    "login",
    "login.php",
    "help",
    "policies",
    "privacy",
    "pages",
    "stories",
    "reel",
    "reels",
    "photo",
    "photo.php",
    "permalink.php",
    "story.php",
    "hashtag",
    "bookmarks",
    "notifications",
    "messages",
    "settings",
    "ads",
    "business",
    "profile.php",
    "share",
    "sharer",
    "dialog",
    "plugins",
    "l.php",
}


class EngineError(Exception):
    pass


class JobStopped(Exception):
    """Owner pressed Stop: unwind at the next safe checkpoint
    instead of finishing the whole candidate/post cycle."""


def _check_stop(should_stop=None) -> None:
    if should_stop is not None and should_stop():
        raise JobStopped()


# ----------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------
def _now():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.isoformat()


def _pause(lo=0.8, hi=1.8, should_stop=None):
    # Sliced sleep: Stop interrupts a long pace wait within ~0.25s.
    left = random.uniform(lo, hi)
    while left > 0:
        _check_stop(should_stop)
        step = min(0.25, left)
        time.sleep(step)
        left -= step
    _check_stop(should_stop)


def _num(text):
    """'12K' -> 12000, '1,234' -> 1234, '2.5M' -> 2500000. None if no number."""
    m = re.search(r"(\d[\d.,]*)\s*([KMkm])?", text or "")
    if not m:
        return None
    raw, suf = m.group(1), (m.group(2) or "").upper()
    try:
        if suf:
            return int(
                round(float(raw.replace(",", "")) * (1000 if suf == "K" else 1_000_000))
            )
        return int(re.sub(r"[.,]", "", raw))
    except ValueError:
        return None


def _old_snapshots(files, per_tag=6, total=60):
    """Files to delete: the newest few of EVERY kind of failure are kept, so many
    of one kind never push out the evidence of another."""
    seen: dict = {}
    keep, drop = [], []
    for f in sorted(files, key=lambda p: p.stat().st_mtime, reverse=True):
        tag = re.sub(r"^\d{8}-\d{6}-", "", f.name)  # kind + extension
        seen[tag] = seen.get(tag, 0) + 1
        (keep if seen[tag] <= per_tag // 2 else drop).append(f)
    return drop + keep[total:]


def snapshot(page, tag, note=None):
    """Save a screenshot + html of the current page for debugging."""
    try:
        DEBUG_DIR.mkdir(exist_ok=True)
        stamp = _now().strftime("%Y%m%d-%H%M%S")
        base = DEBUG_DIR / f"{stamp}-{re.sub(r'[^a-z0-9]+', '-', tag.lower())}"
        try:
            page.screenshot(path=str(base) + ".png", full_page=False)
        except Exception:
            pass
        try:
            Path(str(base) + ".html").write_text(page.content(), encoding="utf-8")
        except Exception:
            pass
        for old in _old_snapshots(DEBUG_DIR.glob("*")):
            try:
                old.unlink()
            except Exception:
                pass
        if note:
            note(f"debug snapshot saved: agent/debug/{base.name}")
    except Exception:
        pass


def goto(page, url, note=None, should_stop=None):
    """Open a Facebook page; raise EngineError on login wall / checkpoint."""
    _check_stop(should_stop)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
    except Exception as exc:  # noqa: BLE001
        raise EngineError(f"page did not load: {exc}") from exc
    _check_stop(should_stop)
    _pause(0.6, 1.0, should_stop)
    wait_ready(page, should_stop=should_stop)
    _check_stop(should_stop)
    cur = (page.url or "").lower()
    if "checkpoint" in cur:
        raise EngineError("Facebook checkpoint: account needs a manual check")
    if "/login" in cur or "login.php" in cur:
        raise EngineError("Facebook is logged out: sign in again (Agent Control)")
    try:
        if page.locator('input[name="pass"]').count() > 0 and "/search" not in cur:
            raise EngineError("Facebook is logged out: sign in again (Agent Control)")
    except EngineError:
        raise
    except Exception:
        pass


def wait_ready(page, timeout=25, should_stop=None):
    """Facebook shows a logo splash first; wait until real content is there."""
    end = time.time() + timeout
    while time.time() < end:
        _check_stop(should_stop)
        try:
            n = page.evaluate(
                "() => ((document.body && document.body.innerText) || '').trim().length"
            )
            links = page.evaluate("() => document.querySelectorAll('a[href]').length")
        except Exception:
            n, links = 0, 0
        if n > 200 and links > 15:
            time.sleep(0.3)
            return
        time.sleep(0.5)


def wait_feed(page, seconds=15, should_stop=None):
    """A slow PC draws the posts well after the page frame: wait for the first one."""
    for _ in range(int(seconds * 2)):
        _check_stop(should_stop)
        try:
            if page.evaluate(_HAS_POST_JS) is not False:
                return
        except Exception:
            return
        time.sleep(0.5)


_HAS_POST_JS = (
    "() => !!document.querySelector('[aria-label=\"Leave a comment\"], [aria-label^=\"Comment\"], "
    "[aria-posinset], div[role=article], a[href*=\"/posts/\"], a[href*=\"/permalink\"]')"
    " || /private group|no posts/i.test((document.body && document.body.innerText) || '')"
)


def scroll(page, rounds=1, wait=1.4, should_stop=None):
    for _ in range(rounds):
        _check_stop(should_stop)
        try:
            page.evaluate("window.scrollBy(0, Math.round(window.innerHeight * 0.9))")
        except Exception:
            pass
        _pause(wait, wait + 0.6, should_stop)


def body_text(page, limit=20000):
    try:
        return (page.inner_text("body") or "")[:limit]
    except Exception:
        return ""


# ----------------------------------------------------------------------
# 1. discovery (search results)
# ----------------------------------------------------------------------
_CANDIDATES_JS = r"""
(kind) => {
  const RESERVED = new Set(%RESERVED%);
  const out = []; const seen = new Set();
  const climb = (el) => {
    let cur = el, best = el;
    for (let i = 0; i < 7 && cur && cur.parentElement; i++) {
      cur = cur.parentElement;
      const t = (cur.innerText || '');
      if (t.length > 700) break;
      best = cur;
      if (/(members?|followers?|likes?)\b/i.test(t)) break;
    }
    return best;
  };
  for (const a of document.querySelectorAll('a[href]')) {
    let u;
    try { u = new URL(a.href, location.origin); } catch (e) { continue; }
    if (!/facebook\.com$/.test(u.hostname.replace(/^(www|m|web)\./, ''))) continue;
    const parts = u.pathname.split('/').filter(Boolean);
    let url = null, slug = null;
    if (kind === 'group') {
      if (parts[0] !== 'groups' || !parts[1] || parts[1] === 'feed' || parts[1] === 'discover') continue;
      slug = parts[1]; url = location.origin + '/groups/' + slug + '/';
    } else {
      if (parts.length === 0) continue;
      if (parts[0] === 'profile.php' && u.searchParams.get('id')) {
        slug = u.searchParams.get('id'); url = location.origin + '/profile.php?id=' + slug;
      } else {
        if (RESERVED.has(parts[0].toLowerCase()) || parts.length > 1) continue;
        slug = parts[0]; url = location.origin + '/' + slug;
      }
    }
    if (seen.has(slug.toLowerCase())) {
      continue;
    }
    const name = (a.innerText || '').trim().split('\n')[0];
    if (!name || name.length < 2 || name.length > 120) continue;
    if (/^(profile|cover) photo|^see all|^join|^view/i.test(name)) continue;
    seen.add(slug.toLowerCase());
    const box = climb(a);
    const info = (box.innerText || '').slice(0, 700);
    out.push({url, name, info});
  }
  return out;
}
""".replace("%RESERVED%", str(sorted(_RESERVED)).replace("'", '"'))


def iter_candidates(page, keyword, kind, note=None, should_stop=lambda: False):
    """Open the search results ONCE and yield new candidates
    [{url, name, member_count, private, kind}] as they appear, scrolling
    the results deeper only when everything seen so far was used. Ends
    when Facebook has no more results (5 scrolls without anything new)
    or the user stopped."""
    from urllib.parse import quote

    path = {"group": "groups", "profile": "people"}.get(kind, "pages")
    goto(page, f"{BASE}/search/{path}/?q={quote(keyword)}", note, should_stop)
    seen = set()
    no_growth = 0
    yielded = 0
    while not should_stop():
        try:
            items = page.evaluate(_CANDIDATES_JS, kind) or []
        except Exception:
            items = []
        fresh = []
        for it in items:
            key = it["url"].lower()
            if key in seen:
                continue
            seen.add(key)
            info = it.get("info", "")
            members = None
            m = re.search(
                r"([\d.,]+\s*[KM]?)\s*(?:total\s+)?(members?|followers?)", info, re.I
            )
            if m:
                members = _num(m.group(1))
            fresh.append(
                {
                    "url": it["url"],
                    "name": it["name"],
                    "member_count": members,
                    "private": bool(re.search(r"private group", info, re.I)),
                    "info": info,
                    "kind": kind,
                }
            )
        for cand in fresh:
            _check_stop(should_stop)
            yielded += 1
            yield cand
        if fresh:
            no_growth = 0
        else:
            no_growth += 1
            if no_growth >= 5:
                break
        scroll(page, 1, 1.4, should_stop)
    if yielded == 0:
        snapshot(page, f"search-{kind}-empty", note)


# ----------------------------------------------------------------------
# 2. activity judgement (several posts, not just the first)
# ----------------------------------------------------------------------
_PERMALINK_RE = (
    r"/(?:posts|permalink)/[\w-]+|permalink\.php\?|story\.php\?|/groups/[^/]+/posts/"
)

_FEED_JS = r"""
() => {
  const links = new Set();
  for (const a of document.querySelectorAll('a[href]')) {
    const h = a.getAttribute('href') || '';
    if (/%PERM%/.test(h)) links.add(h.split('?')[0]);
  }
  // One comment button per post. The count is either in its aria-label
  // ("Comment on X's post, 223 comments") or the small number shown next to
  // the comment icon. Facebook removes old posts from the page while you
  // scroll, so posts are remembered across calls (window.__lh).
  window.__lh = window.__lh || {};
  const clean = (t) => (t || '').replace(/\s+/g, ' ').replace(/(Facebook ?){2,}/g, '').replace(/\b[A-Za-z0-9]{5,14}\.com\b/g, '').trim();
  const NUM = /(\d[\d.,]*\s*[KM]?)\s+comments?\b/i;
  const PURE = /^\d[\d.,]*\s*[KM]?$/;
  const OKLAB = /^(leave a comment|comment|comments?)$|comment on .*post|\d[\d.,]*\s*[KM]?\s+comments?\b/i;
  const btns = [];
  const twins = {};
  for (const el of document.querySelectorAll('[aria-label]')) {
    const lab = (el.getAttribute('aria-label') || '').trim();
    if (!lab || lab.length > 140 || !OKLAB.test(lab)) continue;
    if (/^(comment (by|as)|reply|write|view)\b/i.test(lab)) continue;
    btns.push([el, lab]);
  }
  const samples = [];
  for (const [el, lab] of btns) {
    let n = '0';
    const m = NUM.exec(lab);
    if (m) n = m[1];
    else {
      const own = (el.innerText || '').trim();
      const par = el.parentElement ? (el.parentElement.innerText || '').trim() : '';
      if (PURE.test(own)) n = own; else if (PURE.test(par)) n = par;
    }
    // the post container = highest ancestor that holds only this button
    let c = el;
    for (let i = 0; i < 16 && c.parentElement; i++) {
      const p = c.parentElement;
      if (btns.filter(x => p.contains(x[0])).length !== 1) break;
      if (clean(p.innerText).length > 4000) break;
      c = p;
    }
    // Facebook pads every post with the same hidden words, so the first characters
    // are identical on all posts: strip the padding before telling posts apart.
    let key = (lab + ' ' + clean(c.innerText)).slice(0, 400);
    twins[key] = (twins[key] || 0) + 1;  // the same text posted twice is still two posts
    key += '#' + twins[key];
    if (!key) continue;
    window.__lh[key] = n;
    if (samples.length < 4) samples.push(lab + ' | ' + n);
  }
  const counts = Object.values(window.__lh);
  // Fallback: a small element that is exactly "N comments".
  if (counts.length === 0) {
    const t2 = new Set();
    for (const el of document.querySelectorAll('span, div, a')) {
      if (el.childElementCount !== 0) continue;
      const m = /^(\d[\d.,]*\s*[KM]?)\s+comments?$/i.exec((el.innerText || '').trim());
      if (!m) continue;
      const key = Math.round((el.getBoundingClientRect().top + window.scrollY) / 25);
      if (t2.has(key)) continue;
      t2.add(key); counts.push(m[1]);
    }
  }
  const head = (document.body.innerText || '').slice(0, 6000);
  const mem = /([\d.,]+\s*[KM]?)\s+(?:total\s+)?(?:members?|followers?)\b/i.exec(head);
  let name = (document.title || '').replace(/^\(\d+\+?\)\s*/, '').replace(/\s*\|\s*Facebook\s*$/i, '').trim();
  if (!name || /^facebook$/i.test(name)) {
    const h1 = Array.from(document.querySelectorAll('h1')).map(h => (h.innerText || '').trim()).find(t => t.length > 1 && !/^notifications$/i.test(t));
    name = h1 || '';
  }
  return {permalinks: links.size, counts: counts, samples: samples, members: mem ? mem[1] : null, name: name,
          private: /private group/i.test(head)};
}
""".replace("%PERM%", _PERMALINK_RE.replace("/", "\\/"))


def judge(counts, seen, min_comments):
    """Pure rule: is this an ACTIVE community? Returns (ok, why, active, need).

    A post is "active" when it has at least ``thr`` comments
    (thr = max(2, min_comments)). The source passes when at least 5
    posts were seen and at least max(3, 40% of them) are active, so
    one popular post or a few 1-comment posts never qualify."""
    thr = max(2, int(min_comments or 0))
    active = sum(1 for c in counts if c >= thr)
    need = max(3, -(-seen * 2 // 5))
    if seen < 5:
        return (
            False,
            f"only {seen} post(s) seen (at least 5 needed)",
            active,
            need,
        )
    if active < need:
        return (
            False,
            f"only {active} of {seen} posts have {thr}+ comments (need {need})",
            active,
            need,
        )
    return True, "", active, need


def _deep_post_links(page, want=8, rounds=14, note=None, should_stop=lambda: False):
    """Post links on the OPEN source page, found the same way Scrap finds them
    (timestamps are hovered, because Facebook hides the real link until then)."""
    links = []
    idle = 0
    for _ in range(rounds):
        if should_stop():
            break
        try:
            got = page.evaluate(_LINKS_JS) or []
        except Exception:
            got = []
        before = len(links)
        for u in list(got) + _resolve_hover_links(page):
            if u not in links:
                links.append(u)
        if len(links) >= want:
            break
        idle = idle + 1 if len(links) == before else 0
        if idle >= 5:
            break
        scroll(page, 2, 1.4, should_stop)
    return links


def _post_comment_total(page, url, note=None, should_stop=None):
    """How many comments one post has (a light look: no expanding, no saving)."""
    goto(page, url, note, should_stop)
    seen = 0
    for _ in range(8):
        _check_stop(should_stop)
        try:
            seen = int(page.evaluate(_COMMENT_COUNT_JS) or 0)
            data = page.evaluate(_POST_JS, None) or {}
        except Exception:
            data = {}
        shown = _num(str(data.get("expected") or "")) or 0
        if shown or seen:
            return max(shown, seen)
        time.sleep(1.0)
    return seen


def _second_look(page, url, min_comments, seen, note=None, should_stop=lambda: False):
    """The quick feed read could not judge this source (too few posts or comment
    counts it could not read). Look again the way Scrap does and open a few
    posts. Returns {posts, ok, why, active, unsure}."""
    thr = max(2, int(min_comments or 0))
    goto(page, url, note, should_stop)
    wait_feed(page, should_stop=should_stop)
    links = _deep_post_links(page, note=note, should_stop=should_stop)
    total = max(len(links), seen)
    out = {"posts": total, "ok": False, "why": "", "active": 0, "unsure": False}
    if total < 5:
        out["why"] = f"only {total} post(s) could be read (at least 5 needed)"
        out["unsure"] = total <= 1
        snapshot(page, "posts-unreadable", note)
        return out
    sample = links[:4]
    read = active = 0
    for link in sample:
        if should_stop():
            break
        try:
            n = _post_comment_total(page, link, note, should_stop)
        except EngineError as exc:
            if re.search(r"logged out|checkpoint", str(exc), re.I):
                raise
            continue
        read += 1
        if n >= thr:
            active += 1
        if active >= 2:
            break
    out["active"] = active
    if read == 0:
        out["why"] = "posts found but none could be opened"
        out["unsure"] = True
    elif active >= min(2, read):
        out["ok"] = True
    else:
        out["why"] = f"only {active} of {read} opened posts have {thr}+ comments"
    return out


def check_activity(page, url, min_comments, note=None, should_stop=lambda: False):
    """Open a source and judge whether it is an active community (see
    ``judge``). Decides as soon as the evidence is clear so dead
    sources cost only a few seconds. Returns {name, posts, active,
    comments, members, private, ok, why}."""
    res = {
        "name": "",
        "posts": 0,
        "active": 0,
        "comments": 0,
        "members": None,
        "private": False,
        "ok": False,
        "why": "",
        "unsure": False,
    }
    note = note or (lambda m: None)
    goto(page, url, note, should_stop)
    wait_feed(page, should_stop=should_stop)
    thr = max(2, int(min_comments or 0))
    best = None
    for _ in range(9):
        if should_stop():
            break
        try:
            got = page.evaluate(_FEED_JS) or {}
        except Exception:
            got = {}
        counts = [_num(c) or 0 for c in got.get("counts", [])]
        seen = max(len(counts), int(got.get("permalinks") or 0))
        active = sum(1 for c in counts if c >= thr)
        best = {
            "counts": counts,
            "seen": seen,
            "members": got.get("members"),
            "samples": got.get("samples") or [],
            "name": got.get("name") or "",
            "private": bool(got.get("private")),
        }
        if seen >= 5 and judge(counts, seen, min_comments)[0]:
            break  # clearly active
        if seen >= 6 and active == 0:
            break  # clearly dead
        if seen >= 10:
            break
        scroll(page, 1, 1.2, should_stop)
    if not best or (best["seen"] == 0 and best["private"]):
        res["why"] = "private group (posts not visible)" if best else "page was not read"
        res["private"] = bool(best and best["private"])
        res["unsure"] = not best
        return res
    counts = best["counts"]
    seen = best["seen"]
    ok, why, active, _need = judge(counts, seen, min_comments)
    # "Not active" is only believed when the page was really read: enough posts
    # AND a comment count for most of them. Otherwise look again, properly.
    readable = seen >= 5 and len(counts) >= max(3, seen // 2)
    unsure = False
    if not ok and not readable and not should_stop():
        look = _second_look(page, url, min_comments, seen, note, should_stop)
        ok, why, unsure = look["ok"], look["why"], look["unsure"]
        seen, active = look["posts"], look["active"]
        if unsure:
            snapshot(page, "activity-unreadable", note)
    res["unsure"] = unsure
    res.update(
        {
            "name": best["name"],
            "posts": seen,
            "active": active,
            "comments": sum(counts),
            "members": _num(best["members"] or ""),
            "ok": ok,
            "why": why,
        }
    )
    note(
        f"activity {best['name'] or url}: posts={res['posts']} comments per post={counts[:12]} -> {'ACTIVE' if ok else 'skip'}"
    )
    return res


def about_url(url):
    u = (url or "").rstrip("/")
    return f"{u}&sk=about" if "profile.php?" in u else f"{u}/about"


def read_about(page, url, note=None, should_stop=None):
    """Text of the About page ("" when it could not be read)."""
    _pause(2.0, 4.0, should_stop)  # one more page per source: keep the pace calm
    goto(page, about_url(url), note, should_stop)
    wait_ready(page, should_stop=should_stop)
    _pause(should_stop=should_stop)
    try:
        text = page.evaluate(
            "() => { const m = document.querySelector('[role=main]') || document.body;"
            " return (m.innerText || '').slice(0, 6000); }"
        )
    except Exception:
        return ""
    return text if len((text or "").strip()) >= 40 else ""


def check_country(page, target, cand, note=None, should_stop=None):
    """(verdict, why, readable) for one group/page against the asked country."""
    about = read_about(page, cand["url"], note, should_stop)
    verdict, why = geo.judge(target, cand.get("name", ""), cand.get("info", ""), about)
    if not about:
        if verdict != "yes":
            snapshot(page, "about-unreadable", note)
            why = "country not confirmed: the About page could not be read"
    return verdict, why, bool(about)


# ----------------------------------------------------------------------
# 3. join / follow
# ----------------------------------------------------------------------
def _click_button(page, pattern):
    try:
        loc = page.get_by_role("button", name=re.compile(pattern, re.I))
        for i in range(min(loc.count(), 4)):
            b = loc.nth(i)
            if b.is_visible():
                b.click(timeout=5000)
                return True
    except Exception:
        pass
    return False


def join_group(page, url, note=None, should_stop=None):
    """Join a group. Returns "joined", "pending" or "failed"."""
    try:
        goto(page, url, note, should_stop)
        _check_stop(should_stop)
        txt = body_text(page, 4000)
        if re.search(r"\bJoined\b", txt) and not re.search(
            r"\bJoin group\b", txt, re.I
        ):
            return "joined"
        if not _click_button(page, r"^join( group)?$"):
            snapshot(page, "join-no-button", note)
            return "failed"
        _pause(2.5, 4.0, should_stop)
        # Questions dialog: cannot answer on the user's behalf.
        if (
            page.locator(
                'div[role="dialog"] input, div[role="dialog"] textarea'
            ).count()
            > 0
        ):
            _click_button(page, r"^(cancel|close|not now)$")
            return "failed"
        _click_button(page, r"^(submit|done|ok)$")
        _pause(1.5, 2.5, should_stop)
        txt = body_text(page, 4000)
        if re.search(r"Cancel request|Pending", txt, re.I):
            return "pending"
        if re.search(r"\bJoined\b", txt) or re.search(r"Leave group", txt, re.I):
            return "joined"
        snapshot(page, "join-unclear", note)
        return "failed"
    except (EngineError, JobStopped):
        raise
    except Exception:
        return "failed"


def follow_page(page, url, note=None, should_stop=None):
    try:
        goto(page, url, note, should_stop)
        _check_stop(should_stop)
        txt = body_text(page, 4000)
        if re.search(r"\bFollowing\b", txt):
            return True
        if not _click_button(page, r"^follow$"):
            snapshot(page, "follow-no-button", note)
            return False
        _pause(2.0, 3.0, should_stop)
        return bool(re.search(r"\bFollowing\b", body_text(page, 4000)))
    except (EngineError, JobStopped):
        raise
    except Exception:
        return False


def _click_role(page, role, pattern):
    try:
        loc = page.get_by_role(role, name=re.compile(pattern, re.I))
        for i in range(min(loc.count(), 4)):
            el = loc.nth(i)
            if el.is_visible():
                el.click(timeout=5000)
                return True
    except Exception:
        pass
    return False


def leave_group(page, url, note=None):
    """Leave a group (or cancel a pending join request). True when the
    account is no longer a member afterwards."""
    try:
        goto(page, url, note)
        txt = body_text(page, 5000)
        if re.search(r"\bJoin group\b", txt, re.I) and not re.search(
            r"\bJoined\b", txt
        ):
            return True  # not a member already
        if _click_button(page, r"^cancel request$"):
            _pause(1.5, 2.5)
            _click_button(page, r"^(cancel request|confirm|yes)$")
            return True
        if not _click_button(page, r"^joined$"):
            snapshot(page, "leave-no-joined-button", note)
            return False
        _pause(1.0, 1.6)
        if not _click_role(page, "menuitem", r"^leave group$"):
            if not _click_button(page, r"^leave group$"):
                snapshot(page, "leave-no-menu-item", note)
                return False
        _pause(1.2, 2.0)
        _click_button(page, r"^leave( group)?$")  # confirm dialog
        _pause(2.0, 3.0)
        after = body_text(page, 5000)
        if re.search(r"\bJoin group\b", after, re.I):
            return True
        snapshot(page, "leave-unclear", note)
        return False
    except EngineError:
        raise
    except Exception:
        return False


def unfollow_page(page, url, note=None):
    """Unfollow a page. True when no longer following."""
    try:
        goto(page, url, note)
        txt = body_text(page, 5000)
        if re.search(r"\bFollow\b", txt) and not re.search(r"\bFollowing\b", txt):
            return True
        if not _click_button(page, r"^following$"):
            snapshot(page, "unfollow-no-button", note)
            return False
        _pause(1.0, 1.6)
        if not _click_role(page, "menuitem", r"^unfollow"):
            snapshot(page, "unfollow-no-menu-item", note)
            return False
        _pause(1.5, 2.5)
        after = body_text(page, 5000)
        return not re.search(r"\bFollowing\b", after)
    except EngineError:
        raise
    except Exception:
        return False


def delete_source(page, db, source_id, force=False, note=None):
    """Delete a source everywhere. If the account joined/followed it,
    leave/unfollow on Facebook FIRST; only when that worked (or
    ``force``) the records (source, posts, comments, replies, memory)
    are removed. Returns {ok, left, detail}."""
    src = db.get_source_by_id(source_id)
    if src is None:
        return {"ok": False, "left": False, "detail": "source not found"}
    left = False
    if (src.get("status") or "") == "joined" and src.get("url"):
        try:
            if src.get("type") == "group":
                left = leave_group(page, src["url"], note)
            else:
                left = unfollow_page(page, src["url"], note)
        except EngineError as exc:
            if not force:
                return {"ok": False, "left": False, "detail": str(exc)}
        if not left and not force:
            what = "group leave" if src.get("type") == "group" else "page unfollow"
            return {
                "ok": False,
                "left": False,
                "detail": f"could not {what} on Facebook — record kept",
            }
    db.delete_source(source_id)
    try:
        _memory_init(db)
        with db._connect() as conn:
            conn.execute(
                "DELETE FROM source_checks WHERE url=?", (_canon(src.get("url")),)
            )
    except Exception:
        pass
    return {
        "ok": True,
        "left": left,
        "detail": (
            "Left/unfollowed on Facebook and removed the record"
            if left
            else "record removed"
        ),
    }


# ----------------------------------------------------------------------
# 4. feed -> post links
# ----------------------------------------------------------------------
_LINKS_JS = r"""
() => {
  const out = []; const seen = new Set();
  for (const a of document.querySelectorAll('a[href]')) {
    let u; try { u = new URL(a.href, location.origin); } catch (e) { continue; }
    let key = null, url = null;
    let m = /^\/groups\/([^/]+)\/(?:posts|permalink)\/([\w-]+)/.exec(u.pathname);
    if (m) { key = 'g' + m[1] + m[2]; url = location.origin + '/groups/' + m[1] + '/posts/' + m[2] + '/'; }
    if (!m) {
      m = /^\/([^/]+)\/posts\/([\w-]+)/.exec(u.pathname);
      if (m) { key = 'p' + m[1] + m[2]; url = location.origin + '/' + m[1] + '/posts/' + m[2]; }
    }
    if (!m && /^\/(permalink|story)\.php$/.test(u.pathname) && u.searchParams.get('story_fbid')) {
      const id = u.searchParams.get('story_fbid'), o = u.searchParams.get('id') || '';
      key = 's' + id + o; url = location.origin + u.pathname + '?story_fbid=' + id + (o ? '&id=' + o : '');
    }
    if (!key || seen.has(key)) continue;
    seen.add(key); out.push(url);
  }
  return out;
}
"""


_TS_JS = r"""
() => {
  const TIME = /^(\d+\s*[smhdwy]|\d+\s*(sec|min|hr|hour|day|week|month|year)s?( ago)?|just now|yesterday|[A-Z][a-z]{2,8}\s+\d{1,2}(,\s*\d{4})?(\s+at\s+[\d:]+\s*[AP]?M?)?)$/i;
  window.__lhn = window.__lhn || 0;
  const ids = [];
  for (const a of document.querySelectorAll('a')) {
    if (a.dataset.lhDone) continue;
    const t = (a.innerText || '').trim();
    // newer pages scramble the time text; its link is a bare "?__cft__" until the mouse is on it
    const blank = (a.getAttribute('href') || '').indexOf('?__cft__') === 0;
    if (!blank && (!t || t.length > 40 || !TIME.test(t))) continue;
    const c = a.closest('[role="article"]');
    if (c && /^(comment|reply) by /i.test(c.getAttribute('aria-label') || '')) continue;
    const h = a.getAttribute('href') || '';
    if (/\/(posts|permalink)\/|permalink\.php|story\.php/.test(h)) { a.dataset.lhDone = '1'; continue; }
    const r = a.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    // Only hover what is on screen: hovering a whole scrolled feed's
    // timestamps one by one was minutes of dead time per source.
    if (r.bottom < 0 || r.top > window.innerHeight) continue;
    if (!a.dataset.lhTs) a.dataset.lhTs = String(++window.__lhn);
    ids.push(a.dataset.lhTs);
  }
  return ids;
}
"""


def _canon_post_url(href):
    """Canonical post URL from a (possibly long) Facebook link, else None."""
    from urllib.parse import parse_qs, urlparse

    try:
        u = urlparse(href if "://" in href else BASE + href)
    except Exception:
        return None
    path = u.path or ""
    m = re.match(r"^/groups/([^/]+)/(?:posts|permalink)/([\w-]+)", path)
    if m:
        return f"{BASE}/groups/{m.group(1)}/posts/{m.group(2)}/"
    m = re.match(r"^/([^/]+)/posts/([\w-]+)", path)
    if m:
        return f"{BASE}/{m.group(1)}/posts/{m.group(2)}"
    if path in ("/permalink.php", "/story.php"):
        q = parse_qs(u.query)
        fid = (q.get("story_fbid") or [""])[0]
        if fid:
            oid = (q.get("id") or [""])[0]
            return f"{BASE}{path}?story_fbid={fid}" + (f"&id={oid}" if oid else "")
    return None


def _resolve_hover_links(page, max_n=12, should_stop=None):
    """Facebook only puts the real post link on a timestamp when the
    mouse is over it. Hover the timestamps that have no link yet and
    read the link that appears."""
    found = []
    try:
        ids = page.evaluate(_TS_JS) or []
    except Exception:
        return found
    for ident in ids[:max_n]:
        _check_stop(should_stop)
        loc = page.locator(f'a[data-lh-ts="{ident}"]').first
        try:
            loc.hover(timeout=1500)
            href = ""
            # The real link appears on hover; poll briefly and move on
            # as soon as it does instead of a fixed wait per timestamp.
            for _ in range(7):
                href = loc.get_attribute("href") or ""
                if _canon_post_url(href):
                    break
                time.sleep(0.05)
            page.evaluate(
                "(i) => { const a = document.querySelector('a[data-lh-ts=\"' + i + '\"]'); if (a) a.dataset.lhDone = '1'; }",
                ident,
            )
        except Exception:
            continue
        url = _canon_post_url(href)
        if url:
            found.append(url)
    return found


def feed_post_links(
    page, source_url, known, limit, note=None, should_stop=lambda: False,
    progress=None,
):
    """Open a source and return up to ``limit`` NEW post URLs in feed
    order. Already-scraped posts are skipped, so a second Scrap run
    continues where the first one stopped — but the scan is bounded:
    after seeing several times ``limit`` already-known posts with no
    new one, the source is caught up and the run moves on instead of
    scrolling for many minutes (the 15-minute 1/11-sources state).
    ``progress(seen=, new=, known=, round=)`` fires every round so the
    UI shows movement while this source is still being scanned."""
    goto(page, source_url, note, should_stop)
    ordered = []
    seen = set()
    known_seen = 0
    no_growth = 0
    # Bounds, scaled to what was asked for: with limit=20, 80 known
    # posts and no new one proves "caught up"; 160 seen overall caps
    # a feed that keeps yielding mostly-known posts.
    max_known_scan = max(60, limit * 4)
    max_seen_scan = max(120, limit * 8)
    for rnd in range(400):
        if should_stop():
            break
        try:
            links = list(page.evaluate(_LINKS_JS) or [])
        except Exception:
            links = []
        before = len(seen)
        for u in links:
            if u in seen:
                continue
            seen.add(u)
            if u in known:
                known_seen += 1
                continue
            ordered.append(u)
        if len(ordered) < limit:
            # Hover only enough timestamps to fill the request (plus a
            # small buffer for known ones), never a fixed dozen.
            hover_cap = min(12, (limit - len(ordered)) + 4)
            for u in _resolve_hover_links(
                    page, max_n=hover_cap, should_stop=should_stop):
                if u in seen:
                    continue
                seen.add(u)
                if u in known:
                    known_seen += 1
                    continue
                ordered.append(u)
                if len(ordered) >= limit:
                    break
        if progress is not None:
            try:
                progress(seen=len(seen), new=len(ordered),
                         known=known_seen, round=rnd)
            except Exception:
                pass
        if len(ordered) >= limit:
            break
        if not ordered and known_seen >= max_known_scan:
            if note:
                note(
                    f"feed caught up: {known_seen} already-saved posts "
                    f"seen, no new post in the first {len(seen)}")
            break
        if len(seen) >= max_seen_scan:
            if note:
                note(
                    f"feed scan capped at {len(seen)} post links seen "
                    f"({len(ordered)} new) — moving on")
            break
        no_growth = no_growth + 1 if len(seen) == before else 0
        if rnd % 5 == 0 and note:
            note(
                f"feed scroll {rnd}: {len(seen)} post links seen, {len(ordered)} new, {len(known)} already saved"
            )
        if no_growth >= 6:
            break
        # One scroll, then wait only until new links actually render
        # (poll), with a calm minimum and a bounded maximum — the old
        # fixed two-scroll pause cost ~3.4s even when the feed had
        # already loaded.
        try:
            page.evaluate(
                "window.scrollBy(0, Math.round(window.innerHeight * 0.9))")
        except Exception:
            pass
        waited = 0.0
        while waited < 2.8:
            _check_stop(should_stop)
            step = 0.4
            _pause(step, step + 0.2, should_stop)
            waited += step + 0.1
            if waited < 0.8:
                continue
            try:
                now_links = page.evaluate(_LINKS_JS) or []
            except Exception:
                now_links = []
            if any(u not in seen for u in now_links):
                break
    if not ordered and not seen:
        snapshot(page, "feed-no-links", note)
    return ordered[:limit]


# ----------------------------------------------------------------------
# 5. one post -> full data
# ----------------------------------------------------------------------
_EXPAND_JS = r"""
() => {
  const pats = [/view (\d+ )?more comments?/i, /view previous comments?/i, /more comments?$/i,
                /view (all )?\d+ repl(y|ies)/i, /^\d+ repl(y|ies)$/i, /view more repl(y|ies)/i, /^see more$/i];
  let clicked = 0;
  for (const el of document.querySelectorAll('div[role="button"], span[role="button"], a[role="button"]')) {
    const t = (el.innerText || '').trim();
    if (!t || t.length > 60) continue;
    if (pats.some(p => p.test(t))) {
      const r = el.getBoundingClientRect();
      if (r.width === 0 || r.height === 0) continue;
      try { el.click(); clicked++; } catch (e) {}
      if (clicked >= 6) break;
    }
  }
  return clicked;
}
"""

_POST_JS = r"""
(pid) => {
  const NOISE = /^(facebook|like|reply|share|edited|author|top fan|follow|·|\.|admin|moderator|most relevant|all comments|newest|write a comment.*|see translation|see original|rate this translation|hide|reactions?)$/i;
  // A post opened in a dialog sits on top of the group feed: read ONLY the
  // dialog, never the posts and comments behind it.
  const dlgs = Array.from(document.querySelectorAll('[role="dialog"]'));
  const dlgTop = dlgs.filter(d => /['\u2019]s (post|photo|video|reel)\b/i.test((d.querySelector('h2, h1') || {}).innerText || '')).pop()
    || dlgs.filter(d => /comment as /i.test(d.innerText || '')).pop() || null;
  const arts = Array.from((dlgTop || document).querySelectorAll('[role="article"]'));
  const isC = a => /^(comment|reply) by /i.test(a.getAttribute('aria-label') || '');
  const main = arts.find(a => !isC(a) && !a.closest('[role="article"][aria-label]')) || null;
  const leaf = (root, skipName) => {
    const parts = [];
    for (const d of root.querySelectorAll('div[dir="auto"], span[dir="auto"]')) {
      if (d.closest('a') || d.querySelector('div[dir="auto"]')) continue;
      if (d.closest('[role="button"]')) continue;
      const t = (d.innerText || '').trim();
      if (!t || NOISE.test(t) || t === skipName) continue;
      if (parts.length && parts[parts.length - 1] === t) continue;
      parts.push(t);
    }
    return parts.join('\n');
  };
  const person = (root, name) => {
    for (const a of root.querySelectorAll('a[href]')) {
      const t = (a.innerText || '').trim();
      const h = a.getAttribute('href') || '';
      if (!t || /\/(comment|reactions|posts|permalink)/.test(h) && t !== name) continue;
      if (name ? t === name : true) {
        let u; try { u = new URL(a.href, location.origin); } catch (e) { return ''; }
        const keep = u.pathname === '/profile.php' ? 'profile.php?id=' + u.searchParams.get('id') : u.pathname.replace(/^\//, '');
        return location.origin + '/' + keep;
      }
    }
    return '';
  };
  let post = {text: '', author: '', author_url: ''};
  if (main) {
    const head = main.querySelector('h2 a, h3 a, h4 a, strong a');
    post.author = head ? (head.innerText || '').trim() : '';
    post.author_url = head ? person(main, post.author) : '';
    const mainOnly = main.cloneNode(true);
    mainOnly.querySelectorAll('[role="article"]').forEach(n => n.remove());
    const msg = mainOnly.querySelector('[data-ad-preview="message"]');
    post.text = msg ? (msg.innerText || '').trim() : leaf(mainOnly, post.author);
  }
  // Fallback: Facebook often opens a post inside a dialog (or without a
  // plain post article). Find author + text from the page structure.
  if (!post.text || !post.author) {
    const scope = dlgTop || document.querySelector('[role="main"]') || document.body;
    const inC = el => { const x = el.closest('[role="article"]'); return !!x && isC(x); };
    const firstC = arts.find(isC) || null;
    const before = el => !firstC || !!(firstC.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_PRECEDING);
    let titleName = '';
    const tEl = scope.querySelector('h1, h2');
    const tm = tEl ? /^(.+?)['’]s (post|photo|video|reel)$/i.exec((tEl.innerText || '').trim()) : null;
    if (tm) titleName = tm[1].trim();
    if (!post.author) {
      for (const a of scope.querySelectorAll('a[href]')) {
        const t = (a.innerText || '').trim();
        const h = a.getAttribute('href') || '';
        if (!t || t.length > 80 || inC(a) || !before(a)) continue;
        if (/\/groups\//.test(h) && !/\/user\//.test(h)) continue;
        if (/\/(posts|permalink|photo|videos|reel|hashtag)\b|^#|l\.facebook|\/share/.test(h)) continue;
        let u; try { u = new URL(a.href, location.origin); } catch (e) { continue; }
        post.author = t;
        post.author_url = u.origin + u.pathname + (u.pathname === '/profile.php' ? '?id=' + u.searchParams.get('id') : '');
        break;
      }
      if (!post.author && titleName) post.author = titleName;
    }
    if (!post.text) {
      const msg = scope.querySelector('[data-ad-preview="message"]');
      if (msg && !inC(msg)) post.text = (msg.innerText || '').trim();
    }
    if (!post.text) {
      const TIME = /^(\d+\s*[smhdwy]|\d+\s*(sec|min|hr|hour|day|week|month|year)s?( ago)?|just now|yesterday|[A-Z][a-z]{2,8}\s+\d{1,2}(,\s*\d{4})?(\s+at\s+[\d:]+\s*[AP]?M?)?|[\d.,]+\s*[KM]?)$/i;
      const parts = [];
      for (const d of scope.querySelectorAll('div[dir="auto"], span[dir="auto"]')) {
        if (d.closest('a') || d.closest('[role="button"]') || d.querySelector('div[dir="auto"]')) continue;
        if (inC(d) || !before(d)) continue;
        const t = (d.innerText || '').trim();
        if (!t || NOISE.test(t) || TIME.test(t) || t === post.author || /see original|rate this translation/i.test(t) || /['’]s (post|photo|video)$/i.test(t) || /^comment as /i.test(t)) continue;
        if (parts.length && parts[parts.length - 1] === t) continue;
        parts.push(t);
      }
      post.text = parts.join('\n').slice(0, 6000);
    }
  }
  const comments = [];
  for (const a of arts) {
    if (!isC(a)) continue;
    const label = a.getAttribute('aria-label') || '';
    const isReply = /^reply by /i.test(label);
    const t = /(\d+\s*(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|weeks?|wks?|months?|years?|yrs?|[smhdwy])\s*ago|an?\s+(?:minute|hour|day|week|month|year)\s+ago|yesterday|just now|[A-Z][a-z]{2,8}\s+\d{1,2}(?:,\s*\d{4})?(?:\s+at\s+[\d:]+\s*[AP]M)?)\s*$/.exec(label);
    const label_time = t ? t[1] : '';
    let head = label.replace(/^(comment|reply) by /i, '');
    if (label_time) head = head.slice(0, head.length - label_time.length).trim();
    head = head.replace(/\s+to\s+.+?'s?\s+comment$/i, '').trim();
    const name = head;
    // Round 3 (seen on the real page): the comment's timestamp link already holds the ids -
    // .../posts/<post>/?comment_id=<id>  and, for a reply, &reply_comment_id=<id>.
    let cid = '', rid = '';
    for (const l of a.querySelectorAll('a[href*="comment_id="]')) {
      if (l.closest('[role="article"]') !== a) continue;
      const h = l.getAttribute('href') || '';
      const m1 = /[?&]comment_id=(\d+)/.exec(h);
      const m2 = /[?&]reply_comment_id=(\d+)/.exec(h);
      if (m1) { cid = m1[1]; rid = m2 ? m2[1] : ''; break; }
    }
    comments.push({isReply, name, url: person(a, name), time: label_time, text: leaf(a, name), cid, rid});
  }
  const rootEl = dlgTop || main || document.body;
  const cm = /(\d[\d.,]*\s*[KM]?)\s+comments?\b/i.exec(rootEl.innerText || '');
  let expected = cm ? cm[1] : null;
  if (!expected) {
    for (const el of rootEl.querySelectorAll('[aria-label]')) {
      if (!/^(leave a comment|comment)$/i.test((el.getAttribute('aria-label') || '').trim())) continue;
      const own = (el.innerText || '').trim();
      const par = el.parentElement ? (el.parentElement.innerText || '').trim() : '';
      const pure = /^\d[\d.,]*\s*[KM]?$/;
      if (pure.test(own)) { expected = own; break; }
      if (pure.test(par)) { expected = par; break; }
    }
  }
  // Guard: the post we read must be the one that was asked for. When the
  // dialog did not render, `main` can be some OTHER post from the feed
  // behind it - its links then never mention the requested post id.
  const owner = dlgTop || main;
  const ownsId = !pid || !owner || !!owner.querySelector('a[href*="' + pid + '"]');
  return {post, comments, expected: expected, articles: arts.length, ownsId, hasDialog: !!dlgTop};
}
"""

_UNITS = {
    "s": "seconds",
    "sec": "seconds",
    "second": "seconds",
    "m": "minutes",
    "min": "minutes",
    "minute": "minutes",
    "h": "hours",
    "hr": "hours",
    "hour": "hours",
    "d": "days",
    "day": "days",
    "w": "weeks",
    "wk": "weeks",
    "week": "weeks",
    "month": "months",
    "y": "years",
    "yr": "years",
    "year": "years",
}


def approx_time(label, base):
    """Relative label ("3 days ago", "5d", "yesterday") -> approximate ISO."""
    t = (label or "").strip().lower()
    if not t:
        return None
    if t in ("just now",):
        return _iso(base)
    if t == "yesterday":
        return _iso(base - timedelta(days=1))
    m = re.match(r"(\d+|an?)\s*([a-z]+?)s?(?:\s+ago)?$", t)
    if not m:
        return None
    n = 1 if m.group(1) in ("a", "an") else int(m.group(1))
    unit = _UNITS.get(m.group(2))
    if not unit:
        return None
    if unit == "months":
        return _iso(base - timedelta(days=30 * n))
    if unit == "years":
        return _iso(base - timedelta(days=365 * n))
    return _iso(base - timedelta(**{unit: n}))


_SCROLL_ALL_JS = r"""
() => {
  let moved = false;
  for (const el of document.querySelectorAll('div')) {
    const cs = getComputedStyle(el);
    if (/(auto|scroll)/.test(cs.overflowY) && el.scrollHeight > el.clientHeight + 80) {
      const before = el.scrollTop;
      el.scrollTop = el.scrollHeight;
      if (el.scrollTop !== before) moved = true;
    }
  }
  window.scrollTo(0, document.body.scrollHeight);
  return moved;
}
"""


_COMMENT_COUNT_JS = (
    "() => document.querySelectorAll('[role=\"article\"][aria-label^=\"Comment by\"], "
    "[role=\"article\"][aria-label^=\"Reply by\"]').length"
)


def too_small(old_n, data):
    """A fresh read that holds far fewer comments than we already have must never
    replace the old snapshot (Facebook sometimes loads only part of the page)."""
    if data["expected"] and data["got"] < data["expected"] * 0.7 and old_n <= data["expected"]:
        return True
    return old_n >= 4 and data["got"] < old_n * 0.5


# ----------------------------------------------------------------------
# likers / reactors of one post (capped, deduped, best-effort)
# ----------------------------------------------------------------------
REACTORS_CAP_DEFAULT = 30
REACTORS_CAP_MAX = 50

# Open the reactions list ONLY via its summary/link. The Like/React
# button itself is never clicked (that would react as the account).
_REACT_OPEN_JS = r"""
() => {
  const seen = (e) => { const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && (!e.closest('[aria-hidden="true"]')); };
  const cands = [];
  for (const e of document.querySelectorAll('a[href*="/reactions"], [role="button"][aria-label], a[aria-label]')) {
    if (!seen(e)) continue;
    const lab = (e.getAttribute('aria-label') || '').trim();
    const href = e.getAttribute('href') || '';
    if (/^(like|love|haha|wow|sad|angry|care|react)\b/i.test(lab)) continue;
    if (/\/reactions\b/.test(href) || /reactions?\b/i.test(lab)
        || /see who reacted|people who reacted/i.test(lab)) cands.push(e);
  }
  if (!cands.length) return false;
  cands[0].click();
  return true;
}
"""

_REACT_LIST_JS = r"""
() => {
  const RESERVED = new Set(%RESERVED%);
  const dlgs = Array.from(document.querySelectorAll('[role="dialog"]'));
  const dlg = dlgs.filter(d => /reaction|like|love|all/i.test((d.innerText || '').slice(0, 200))).pop()
    || dlgs.pop() || null;
  if (!dlg) return null;
  const out = [];
  for (const a of dlg.querySelectorAll('a[href]')) {
    let u; try { u = new URL(a.href, location.origin); } catch (e) { continue; }
    if (!/facebook\.com$/.test(u.hostname.replace(/^(www|m|web)\./, ''))) continue;
    const parts = u.pathname.split('/').filter(Boolean);
    let url = null;
    if (parts[0] === 'profile.php' && u.searchParams.get('id')) {
      url = location.origin + '/profile.php?id=' + u.searchParams.get('id');
    } else if (parts.length === 1 && !RESERVED.has(parts[0].toLowerCase())) {
      url = location.origin + '/' + parts[0];
    } else continue;
    const name = (a.innerText || '').trim().split('\n')[0];
    if (!name || name.length < 2 || name.length > 80) continue;
    if (/^(all|like|love|haha|wow|sad|angry|care|add friend|follow|message)$/i.test(name)) continue;
    out.push({name, profile_url: url});
  }
  // scroll the dialog list so more reactors load (bounded by caller)
  let moved = false;
  for (const el of dlg.querySelectorAll('div')) {
    const cs = getComputedStyle(el);
    if (/(auto|scroll)/.test(cs.overflowY) && el.scrollHeight > el.clientHeight + 40) {
      const before = el.scrollTop;
      el.scrollTop = el.scrollHeight;
      if (el.scrollTop !== before) moved = true;
    }
  }
  return {rows: out, moved};
}
""".replace("%RESERVED%", str(sorted(_RESERVED)).replace("'", '"'))


def clean_reactors(rows, cap, exclude_urls=()):
    """Dedupe (by profile link), drop excluded people (post author and
    commenters already captured), cap the list. Pure; order kept."""
    cap = max(0, min(int(cap or 0), REACTORS_CAP_MAX))
    excluded = {(u or "").strip().lower().rstrip("/") for u in exclude_urls or ()}
    out, seen = [], set()
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        url = (r.get("profile_url") or r.get("author_url") or "").strip()
        name = (r.get("name") or r.get("author_name") or "").strip()
        key = url.lower().rstrip("/")
        if not url or not name or key in seen or key in excluded:
            continue
        seen.add(key)
        out.append({"name": name, "profile_url": url,
                    "reaction": (r.get("reaction") or "").strip()})
        if len(out) >= cap:
            break
    return out


def extract_reactors(page, cap=REACTORS_CAP_DEFAULT, note=None,
                     should_stop=None, exclude_urls=()):
    """Best-effort likers/reactors of the OPEN post, capped + deduped.
    Never raises (except JobStopped) and never clicks Like/React: when
    Facebook shows no reactions summary/list, returns []."""
    cap = max(0, min(int(cap or 0), REACTORS_CAP_MAX))
    if cap == 0:
        return []
    rows = []
    try:
        _check_stop(should_stop)
        if not page.evaluate(_REACT_OPEN_JS):
            return []
        idle = 0
        for _ in range(8):
            _check_stop(should_stop)
            _pause(0.7, 1.1, should_stop)
            got = page.evaluate(_REACT_LIST_JS)
            if not got:
                idle += 1
                if idle >= 2:
                    break
                continue
            before = len(clean_reactors(rows, cap, exclude_urls))
            rows.extend(got.get("rows") or [])
            now = len(clean_reactors(rows, cap, exclude_urls))
            if now >= cap:
                break
            idle = idle + 1 if now == before and not got.get("moved") else 0
            if idle >= 2:
                break
    except JobStopped:
        raise
    except Exception:
        pass
    finally:
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
    out = clean_reactors(rows, cap, exclude_urls)
    if note and out:
        note(f"reactors captured: {len(out)} (cap {cap})")
    return out


def extract_post(page, url, note=None, should_stop=None, reactors_cap=REACTORS_CAP_DEFAULT):
    """Open one post and return its full data (comments in the order
    Facebook shows them, replies under their comment). Raises
    EngineError when the page cannot be read at all."""
    goto(page, url, note, should_stop)
    collected = _now()

    def _comment_count() -> int:
        try:
            return int(page.evaluate(_COMMENT_COUNT_JS) or 0)
        except Exception:
            return 0

    def _wait_count_change(before: int, min_wait: float,
                           max_wait: float) -> int:
        """Wait until the loaded comment count changes (bounded, with
        a calm minimum) instead of a fixed pause per expand/scroll."""
        waited = 0.0
        count = before
        while waited < max_wait:
            _check_stop(should_stop)
            time.sleep(0.25)
            waited += 0.25
            count = _comment_count()
            if waited >= min_wait and count != before:
                break
        return count

    idle = 0
    for _ in range(40):
        _check_stop(should_stop)
        before = _comment_count()
        try:
            n = page.evaluate(_EXPAND_JS) or 0
        except Exception:
            n = 0
        if n == 0:
            # Posts opened in a dialog scroll inside the dialog, not the
            # window: scroll every scrollable box so lazy comments load.
            try:
                page.evaluate(_SCROLL_ALL_JS)
            except Exception:
                pass
            seen = _wait_count_change(before, 0.5, 1.2)
            if seen > before:
                idle = 0
                continue
            idle += 1
            # Comments load lazily: with none on screen yet, wait
            # longer before giving up (5 stable checks, ~9s bounded).
            if idle >= 2 and (seen > 0 or idle >= 5):
                break
        else:
            idle = 0
            _wait_count_change(before, 0.5, 2.0)
    try:
        m_id = re.search(r"/(?:posts|permalink)/(\d+)", url) or re.search(r"story_fbid=(\d+)", url)
        got = page.evaluate(_POST_JS, m_id.group(1) if m_id else None) or {}
    except Exception as exc:  # noqa: BLE001
        raise EngineError(f"could not read the post: {exc}") from exc
    if got.get("ownsId") is False:
        # Never save another post's text under this post's URL.
        snapshot(page, "post-wrong-content", note)
        raise EngineError("the page did not show the requested post (read a different post) - skipped")
    post = got.get("post") or {}
    out_comments = []
    for c in got.get("comments") or []:
        item = {
            "author_name": c.get("name") or "",
            "author_url": c.get("url") or "",
            "text": c.get("text") or "",
            "posted_at": approx_time(c.get("time"), collected),
            "posted_at_label": c.get("time") or "",
            # the comment's / reply's OWN id (a reply also knows its parent comment's id)
            "fb_comment_id": c.get("rid") or c.get("cid") or "",
            "fb_parent_comment_id": (c.get("cid") or "") if c.get("rid") else "",
        }
        if c.get("isReply") and out_comments:
            out_comments[-1].setdefault("replies", []).append(item)
        else:
            item["replies"] = []
            out_comments.append(item)
    got_total = sum(1 + len(c.get("replies") or []) for c in out_comments)
    expected = _num(got.get("expected") or "") or 0
    if not post.get("text") and not out_comments:
        snapshot(page, "post-empty", note)
        raise EngineError("post page did not show any post or comments")
    if note:
        note(
            f"post {url}: {got_total} comments+replies captured, Facebook shows {expected or '?'}"
        )
    if expected and got_total < max(1, int(expected * 0.5)):
        snapshot(page, "post-few-comments", note)
    exclude = [post.get("author_url") or ""]
    for c in out_comments:
        exclude.append(c.get("author_url") or "")
        exclude += [r.get("author_url") or "" for r in c.get("replies") or []]
    reactors = extract_reactors(page, reactors_cap, note, should_stop, exclude)
    return {
        "post_url": url,
        "author_name": post.get("author") or "",
        "author_url": post.get("author_url") or "",
        "text": post.get("text") or "",
        "comments": out_comments,
        "reactors": reactors,
        "collected_at": _iso(collected),
        "expected": expected,
        "got": got_total,
    }


# ----------------------------------------------------------------------
# jobs (same signature the agent's job thread already calls)
# ----------------------------------------------------------------------
def _safe_point(job):
    """A SAFE point (between two posts, nothing half-done): let queued
    higher-priority browser work (Inbox send / reply / read) run now.
    The agent puts a callable in job["yield_fn"]; without one this does
    nothing (tests, direct runs)."""
    fn = (job or {}).get("yield_fn")
    if callable(fn):
        try:
            fn()
        except Exception:  # noqa: BLE001 - never break a scrape over a yield
            pass


def _note_fn(note):
    return note if callable(note) else (lambda *_a, **_k: None)


def _finish(db, job_id, status, message, **extra):
    db.update_job(
        job_id, status=status, finished_at=_iso(_now()), message=message, **extra
    )


def _fail(db, job_id, message):
    db.update_job(
        job_id,
        status="failed",
        finished_at=_iso(_now()),
        error=str(message),
        message=str(message),
    )


def _canon(url):
    return (url or "").strip().lower().rstrip("/")


def _source_known(db, url):
    row = db.get_source_by_url(url)
    if row is not None:
        return True
    row = (
        db.get_source_by_url(url.rstrip("/"))
        if url.endswith("/")
        else db.get_source_by_url(url + "/")
    )
    return row is not None


_MEMORY_DAYS = 14


def _memory_init(db):
    with db._connect() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS source_checks ("
            "url TEXT PRIMARY KEY, verdict TEXT, reason TEXT, checked_at TEXT)"
        )


def _remember(db, url, verdict, reason):
    try:
        _memory_init(db)
        with db._connect() as conn:
            conn.execute(
                "INSERT INTO source_checks (url, verdict, reason, checked_at) VALUES (?,?,?,?) "
                "ON CONFLICT(url) DO UPDATE SET verdict=excluded.verdict, reason=excluded.reason, "
                "checked_at=excluded.checked_at",
                (_canon(url), verdict, reason, _iso(_now())),
            )
    except Exception:
        pass


def _recently_rejected(db, url, country=""):
    """Reason string when this URL was judged unfit in the last 14 days."""
    try:
        _memory_init(db)
        with db._connect() as conn:
            row = conn.execute(
                "SELECT * FROM source_checks WHERE url=?", (_canon(url),)
            ).fetchone()
        # a "wrong country" rejection only counts for a search for that same country
        wanted = {"rejected-v2"} | ({f"not-in:{country}"} if country else set())
        if not row or row["verdict"] not in wanted:
            return None
        age = _now() - datetime.fromisoformat(row["checked_at"])
        return row["reason"] if age < timedelta(days=_MEMORY_DAYS) else None
    except Exception:
        return None


def _hint_score(cand):
    """Cheap ranking from the search card: busy groups first."""
    info = cand.get("info", "")
    score = 0
    m = re.search(r"(\d+)\+?\s*posts?\s+(?:a|per)\s+day", info, re.I)
    if m:
        score += 1000 + min(int(m.group(1)), 500)
    elif re.search(r"posts?\s+(?:a|per)\s+week", info, re.I):
        score += 300
    return score + min(cand.get("member_count") or 0, 200000) / 1000.0


def _batches(it, size):
    batch = []
    for item in it:
        batch.append(item)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


UNREADABLE_LIMIT = 15


def _variants(keyword, country="", kind="group"):
    """Search phrasings: Facebook shows a limited result list per
    phrase, so rephrasing reaches different groups. With a country the
    big cities are searched too: that finds far more local groups."""
    kw = topic = keyword.strip()
    key = geo.resolve(country)
    if key and key not in geo.mentions(kw, key):
        kw = f"{kw} {country.strip()}"
    if kind == "profile":
        # People search: group/community phrasings find nobody; topic
        # variants that a stock-market profile would carry in its name/bio.
        return [kw, f"{topic} trader", f"{topic} investor",
                f"{topic} analyst"] + [f"{topic} {city}" for city in geo.cities(key)]
    return [
        kw,
        f"{kw} group",
        f"{kw} community",
        f"{kw} discussion",
        f"{kw} forum",
        f"{kw} traders",
    ] + [f"{topic} {city}" for city in geo.cities(key)]


def run_collect(worker, page, db, job, should_stop, note=None):
    import uuid

    job_id = job["id"]
    note = _note_fn(note)
    work = None
    saved, rejected, checked = [], [], 0
    counts = {"already": 0, "remembered": 0, "few_members": 0, "inactive": 0,
              "private": 0, "join_failed": 0, "other_country": 0, "country_unknown": 0}
    try:
        keyword = (job.get("keyword") or "").strip()
        if not keyword:
            return _fail(db, job_id, "keyword missing")
        country = (job.get("country") or "").strip()
        target = geo.resolve(country)
        kind_arg = (job.get("type") or "group").lower()
        kinds = (
            ["group", "page", "profile"]
            if kind_arg == "all"
            else ["group", "page"]
            if kind_arg == "both"
            else [kind_arg if kind_arg in ("group", "page", "profile") else "group"]
        )
        want = max(1, int(job.get("max_new") or 5))
        min_comments = int(job.get("min_comments") or 0)
        min_members = int(job.get("min_members") or 0)
        join = job.get("join") is not False
        account_id = job.get("account_id") or ""
        # Quiet groups are kept too when asked: their MEMBERS can be read later (members_engine).
        accept_quiet = bool(job.get("accept_quiet"))
        members_query = (job.get("members_query") or "").strip()
        try:
            # Second tab judges candidates, so the search tab keeps
            # its scroll position and never has to be reloaded.
            work = page.context.new_page()
        except Exception as exc:  # noqa: BLE001
            return _fail(db, job_id, f"could not open a work tab: {exc}")
        stopped = False

        def publish_progress(message="finding groups/pages/profiles"):
            # Checked must move live for every candidate, including
            # already-saved / remembered ones. Previously only
            # reject/save wrote progress, so All accounts could sit
            # at "0 checked, 0 found" while search was working.
            db.update_job(
                job_id, posts_processed=checked, new_posts=len(saved),
                message=message,
                result={"sources": saved, "rejected": rejected})

        def reject(c, why, key, remember=True):
            counts[key] += 1
            if remember and key in ("inactive", "few_members", "private"):
                _remember(db, c["url"], "rejected-v2", why)
            if len(rejected) < 150:
                rejected.append(
                    {
                        "name": c.get("name") or c["url"],
                        "url": c["url"],
                        "type": c["kind"],
                        "memberCount": c.get("member_count"),
                        "why": why,
                    }
                )
            note(f"skip {c.get('name') or c['url']}: {why}")
            db.update_job(
                job_id,
                posts_processed=checked,
                new_posts=len(saved),
                result={"sources": saved, "rejected": rejected},
            )

        unreadable = 0
        recheck = bool(job.get("recheck"))
        _memory_init(db)
        tried = set()
        for kind in kinds:
            for phrase in _variants(keyword, country, kind):
                if stopped or len(saved) >= want:
                    break
                note(f"{kind}s search: {phrase}")
                publish_progress()
                for batch in _batches(
                    iter_candidates(page, phrase, kind, note, should_stop), 12
                ):
                    if stopped or len(saved) >= want:
                        break
                    batch.sort(key=_hint_score, reverse=True)
                    for cand in batch:
                        if len(saved) >= want:
                            break
                        if should_stop():
                            stopped = True
                            break
                        url = cand["url"]
                        if url.lower() in tried:
                            continue
                        tried.add(url.lower())
                        checked += 1
                        publish_progress()
                        if _source_known(db, url):
                            counts["already"] += 1
                            continue
                        if not recheck:
                            old = _recently_rejected(db, url, target)
                            if old:
                                counts["remembered"] += 1
                                note(f"skip (seen before, {old}): {cand['name']}")
                                continue
                        if target:
                            wrong = geo.name_conflict(target, cand.get("name", ""))
                            if wrong:  # no need to even open it
                                reject(cand, wrong, "other_country", remember=False)
                                continue
                        members = cand.get("member_count")
                        if members is not None and members < min_members:
                            reject(
                                cand,
                                f"only {members} members (need {min_members})",
                                "few_members",
                            )
                            continue
                        if not accept_quiet and re.search(
                            r"posts?\s+(a|per)\s+(month|year)|no posts",
                            cand.get("info", ""),
                            re.I,
                        ):
                            reject(
                                cand,
                                "group is less active per the search card",
                                "inactive",
                            )
                            continue
                        if cand.get("private"):
                            reject(
                                cand,
                                "private group: posts are not visible without joining",
                                "private",
                            )
                            continue
                        act = check_activity(work, url, min_comments, note, should_stop)
                        if act["name"]:
                            cand["name"] = act["name"]
                        members = members if members is not None else act.get("members")
                        cand["member_count"] = members
                        if members is not None and members < min_members:
                            reject(
                                cand,
                                f"only {members} members (need {min_members})",
                                "few_members",
                            )
                            continue
                        unreadable = unreadable + 1 if act.get("unsure") else 0
                        if unreadable >= UNREADABLE_LIMIT:
                            return _fail(
                                db,
                                job_id,
                                f"Stopped: {unreadable} sources in a row could not be read. Facebook may be "
                                "limiting this account or showing a different page. Check the agent's "
                                f"Facebook window before trying again. {len(saved)} sources saved.",
                            )
                        quiet = False
                        if not act["ok"]:
                            if not accept_quiet or act.get("private"):
                                reject(cand, act["why"], "inactive", remember=not act.get("unsure"))
                                continue
                            quiet = True
                            note(f"quiet {kind} kept: {cand['name']} - {act['why']}")
                        if target:  # last check before saving/joining: proof of the country
                            verdict, why, readable = check_country(work, target, cand, note, should_stop)
                            if verdict != "yes":
                                key = "other_country" if verdict == "other" else "country_unknown"
                                reject(cand, why, key, remember=False)
                                if readable:
                                    _remember(db, url, f"not-in:{target}", why)
                                continue
                            note(f"country confirmed for {cand['name']}: {why}")
                        status = "not-joined"
                        if join:
                            if kind == "group":
                                r = join_group(work, url, note, should_stop)
                                if r == "failed":
                                    reject(cand, "could not join", "join_failed")
                                    continue
                                status = "joined" if r == "joined" else "not-joined"
                                if r == "pending":
                                    note(
                                        f"join request pending (admin approval): {cand['name']}"
                                    )
                            else:
                                status = (
                                    "joined"
                                    if follow_page(work, url, note, should_stop)
                                    else "not-joined"
                                )
                        sid = uuid.uuid4().hex
                        db.upsert_source(
                            sid,
                            cand["name"],
                            kind,
                            url,
                            members,
                            status,
                            account_id or None,
                        )
                        if members_query:
                            db.set_source_members_query(sid, members_query)
                        saved.append(
                            {
                                "id": sid,
                                "name": cand["name"],
                                "type": kind,
                                "url": url,
                                "memberCount": members,
                                "status": status,
                                "quiet": quiet,
                            }
                        )
                        note(f"saved {kind}: {cand['name']} ({status})")
                        db.update_job(
                            job_id,
                            posts_processed=checked,
                            new_posts=len(saved),
                            result={"sources": saved, "rejected": rejected},
                        )
                    if should_stop():
                        stopped = True
                if should_stop():
                    stopped = True
        msg = (
            f"{len(saved)} sources saved (need {want}). Checked {checked}: "
            f"{counts['already']} already saved, {counts['remembered']} rejected before, {counts['few_members']} too few members, "
            f"{counts['inactive']} inactive, {counts['private']} private, {counts['join_failed']} join failed"
        )
        if target:
            msg += (
                f", {counts['other_country']} from another country, "
                f"{counts['country_unknown']} country not confirmed"
            )
        if len(saved) < want and not stopped:
            msg += ". Search results exhausted"
        _finish(
            db,
            job_id,
            "stopped" if stopped else "done",
            msg,
            posts_processed=checked,
            new_posts=len(saved),
            result={"sources": saved, "rejected": rejected, "counts": counts},
        )
    except JobStopped:
        _finish(db, job_id, "stopped",
                f"Stopped. {len(saved)} sources saved, {checked} checked.",
                posts_processed=checked, new_posts=len(saved),
                result={"sources": saved, "rejected": rejected, "counts": counts})
    except EngineError as exc:
        if should_stop():
            _finish(db, job_id, "stopped", f"Stopped. {len(saved)} sources saved, {checked} checked.",
                    posts_processed=checked, new_posts=len(saved),
                    result={"sources": saved, "rejected": rejected, "counts": counts})
        else:
            _fail(db, job_id, exc)
    except Exception as exc:  # noqa: BLE001
        _fail(db, job_id, exc)
    finally:
        if work is not None:
            try:
                work.close()
            except Exception:
                pass


def _reactors_cap(job) -> int:
    try:
        return max(0, min(int((job or {}).get("reactors_cap", REACTORS_CAP_DEFAULT)),
                          REACTORS_CAP_MAX))
    except (TypeError, ValueError):
        return REACTORS_CAP_DEFAULT


def _save(db, source_id, account_id, data, synced):
    db.save_post(
        {
            "source_id": source_id,
            "account_id": account_id,
            "post_url": data["post_url"],
            "author_name": data["author_name"],
            "author_url": data["author_url"],
            "text": data["text"],
            "collected_at": data["collected_at"],
            "comments": data["comments"],
            "reactors": data.get("reactors"),
        },
        last_synced_at=synced,
    )


def _read_status_here(worker, page, db, src, note):
    """The agent is on the source's page: read the REAL status from it
    (Joined / Join group / Cancel request / Follow / Following) and update
    the app. Never raises."""
    if not src:
        return
    try:
        import join_flow

        reader = getattr(worker, "read_membership", None)
        real = reader(page, src.get("type") or "group") if callable(reader) else ""
        if real and join_flow.apply_status(db, src, real):
            note(f"status of {src.get('name')} read from the page: {join_flow.STATUS_LABELS.get(real, real)}")
    except Exception as exc:  # noqa: BLE001
        note(f"could not read the status: {exc}")


def run_scrape(worker, page, db, job, should_stop, note=None):
    job_id = job["id"]
    note = _note_fn(note)
    done = failed = comments_done = 0
    try:
        source_id = job.get("source_id")
        account_id = job.get("account_id") or ""
        src = db.get_source_by_id(source_id) if source_id else None
        url = (src or {}).get("url") or job.get("source_url")
        if not url:
            return _fail(db, job_id, "source url missing")
        if src is None and source_id:
            db.upsert_source(
                source_id,
                job.get("source_name") or source_id,
                job.get("source_type") or "group",
                url,
                None,
                "joined",
                account_id or None,
            )
        limit = max(1, int(job.get("limit") or 20))
        known = (
            {p["post_url"] for p in db.get_posts_for_source(source_id)}
            if source_id
            else set()
        )
        def _feed_progress(seen=0, new=0, known=0, round=0):
            # Publish movement while the feed is still scanning, so a
            # source never looks frozen at 0 for minutes.
            db.update_job(
                job_id,
                message=(f"finding post links · {seen} seen · "
                         f"{new} new · {known} already saved"))

        links = feed_post_links(
            page, url, known, limit, note, should_stop,
            progress=_feed_progress)
        note(f"{len(links)} new post links found")
        _read_status_here(worker, page, db, src, note)
        db.update_job(job_id, posts_total=len(links), posts_processed=0, comments_done=0)
        problems = []
        stopped = False
        for index, link in enumerate(links, start=1):
            db.update_job(
                job_id,
                message=f"scraping post {index}/{len(links)}",
                posts_processed=done + failed,
                new_posts=done,
                comments_done=comments_done)
            _safe_point(job)
            # Stop checkpoints also run inside a post read; a post
            # already saved stays saved, nothing half-saved is kept.
            if should_stop():
                stopped = True
                break
            try:
                data = extract_post(page, link, note, should_stop,
                                    reactors_cap=_reactors_cap(job))
                _save(db, source_id, account_id, data, None)
                done += 1
                comments_done += data["got"]
                if data["expected"] and data["got"] < data["expected"] * 0.5:
                    problems.append(f"{data['got']}/{data['expected']} comments")
            except EngineError as exc:
                failed += 1
                note(f"post fail: {exc}")
                if "logged out" in str(exc) or "checkpoint" in str(exc):
                    _fail(db, job_id, exc)
                    return
            db.update_job(job_id, posts_processed=done + failed, new_posts=done, comments_done=comments_done)
            # Calm human pacing between post page loads (the load and
            # extraction themselves already take seconds).
            _pause(1.2, 2.5, should_stop)
        if source_id:
            db.touch_source_scraped(source_id, _iso(_now()))
        msg = f"{done} posts saved" + (f", {failed} failed" if failed else "")
        if not links:
            msg = (
                "no new post found (a debug snapshot may be in agent/debug)"
            )
        if problems:
            msg += f". Few comments found: in {len(problems)} post(s)"
        _finish(
            db,
            job_id,
            "stopped" if stopped else "done",
            msg,
            posts_processed=done + failed,
            new_posts=done,
        )
    except JobStopped:
        _finish(db, job_id, "stopped", f"Stopped. {done} posts saved.",
                posts_processed=done + failed, new_posts=done,
                comments_done=comments_done)
    except EngineError as exc:
        if should_stop():
            _finish(db, job_id, "stopped", f"Stopped. {done} posts saved.",
                    posts_processed=done + failed, new_posts=done)
        else:
            _fail(db, job_id, exc)
    except Exception as exc:  # noqa: BLE001
        _fail(db, job_id, exc)


def _key(c):
    return ((c.get("author_url") or c.get("author_name") or "").strip().lower(), (c.get("text") or "").strip()[:60].lower())


def carry_ids(old_comments, fresh_comments):
    """Old snapshot kept: copy the comment / reply ids the fresh read found
    onto the matching old comments (same author + same start of text)."""
    ids = {}
    for c in fresh_comments or []:
        if c.get("fb_comment_id"):
            ids[_key(c)] = (c["fb_comment_id"], c.get("fb_parent_comment_id") or "")
        for r in c.get("replies") or []:
            if r.get("fb_comment_id"):
                ids[_key(r)] = (r["fb_comment_id"], r.get("fb_parent_comment_id") or c.get("fb_comment_id") or "")
    for c in old_comments or []:
        for item in [c] + list(c.get("replies") or []):
            got = ids.get(_key(item))
            if got and not item.get("fb_comment_id"):
                item["fb_comment_id"], item["fb_parent_comment_id"] = got
    return old_comments


def run_sync(worker, page, db, job, should_stop, note=None):
    job_id = job["id"]
    note = _note_fn(note)
    done = comments_done = 0
    try:
        if job.get("post_id"):
            posts = [p for p in [db.get_post_by_id(job["post_id"])] if p]
        elif job.get("source_id"):
            posts = db.get_posts_for_source(job["source_id"])
        else:
            return _fail(db, job_id, "sync needs a post or source")
        if not posts:
            return _fail(db, job_id, "post not found")
        stopped = False
        notes = []
        db.update_job(job_id, posts_total=len(posts), posts_processed=0, comments_done=0)
        for old in posts:
            _safe_point(job)
            if should_stop():
                stopped = True
                break
            try:
                data = extract_post(page, old["post_url"], note, should_stop,
                                    reactors_cap=_reactors_cap(job))
            except EngineError as exc:
                if "logged out" in str(exc) or "checkpoint" in str(exc):
                    return _fail(db, job_id, exc)
                notes.append(str(exc))
                continue
            old_n = sum(
                1 + len(c.get("replies") or []) for c in old.get("comments") or []
            )
            if too_small(old_n, data):
                # one more careful try before giving up on this post
                _pause(4.0, 7.0, should_stop)
                try:
                    again = extract_post(page, old["post_url"], note, should_stop,
                                         reactors_cap=_reactors_cap(job))
                    if again["got"] > data["got"]:
                        data = again
                except EngineError:
                    pass
            if too_small(old_n, data):
                # Facebook showed fewer comments this time: keep the
                # richer old snapshot, only mark the post as synced.
                fresh = data["comments"]
                data["comments"] = [
                    {**c, "replies": [dict(r) for r in c.get("replies") or []]}
                    for c in old.get("comments") or []
                ]
                carry_ids(data["comments"], fresh)  # keep the old text, add the exact ids
                notes.append("few comments seen, kept the old data")
            if not data.get("reactors") and old.get("reactors"):
                data["reactors"] = [
                    {"name": r.get("name") or "", "profile_url": r.get("profile_url") or "",
                     "reaction": r.get("reaction") or ""}
                    for r in old["reactors"]]
            if not data["text"]:
                data["text"] = old.get("text") or ""
            if not data["author_name"]:
                data["author_name"] = old.get("author_name") or ""
                data["author_url"] = old.get("author_url") or ""
            data["collected_at"] = old.get("collected_at")
            _save(
                db,
                old.get("source_id"),
                old.get("account_id") or "",
                data,
                _iso(_now()),
            )
            done += 1
            comments_done += data["got"]
            db.update_job(job_id, posts_processed=done, new_posts=0, comments_done=comments_done)
            _pause(1.2, 2.5, should_stop)
        msg = f"{done} posts synced" + (
            f" ({'; '.join(sorted(set(notes)))})" if notes else ""
        )
        _finish(db, job_id, "stopped" if stopped else "done", msg, posts_processed=done)
    except JobStopped:
        _finish(db, job_id, "stopped", f"Stopped. {done} posts synced.",
                posts_processed=done)
    except EngineError as exc:
        if should_stop():
            _finish(db, job_id, "stopped", f"Stopped. {done} posts synced.",
                    posts_processed=done)
        else:
            _fail(db, job_id, exc)
    except Exception as exc:  # noqa: BLE001
        _fail(db, job_id, exc)
