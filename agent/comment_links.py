"""The exact link of ONE comment / reply (Round 4, Part B).

Analysis records, leads and chats often hold only the post URL: they were made before the source
was synced (no comment ids yet), or from a cached verdict. This module finds the stored comment of
that person on that post (person + text + post) and returns its permalink. The post link stays the
fallback only when the comment really cannot be found.
"""

from __future__ import annotations

import re
from urllib.parse import urljoin

import chat_open

_ID_RE = re.compile(r"[?&](?:reply_)?comment_id=(\d+)")


def has_comment_id(url: str) -> bool:
    return bool(_ID_RE.search(url or ""))


_POST_PATH_RES = (
    re.compile(r"/posts?/", re.I),
    re.compile(r"/permalink/", re.I),
    re.compile(r"/(?:reel|watch|videos?|photo|stories)/", re.I),
    re.compile(r"/groups/[^/?#]+/(?:posts?|permalink)/", re.I),
)


def is_profile_url(url: str) -> bool:
    """True when the link is just a person's profile (their page, not
    one post or comment): /Priya-Sharma, /people/Priya-Sharma/<id>,
    /profile.php?id=... A profile link must never be stored as the
    comment/post target — the "Check it on Facebook" link then opens
    the profile instead of the exact comment or post (Priya Sharma).
    A real post/comment link (comment id, /posts/, /reel/, ...) is
    never a profile link; a non-Facebook link is left alone."""
    u = (url or "").strip()
    if not u or "facebook.com" not in u.lower():
        return False
    if has_comment_id(u):
        return False
    path = u.split("?")[0].split("#")[0]
    if any(rx.search(path) for rx in _POST_PATH_RES):
        return False
    return True


def clean_link(url: str) -> str:
    """A comment/post link safe to show or open, or "" for a legacy
    profile-only link (Priya: stored comment_url was profile.php?id=
    and "Check it on Facebook" opened only her profile)."""
    u = (url or "").strip()
    return "" if is_profile_url(u) else u


def comment_id_of(url: str) -> str:
    """The comment's own id inside a permalink (the reply id for a reply)."""
    m = re.search(r"[?&]reply_comment_id=(\d+)", url or "") or re.search(r"[?&]comment_id=(\d+)", url or "")
    return m.group(1) if m else ""


def _norm(text: str) -> str:
    t = (text or "").replace("’", "'").replace("…", " ").lower()
    return " ".join(re.findall(r"\w+", t, flags=re.UNICODE))


def _person(url: str) -> str:
    uid = chat_open.profile_id_from_url(url or "")
    if uid:
        return uid
    u = (url or "").split("?")[0].rstrip("/").lower()
    return re.sub(r"^https?://(www\.|m\.)?facebook\.com/", "", u)


def _same_person(row, profile_url: str, name: str) -> bool:
    a, b = _person(row["author_url"]), _person(profile_url)
    if a and b:
        return a == b
    return bool(name) and (row["author_name"] or "").strip().lower() == name.strip().lower()


def _post_ids(conn, post_id: str, post_url: str) -> list[str]:
    pid = (post_id or "").split("agent:")[-1]
    if pid and conn.execute("SELECT 1 FROM posts WHERE id=?", (pid,)).fetchone():
        return [pid]
    base = (post_url or "").split("?")[0].split("#")[0].rstrip("/")
    if not base:
        return []
    rows = conn.execute("SELECT id FROM posts WHERE rtrim(post_url, '/')=?", (base,)).fetchall()
    return [r["id"] for r in rows]


def find(db, profile_url: str = "", name: str = "", post_url: str = "", post_id: str = "", texts=()) -> str:
    """Permalink of this person's comment/reply on this post that matches one of ``texts``
    (quote or full text), or '' when it cannot be told for sure."""
    with db._connect() as conn:
        ids = _post_ids(conn, post_id, post_url)
        if not ids:
            return ""
        marks = ",".join("?" * len(ids))
        rows = [dict(r) for r in conn.execute(
            f"SELECT author_name, author_url, text, permalink FROM comments WHERE post_id IN ({marks})", ids)]
        rows += [dict(r) for r in conn.execute(
            "SELECT r.author_name, r.author_url, r.text, r.permalink FROM replies r "
            f"JOIN comments c ON c.id = r.comment_id WHERE c.post_id IN ({marks})", ids)]
    mine = [r for r in rows if has_comment_id(r["permalink"]) and _same_person(r, profile_url, name)]
    if not mine:
        return ""
    wanted = [_norm(t) for t in texts if _norm(t)]
    for w in wanted:  # the text (or its start) is inside one of their comments, or the other way round
        probe = w[:60]
        hits = [r for r in mine if probe and (probe in _norm(r["text"]) or (len(_norm(r["text"])) >= 8 and _norm(r["text"]) in w))]
        if hits:
            return hits[0]["permalink"]
    best, share = None, 0.0
    for w in wanted:
        words = set(w.split())
        for r in mine:
            have = set(_norm(r["text"]).split())
            s = len(words & have) / max(1, len(words))
            if s > share:
                best, share = r, s
    if best and share >= 0.6:
        return best["permalink"]
    # their ONLY comment on that post is the one that was meant
    return mine[0]["permalink"] if len(mine) == 1 else ""


def enrich_match(db, m: dict) -> bool:
    """Give one analysis match its exact comment link + id. True when it changed."""
    # post/member/reaction matches wrote no comment: there is no
    # comment permalink to find, and inventing one from the post
    # would send the reply hunt after a nonexistent article.
    if normalize_kind(m.get("role")) in ("member", "reaction") or normalize_kind(m.get("where")) in ("post", "member", "reaction"):
        return False
    ref = m.get("reference") if isinstance(m.get("reference"), dict) else {}
    current = m.get("commentUrl") or ref.get("commentUrl") or ""
    url = current if has_comment_id(current) else find(
        db, m.get("profileUrl") or "", m.get("name") or "", m.get("postUrl") or ref.get("postUrl") or "",
        m.get("postId") or "", (ref.get("itemText"), m.get("quote")),
    )
    if not url:
        return False
    changed = m.get("commentUrl") != url or m.get("commentId") != comment_id_of(url)
    m["commentUrl"] = url
    m["commentId"] = comment_id_of(url)
    if ref and ref.get("commentUrl") != url:
        ref["commentUrl"] = url
        changed = True
    return changed


def backfill_agent(db) -> dict:
    """Fill the exact links into the saved analysis runs and the comment-flow chats."""
    done = {"matches": 0, "chats": 0}
    import json

    try:
        with db._connect() as conn:
            runs = [dict(r) for r in conn.execute("SELECT id, matches FROM analysis_runs WHERE status NOT IN ('running', 'stop-requested')")]
    except Exception:
        runs = []
    for run in runs:
        matches = json.loads(run["matches"] or "[]")
        n = sum(1 for m in matches if enrich_match(db, m))
        if n:
            with db._connect() as conn:
                conn.execute("UPDATE analysis_runs SET matches=? WHERE id=?", (json.dumps(matches), run["id"]))
            done["matches"] += n
    for a in db.list_comment_actions():
        if has_comment_id(a.get("comment_url") or "") or normalize_kind(a.get("source_type")) in ("post", "member", "reaction"):
            continue
        # A profile URL stored as the comment target sends the owner
        # to the profile, never the comment/post: drop it so the post
        # link (or nothing) is used instead.
        changed = False
        if is_profile_url(a.get("comment_url") or ""):
            db.upsert_comment_action(a["thread_id"], comment_url="")
            changed = True
        if is_profile_url(a.get("post_url") or ""):
            db.upsert_comment_action(a["thread_id"], post_url="")
            changed = True
        if changed:
            done["chats"] += 1
            continue
        url = find(db, a.get("profile_url") or "", a.get("profile_name") or "", a.get("post_url") or "", "", (a.get("their_text"),))
        if url:
            db.upsert_comment_action(a["thread_id"], comment_url=url)
            done["chats"] += 1
    return done


# ---- deep-fix: kind, target mode, and DOM read/verify helpers ---------
# The live failure: a member/reaction match was stored as source_type
# "comment", so post_comment hunted for an article the person never
# wrote (8 rounds, forever) and never opened the post's comment box.
# The posting decision is by TARGET, not by label alone: a real
# comment_id means reply under that comment; anything else (post,
# member, reaction, or a comment whose id was never captured) means
# the post's own comment box, after at most a bounded article search.

_KIND_ALIASES = {
    "post": "post", "poster": "post", "author": "post",
    "comment": "comment", "commenter": "comment",
    "reply": "reply", "replier": "reply",
    "reaction": "reaction", "reactor": "reaction", "liker": "reaction",
    "member": "member", "member-scan": "member", "memberscan": "member",
}

#: Bounded article search before the post-box fallback (was 8 rounds
#: of hunting a comment a member/reactor never wrote).
ARTICLE_SEARCH_ROUNDS = 3


def normalize_kind(value) -> str:
    """post|comment|reply|reaction|member; unknown/empty -> comment
    only as the legacy default (callers that know better pass kind)."""
    return _KIND_ALIASES.get(str(value or "").strip().lower(), "comment")


def kind_of(action_or_item: dict) -> str:
    a = action_or_item or {}
    raw = (a.get("source_type") or a.get("sourceType") or a.get("quoteWhere")
           or a.get("where") or a.get("role") or "")
    return normalize_kind(raw)


def target_mode(action_or_item: dict) -> str:
    """'reply' only when a real comment_id target exists; else 'post'
    (the post's comment box). Member/reaction/post always 'post'
    unless a genuine comment permalink was captured for them."""
    a = action_or_item or {}
    if kind_of(a) in ("post", "member", "reaction"):
        # They wrote no comment to reply under; a stray comment_id on
        # the row is not theirs and must not trigger a reply hunt.
        return "post"
    url = a.get("comment_url") or a.get("commentUrl") or ""
    if has_comment_id(url):
        return "reply"
    return "post"


def target_url(action_or_item: dict) -> str:
    a = action_or_item or {}
    if target_mode(a) == "reply":
        return clean_link(a.get("comment_url") or a.get("commentUrl") or "")
    return (clean_link(a.get("post_url") or a.get("postUrl") or "")
            or clean_link(a.get("comment_url") or a.get("commentUrl") or ""))


# -- pure label/text classifiers (unit-testable without a browser) ----
_COMPOSER_RE = re.compile(
    r"what'?s on your mind|create (a )?post|write something|"
    r"share (an? )?(update|photo|post)|add a caption", re.I)
_PENDING_RE = re.compile(
    r"\bpending\b|waiting for (the )?(group )?admin|submitted for approval|"
    r"waiting for approval|pending approval", re.I)


def is_post_composer_label(label: str) -> bool:
    """The feed/group 'What's on your mind?' composer is never a
    comment box; picking it posts to the timeline, not the thread."""
    return bool(_COMPOSER_RE.search(label or ""))


def pick_box_label(labels, mode: str):
    """Index of the box to type in, or None. Composer/message/search
    boxes are excluded outright; post mode wants a comment/answer
    box, reply mode a reply box; a label-less box is last resort."""
    cands = []
    for i, raw in enumerate(labels or []):
        lab = (raw or "").strip().lower()
        if is_post_composer_label(lab) or re.match(r"(message|search)\b", lab):
            continue
        cands.append((i, lab))
    if mode == "reply":
        hits = [i for i, lab in cands if lab.startswith("reply")]
    else:
        hits = [i for i, lab in cands
                if re.search(r"\b(comment|answer)\b", lab) and not lab.startswith("reply")]
    if hits:
        return hits[-1]
    blank = [i for i, lab in cands if not lab]
    return blank[-1] if blank else None


_FAILED_RE = re.compile(
    r"couldn'?t post your comment|could not post your comment|"
    r"comment failed to post|failed to post.*comment", re.I)


def failed_near(article_text: str, sibling_texts=()) -> bool:
    """Facebook's local failure bubble ("Couldn't post your comment.
    Try again / Edit / Report bug", Atharv 12 Dec): the comment never
    reached Facebook, yet its text sits in an article looking posted.
    Scoped to OUR article + adjacent siblings, never page-wide."""
    if _FAILED_RE.search((article_text or "").replace("\u2019", "'")):
        return True
    return any(_FAILED_RE.search((t or "").replace("\u2019", "'"))
               for t in (sibling_texts or ()))


def pending_near(article_text: str, sibling_texts=()) -> bool:
    """Pending marker in OUR article or an adjacent sibling only.
    Never page-wide: another held comment / a post saying 'pending'
    elsewhere must not condemn (or falsely hold) ours, and a marker
    Facebook renders as a sibling of the article must not be missed
    (that miss reported a held comment as sent)."""
    if _PENDING_RE.search(article_text or ""):
        return True
    # Sibling must LOOK like the marker itself (anchored, short), not
    # merely mention pending in passing ("pending approval is slow").
    marker = re.compile(r"^\s*(pending|your comment is pending|waiting for|"
                        r"submitted for approval|pending approval)\b", re.I)
    return any(marker.search(t or "") and len((t or "").strip()) <= 80
               for t in (sibling_texts or ()))


def extract_permalink(hrefs, base_url: str = "") -> str:
    """Our comment's own permalink from hrefs inside its article.
    Prefer a reply permalink (reply_comment_id) over the parent."""
    best = ""
    for h in hrefs or []:
        if not h or not has_comment_id(h):
            continue
        full = urljoin(base_url or "https://www.facebook.com/", h)
        if "reply_comment_id=" in full:
            return full
        best = best or full
    return best


# -- DOM scripts (facebook.py integration: use these verbatim) --------
# Both article forms: Facebook renders some comments as a bare
# <article> tag, others as div[role="article"]; the old selector saw
# only the div form, so collapsed/tag-form replies read as missing.
ARTICLE_SELECTOR = 'article, div[role="article"]'

EXPAND_REPLIES_JS = r"""() => {
  let n = 0;
  const re = /^(view|see|show)( all)?( \d+)?( more| previous| earlier)? (replies|reply|comments?)\b/i;
  for (const b of document.querySelectorAll('div[role="button"], span[role="button"], button, a')) {
    const t = (b.innerText || '').trim();
    if (t.length < 60 && re.test(t)) { try { b.click(); n++; } catch (e) {} }
    if (n >= 12) break;
  }
  return n;
}"""

# Read OUR comment: expand first (caller), then match probe text in an
# article (outside any typing box), pending in article+adjacent
# siblings only, extract its permalink, scroll it into view for proof.
READ_OURS_JS = r"""(arg) => {
  const norm = (t) => (t || '').toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, '');
  const probe = norm(arg && arg.ours).slice(-40);
  const pendingRe = /\bpending\b|waiting for (the )?(group )?admin|submitted for approval|waiting for approval|pending approval/i;
  const outside = (root) => { const c = root.cloneNode(true);
    c.querySelectorAll('[contenteditable="true"]').forEach(n => n.remove()); return c.textContent || ''; };
  const out = {found: false, oursFound: false, oursPending: false, oursFailed: false, permalink: '', hrefs: []};
  if (!probe) return out;
  for (const a of document.querySelectorAll('article, div[role="article"]')) {
    if (norm(outside(a)).indexOf(probe) === -1) continue;
    out.found = true; out.oursFound = true;
    const sibs = [a.previousElementSibling, a.nextElementSibling]
      .filter(s => s && !s.querySelector('article, div[role="article"]'))
      .map(s => s.innerText || '');
    const markerRe = /^\s*(pending|your comment is pending|waiting for|submitted for approval|pending approval)\b/i;
    out.oursPending = pendingRe.test(a.innerText || '')
      || sibs.some(t => markerRe.test(t) && t.trim().length <= 80);
    const failedRe = /couldn['\u2019]?t post your comment|could not post your comment|comment failed to post/i;
    out.oursFailed = failedRe.test(a.innerText || '') || sibs.some(t => failedRe.test(t));
    out.hrefs = Array.from(a.querySelectorAll('a[href]')).map(x => x.getAttribute('href') || '');
    try { a.scrollIntoView({block: 'center'}); } catch (e) {}
    a.setAttribute('data-lh-ours', '1');
    return out;
  }
  return out;
}"""

# Pick the typing box, excluding the post composer. Marks data-lh-box.
# Rk Smart Investor (12 Dec): the post sat in the feed with only a
# comment-count icon visible - no editor in the DOM at all - and
# Facebook also renders the collapsed editor as role="textbox" /
# a "Comment as <name>" placeholder that only becomes contenteditable
# after a click. The old picker saw contenteditable only, so it
# reported "comment box not found" 11 times on a commentable post.
PICK_BOX_JS = r"""(mode) => {
  const visible = (e) => { const r = e.getBoundingClientRect();
    return r.width > 40 && r.height > 8 && (!e.checkVisibility || e.checkVisibility({visibilityProperty: true}))
      && !e.closest('[aria-hidden="true"]'); };
  const label = (e) => ((e.getAttribute('aria-label') || '') + ' ' +
    (e.getAttribute('aria-placeholder') || e.getAttribute('placeholder') || '') + ' ' +
    (e.getAttribute('data-placeholder') || '') + ' ' +
    ((e.innerText || '').trim().length <= 60 ? (e.innerText || '') : '')).toLowerCase().trim();
  const composer = /what'?s on your mind|create (a )?post|write something|share (an? )?(update|photo|post)|add a caption/;
  const boxes = Array.from(document.querySelectorAll(
      '[contenteditable="true"], [contenteditable=""], [role="textbox"], textarea'))
    .filter(e => visible(e) && !composer.test(label(e)) && !/^(message|search)\b/.test(label(e)));
  const inDialog = (e) => !!e.closest('[role="dialog"]');
  const prefer = (list) => list.filter(inDialog).pop() || list.pop() || null;
  let hit = null;
  if (mode === 'reply') {
    hit = prefer(boxes.filter(e => /^reply/.test(label(e))))
       || prefer(boxes.filter(e => !e.hasAttribute('data-lh-old') && !label(e)))
       || prefer(boxes.filter(e => !label(e))) || null;
  } else {
    hit = prefer(boxes.filter(e => /\b(comment|answer)\b/.test(label(e)) && !/^reply/.test(label(e))))
       || prefer(boxes.filter(e => !label(e)))
       || prefer(boxes.filter(e => !/^reply/.test(label(e)))) || null;
  }
  if (!hit) return false;
  for (const b of document.querySelectorAll('[data-lh-box]')) b.removeAttribute('data-lh-box');
  hit.setAttribute('data-lh-box', '1');
  return true;
}"""

# Open the collapsed comment area: the feed/post action bar's comment
# button (aria-label "Comment, 1 comment" - the exact-"Comment"
# selector never matched it), a "Leave a comment" button, or the
# "Comment as <name>" / "Write a comment" placeholder itself.
OPEN_COMMENT_BOX_JS = r"""() => {
  const visible = (e) => { const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && r.bottom > 0 && r.top < innerHeight
      && (!e.checkVisibility || e.checkVisibility({visibilityProperty: true}))
      && !e.closest('[aria-hidden="true"]'); };
  const rank = (e) => (e.closest('[role="dialog"]') ? 0 : e.closest('[role="main"]') ? 1 : 2);
  const byRank = (list) => list.sort((a, b) => rank(a) - rank(b));
  const btnRe = /^(leave a comment|add a comment|write a (public )?comment|comment)(,.*)?$/i;
  const btns = byRank(Array.from(document.querySelectorAll(
      '[role="button"][aria-label], button[aria-label], a[aria-label]'))
    .filter(b => visible(b) && btnRe.test((b.getAttribute('aria-label') || '').trim())));
  if (btns.length) { btns[0].click(); return true; }
  const textBtns = byRank(Array.from(document.querySelectorAll('[role="button"], button'))
    .filter(b => visible(b) && /^comment$/i.test((b.innerText || '').trim())));
  if (textBtns.length) { textBtns[0].click(); return true; }
  const phRe = /^(comment as\b.*|write a (public )?comment|add a comment)$/i;
  const phs = byRank(Array.from(document.querySelectorAll('div, span, [role="textbox"]'))
    .filter(e => visible(e) && e.childElementCount <= 2 && phRe.test((e.innerText || '').trim())));
  if (phs.length) { phs[phs.length - 1].click(); return true; }
  return false;
}"""


def open_comment_box(page) -> bool:
    """Click the comment action/placeholder so the editor appears."""
    return _eval(page, OPEN_COMMENT_BOX_JS) is True

# Send-button fallback: Enter is swallowed by the mention autocomplete
# (it picks the mention instead of sending). Click the box's own
# Comment/Reply/Post button, searching outward from the marked box.
SEND_BUTTON_JS = r"""() => {
  const box = document.querySelector('[data-lh-box="1"]');
  const ok = (b) => { const r = b.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && b.getAttribute('aria-disabled') !== 'true' && !b.disabled; };
  const named = (b) => /^(comment|reply|post|send)$/i.test(
    ((b.getAttribute('aria-label') || '') || (b.innerText || '')).trim());
  let root = box;
  for (let i = 0; i < 8 && root; i++) {
    const btns = Array.from(root.querySelectorAll('[role="button"], button')).filter(b => ok(b) && named(b));
    if (btns.length) { btns[btns.length - 1].click(); return true; }
    root = root.parentElement;
  }
  const any = Array.from(document.querySelectorAll('[role="button"][aria-label], button[aria-label]'))
    .filter(b => ok(b) && /^(comment|reply)$/i.test((b.getAttribute('aria-label') || '').trim()));
  if (any.length) { any[any.length - 1].click(); return true; }
  return false;
}"""


def _eval(page, script, arg=None):
    if page is None or not hasattr(page, "evaluate"):
        return None
    try:
        return page.evaluate(script, arg) if arg is not None else page.evaluate(script)
    except TypeError:
        try:
            return page.evaluate(script)
        except Exception:
            return None
    except Exception:
        return None


def expand_replies(page) -> int:
    """Click View/See replies expanders (bounded in the script)."""
    got = _eval(page, EXPAND_REPLIES_JS)
    return int(got) if isinstance(got, (int, float)) else 0


def read_ours(page, our_text: str, base_url: str = "") -> dict:
    """{ours_found, ours_pending, posted_url} for OUR comment on the
    open page; scrolls it into view (proof shot follows). Expands
    collapsed replies first. Never raises; {} when unreadable."""
    expand_replies(page)
    got = _eval(page, READ_OURS_JS, {"ours": our_text or ""})
    if not isinstance(got, dict):
        return {}
    url = got.get("permalink") or extract_permalink(got.get("hrefs") or [], base_url)
    return {"ours_found": bool(got.get("oursFound") or got.get("found")),
            "ours_pending": bool(got.get("oursPending")),
            "ours_failed": bool(got.get("oursFailed")),
            "posted_url": url if has_comment_id(url) else ""}


def click_send_button(page) -> bool:
    return _eval(page, SEND_BUTTON_JS) is True


# Press Facebook's own "Try again" on OUR failed comment bubble
# (scoped: the article holding our probe text, or its adjacent
# sibling carrying the couldn't-post notice). Never a page-wide
# Try again (another comment's failure is not ours to retry).
RETRY_FAILED_JS = r"""(arg) => {
  const norm = (t) => (t || '').toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, '');
  const probe = norm(arg && arg.ours).slice(-40);
  const failedRe = /couldn['\u2019]?t post your comment|could not post your comment/i;
  const outside = (root) => { const c = root.cloneNode(true);
    c.querySelectorAll('[contenteditable="true"]').forEach(n => n.remove()); return c.textContent || ''; };
  for (const a of document.querySelectorAll('article, div[role="article"]')) {
    if (probe && norm(outside(a)).indexOf(probe) === -1) continue;
    const roots = [a, a.previousElementSibling, a.nextElementSibling].filter(Boolean);
    if (!roots.some(r => failedRe.test(r.innerText || ''))) continue;
    for (const r of roots) {
      for (const b of r.querySelectorAll('[role="button"], button, a, span')) {
        if (/^try again$/i.test((b.innerText || '').trim())) { b.click(); return true; }
      }
    }
    return false;
  }
  return false;
}"""


def click_retry_failed(page, our_text: str) -> bool:
    """Press Try again on our couldn't-post bubble. Best effort."""
    return _eval(page, RETRY_FAILED_JS, {"ours": our_text or ""}) is True
