"""Facebook worker for the LeadHunter agent.

Plain class — no Playwright import at module top (only typing), so the
module can be imported without a browser. All methods take a ``page``
supplied by the caller plus a ``ctx`` dict:

    ctx["should_stop"]() -> bool   stop work immediately when True
    ctx["pace"]()        -> None   sleep a safe gap between page loads
    ctx["note"](msg)               free-form note for logs

Proven Facebook shapes — CORRECTED 2026-11-12 ~04:50 PKT by the
agent's own feed diagnostic on the live Stock Market Traders.
group (earlier "proven" claims were WRONG and caused three rounds
of 0-post scrapes; do not reintroduce them):
- Feed items ARE div[role="article"] (0 literal <article> tags in
  the live feed). Posts and comments are FLAT SIBLINGS, not nested.
- There is NO "<Name>'s post" heading anywhere in the feed — a
  heading gate rejects every real post. A post's author is its
  first innerText line (Facebook repeats the name: "Jj Mathosi
  Jj Mathosi") or a plain-name aria-label.
- Comments are identifiable ONLY by aria-label starting
  "Comment by " / "Reply by " (time appended, e.g. "Comment by
  David Vaughn 25 weeks ago").
- A post is identified by its OWN timestamp link: a
  /permalink/<id>/ or /posts/<id>/ link WITHOUT a comment_id
  parameter. A comment's timestamp link points at the same post
  but carries ?comment_id=... — that is what tells them apart.
- The strict Comment-button pattern ("Comment on X's post, N
  comments") matches NOTHING in the live feed. Comment counts
  are optional: any descendant whose aria-label contains
  "comment" with a number near it.
- The feed shows only ~2 comments per post at first, nested <article>
  elements inside the post article, headed "Comment by Trevor Munson
  19 hours ago". Replies hide behind "View N replies" buttons.
- A single post opens as a MODAL DIALOG (div[role="dialog"], titled
  "<Name>'s post"). 10 top-level comment articles load first; more
  load on SCROLLING the dialog — there is no "View more comments"
  button in the dialog. Replies appear as nested articles headed
  "Reply by X to Y's comment ..." after their "View N replies" button
  is expanded; a reply has no Follow button and no reaction count.
- Comments/replies are classified ONLY by their aria-label
  ("Comment by X" vs "Reply by X to Y's comment") — both are flat
  div[role="article"] siblings.
- Timestamps: the visible label ("5d", "19h") is relative, but the
  EXACT time is in the timestamp element's title attribute /
  aria-describedby text ("Wednesday 11 November 2026 at 05:43").
  _EXTRACT_POST_JS returns both per comment/reply (postedAtLabel +
  postedAtExact); the Python side parses the exact time first and
  falls back to the label (see timestamps.py).
- COMPLETENESS (hard rule): not a single comment or reply may be
  missed. extract_post scrolls the dialog until the stated comment
  total is loaded (or 5 no-new scrolls with no "Loading..."
  placeholders left), clicks every expand button until a pass clicks
  0, and repeats until a full scroll+expand pass adds nothing new.
  The collected count is then verified against the post's stated
  total (see jobs.py) — a mismatch is flagged, never silently
  reported as success.

The agent NEVER asks for, handles, or stores a Facebook password.
It runs in the user's own Chrome (persistent profile) and the user
signs in to Facebook once in that window.
"""

from __future__ import annotations

import random
import re
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, urlparse

import chat_noise
import selfheal

if TYPE_CHECKING:  # typing only — no Playwright import at runtime top-level
    from playwright.sync_api import Page

__all__ = ["FacebookWorker"]

BLOCK_MARKERS = [
    "checkpoint",
    "verify your identity",
    "confirm your identity",
    "restricted due to unusual",
    "suspicious activity",
    "unusual activity",
    "captcha",
    "prove you're not a robot",
    "temporarily blocked",
    "action blocked",
    "we limit how often",
    "try again later",
    "log in to continue",
]

# JS: collect the feed's posts. CORRECTED from the live diagnostic
# (2026-11-12 ~04:50 PKT, Stock Market Traders. group): feed items
# ARE div[role="article"] (literal <article> tags do not occur, but
# the selector covers both forms anyway); posts and comments are
# FLAT SIBLINGS. There is NO "<Name>'s post" heading — a heading
# gate rejected every real post, so it is GONE: a post is a
# top-level article whose aria-label does NOT start with
# "Comment by " / "Reply by ", and which contains a /permalink/ or
# /posts/ link WITHOUT a comment_id parameter (a comment's
# timestamp link carries ?comment_id=... — that is what tells a
# post from a comment). The author is the first innerText line
# (doubled names collapsed) or a plain-name aria-label, and is
# NEVER a gate — an empty name is still collected. The comment
# count is OPTIONAL (null when not found): any descendant whose
# aria-label contains "comment" with a number near it. A post with
# no permalink link (e.g. a photo post) is still kept when it has
# a comment button — it is opened via that button later, keyed by
# author + comment count + text head so it can be found again.
# Test doubles return their canned data when they see "feed-posts".
_FEED_POSTS_JS = r"""() => {
 /* feed-posts */
 function toNum(s) {
   const m = /(\d[\d.,]*)\s*([KM])?/i.exec(s || '');
   if (!m) return null;
   if (m[2]) return Math.round(parseFloat(m[1].replace(/,/g, '')) * (m[2].toUpperCase() === 'K' ? 1e3 : 1e6));
   return parseInt(m[1].replace(/[.,]/g, ''), 10);
 }
 function barePostLink(el) {
   const links = el.querySelectorAll('a[href]');
   for (const a of links) {
     const h = a.getAttribute('href') || '';
     const m = h.match(/\/(permalink|posts)\/(\d+)/);
     if (m && !/[?&]comment_id=/.test(h)) return 'https://www.facebook.com/' + m[1] + '/' + m[2] + '/';
   }
   return null;
 }
 function collapseDoubled(name) {
   const n = (name || '').trim();
   const m = n.match(/^(.+?)\s+\1$/);
   return m ? m[1].trim() : n;
 }
 function authorName(art) {
   const lab = (art.getAttribute('aria-label') || '').trim();
   if (lab && !/^\s*(Comment|Reply) by /i.test(lab)) return collapseDoubled(lab);
   const lines = (art.innerText || '').split('\n');
   for (const line of lines) {
     const t = line.trim();
     if (t) return collapseDoubled(t);
   }
   return '';
 }
 function commentCount(art) {
   for (const el of art.querySelectorAll('[aria-label]')) {
     const l = el.getAttribute('aria-label') || '';
     if (!/comment/i.test(l)) continue;
     let m = l.match(/(\d[\d.,]*\s*[KM]?)\s*comments?/i);
     if (m) return toNum(m[1]);
     const t = (el.innerText || '').trim();
     if (t.length <= 12) {
       m = t.match(/^(\d[\d.,]*\s*[KM]?)$/);
       if (m) return toNum(m[1]);
     }
   }
   return null;
 }
 function commentButton(art) {
   let fallback = null;
   for (const el of art.querySelectorAll('[aria-label]')) {
     const l = el.getAttribute('aria-label') || '';
     if (!/comment/i.test(l)) continue;
     const tag = (el.tagName || '').toUpperCase();
     const role = (el.getAttribute('role') || '').toLowerCase();
     if (tag === 'INPUT' || tag === 'TEXTAREA' || role === 'textbox') continue;
     if (!fallback) fallback = el;
     if (tag === 'BUTTON' || role === 'button' || /^comment$/i.test(l.trim())) return el;
   }
   return fallback;
 }
 function entryKey(name, cc, text) {
   const head = (text || '').replace(/\s+/g, ' ').trim().slice(0, 80);
   return name + '|' + (cc === null || cc === undefined ? '' : cc) + '|' + head;
 }
 function isNested(art) {
   let anc = art.parentElement;
   while (anc) {
     if (anc.tagName === 'ARTICLE') return true;
     if (anc.getAttribute && anc.getAttribute('role') === 'article') return true;
     anc = anc.parentElement;
   }
   return false;
 }
 const out = [];
 const seen = new Set();
 const seenKeys = new Set();
 for (const art of document.querySelectorAll('article, div[role="article"]')) {
   if (isNested(art)) continue;
   const lab = art.getAttribute('aria-label') || '';
   if (/^\s*(Comment|Reply) by /i.test(lab)) continue;
   const text = (art.innerText || '');
   if (/^\s*Loading\.\.\./.test(text)) continue;
   const url = barePostLink(art);
   const cc = commentCount(art);
   const btn = url ? null : commentButton(art);
   if (!url && !btn) continue;
   const name = authorName(art);
   const key = entryKey(name, cc, text);
   if (url) {
     if (seen.has(url)) continue;
     seen.add(url);
   } else {
     if (seenKeys.has(key)) continue;
     seenKeys.add(key);
   }
   out.push({post_url: url, author_name: name, comment_count: cc, has_comment_button: !!btn, key: key});
 }
 /* document-wide fallback: the live group feed does not always wrap a
    post in its own article, so also take every post permalink on the
    page that is NOT a comment link (no comment_id) - keeps the
    /groups/<id>/ prefix so the URL opens the right post. */
 const doneIds = new Set();
 for (const o of out) {
   const mm = (o.post_url || '').match(/(\d+)\/?$/);
   if (mm) doneIds.add(mm[1]);
 }
 for (const a of document.querySelectorAll('a[href]')) {
   const h = a.getAttribute('href') || '';
   if (/[?&](reply_)?comment_id=/.test(h)) continue;
   const m = h.match(/\/(permalink|posts)\/(\d+)/);
   if (!m || doneIds.has(m[2])) continue;
   doneIds.add(m[2]);
   const g = h.match(/\/groups\/([^\/?#]+)\/(permalink|posts)\/(\d+)/);
   const url = g ? 'https://www.facebook.com/groups/' + g[1] + '/' + g[2] + '/' + g[3] + '/'
                 : 'https://www.facebook.com/' + m[1] + '/' + m[2] + '/';
   out.push({post_url: url, author_name: '', comment_count: null, has_comment_button: false, key: url});
 }
 return out;
}"""

# JS: one diagnostic pass over the feed when a scrape finds 0 new
# posts — how many article-ish elements exist, in which form, how
# many are top-level / headed / linkable / openable, plus the first
# 3 top-level NON-COMMENT articles in full detail (aria-label,
# 300-char text head, first 5 hrefs, all descendant aria-labels
# containing "comment") so the next 0-found run names exactly what
# the page contained and whether the new post identification fits
# it. Test doubles return their canned data when they see
# "feed-diag".
_FEED_DIAG_JS = r"""() => {
 /* feed-diag */
 function hasBarePermalink(el) {
   const links = el.querySelectorAll('a[href]');
   for (const a of links) {
     const h = a.getAttribute('href') || '';
     if (/\/(permalink|posts)\/\d+/.test(h) && !/[?&]comment_id=/.test(h)) return true;
   }
   return false;
 }
 function hasAnyPermalink(el) {
   const links = el.querySelectorAll('a[href]');
   for (const a of links) {
     const h = a.getAttribute('href') || '';
     if (/\/(permalink|posts)\/\d+/.test(h)) return true;
   }
   return false;
 }
 function hasHeading(art) {
   const lab = art.getAttribute('aria-label') || '';
   if (/^\s*(.+?)'s post\b/i.test(lab)) return true;
   return /^\s*(.+?)'s post\b/m.test(art.innerText || '');
 }
 function hasCommentButton(art) {
   for (const el of art.querySelectorAll('[aria-label]')) {
     if (/Comment on (.+?)'s post,\s*\d[\d.,]*\s*[KM]?\s+comments?/i.test(el.getAttribute('aria-label') || '')) return true;
   }
   return false;
 }
 function commentLabels(art) {
   const out = [];
   for (const el of art.querySelectorAll('[aria-label]')) {
     const l = el.getAttribute('aria-label') || '';
     if (/comment/i.test(l)) out.push(l.slice(0, 120));
   }
   return out.slice(0, 5);
 }
 function firstHrefs(el) {
   const out = [];
   const links = el.querySelectorAll('a[href]');
   for (const a of links) {
     out.push((a.getAttribute('href') || '').slice(0, 120));
     if (out.length >= 5) break;
   }
   return out;
 }
 function isNested(art) {
   let anc = art.parentElement;
   while (anc) {
     if (anc.tagName === 'ARTICLE') return true;
     if (anc.getAttribute && anc.getAttribute('role') === 'article') return true;
     anc = anc.parentElement;
   }
   return false;
 }
 function isComment(art) {
   return /^\s*(Comment|Reply) by /i.test(art.getAttribute('aria-label') || '');
 }
 const els = document.querySelectorAll('article, div[role="article"]');
 let articleTags = 0, roleArticles = 0, topLevel = 0, nested = 0;
 let withHeading = 0, withPermalink = 0, withCommentButton = 0;
 let nonCommentTop = 0, withBarePermalink = 0, withCommentLabel = 0;
 const samples = [];
 for (const art of els) {
   if (art.tagName === 'ARTICLE') articleTags++;
   if (art.getAttribute && art.getAttribute('role') === 'article') roleArticles++;
   const nest = isNested(art);
   if (nest) nested++; else topLevel++;
   const h = hasHeading(art);
   const p = hasAnyPermalink(art);
   const c = hasCommentButton(art);
   if (h) withHeading++;
   if (p) withPermalink++;
   if (c) withCommentButton++;
   // "Loading..." placeholders are top-level non-comment elements
   // but not candidate posts — they must not inflate the count
   // or take a sample slot.
   const loading = /^\s*Loading\.\.\./.test(art.innerText || '');
   if (!nest && !isComment(art) && !loading) {
     nonCommentTop++;
     if (hasBarePermalink(art)) withBarePermalink++;
     const cls = commentLabels(art);
     if (cls.length) withCommentLabel++;
     if (samples.length < 3) {
       samples.push({
         aria_label: (art.getAttribute('aria-label') || '').slice(0, 120),
         text_head: (art.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 300),
         hrefs: firstHrefs(art),
         comment_labels: cls,
         has_bare_permalink: hasBarePermalink(art),
         has_permalink: p,
         has_comment_button: c,
       });
     }
   }
 }
 let docPostLinks = 0, docCommentIdLinks = 0; const docLinkSamples = [];
 for (const a of document.querySelectorAll('a[href]')) {
   const h = a.getAttribute('href') || '';
   if (!/\/(permalink|posts)\/\d+/.test(h)) continue;
   if (/[?&](reply_)?comment_id=/.test(h)) { docCommentIdLinks++; continue; }
   docPostLinks++;
   if (docLinkSamples.length < 3) docLinkSamples.push(h.slice(0, 120));
 }
 let docCommentLabels = 0; const docLabelSamples = [];
 for (const el of document.querySelectorAll('[aria-label]')) {
   const l = el.getAttribute('aria-label') || '';
   if (!/comment/i.test(l) || /^\s*(Comment|Reply) by /i.test(l)) continue;
   docCommentLabels++;
   if (docLabelSamples.length < 5) docLabelSamples.push(((el.tagName || '') + '|' + (el.getAttribute('role') || '') + '|' + l).slice(0, 120));
 }
 return {doc_post_links: docPostLinks, doc_comment_id_links: docCommentIdLinks, doc_link_samples: docLinkSamples, doc_comment_labels: docCommentLabels, doc_label_samples: docLabelSamples, total: els.length, article_tags: articleTags, role_articles: roleArticles, top_level: topLevel, nested: nested, non_comment_top: nonCommentTop, with_heading: withHeading, with_permalink: withPermalink, with_bare_permalink: withBarePermalink, with_comment_button: withCommentButton, with_comment_label: withCommentLabel, samples: samples};
}"""

# JS: open one feed post by clicking its comment button — the path
# for posts with no /permalink/ or /posts/ link (e.g. photo posts).
# Takes the entry key from _FEED_POSTS_JS (author + comment count +
# text head); finds the matching top-level article, scrolls it into
# view and clicks its Comment button, which opens the post as a
# dialog. The button is found the same broad way as in
# _FEED_POSTS_JS (any descendant whose aria-label contains
# "comment", preferring a real button; the "Comment as ..." composer
# is never a button). Returns true when a button was clicked.
# Test doubles return their canned result when they see
# "open-feed-post".
_OPEN_FEED_POST_JS = r"""(key) => {
 /* open-feed-post */
 function toNum(s) {
   const m = /(\d[\d.,]*)\s*([KM])?/i.exec(s || '');
   if (!m) return null;
   if (m[2]) return Math.round(parseFloat(m[1].replace(/,/g, '')) * (m[2].toUpperCase() === 'K' ? 1e3 : 1e6));
   return parseInt(m[1].replace(/[.,]/g, ''), 10);
 }
 function collapseDoubled(name) {
   const n = (name || '').trim();
   const m = n.match(/^(.+?)\s+\1$/);
   return m ? m[1].trim() : n;
 }
 function authorName(art) {
   const lab = (art.getAttribute('aria-label') || '').trim();
   if (lab && !/^\s*(Comment|Reply) by /i.test(lab)) return collapseDoubled(lab);
   const lines = (art.innerText || '').split('\n');
   for (const line of lines) {
     const t = line.trim();
     if (t) return collapseDoubled(t);
   }
   return '';
 }
 function commentCount(art) {
   for (const el of art.querySelectorAll('[aria-label]')) {
     const l = el.getAttribute('aria-label') || '';
     if (!/comment/i.test(l)) continue;
     let m = l.match(/(\d[\d.,]*\s*[KM]?)\s*comments?/i);
     if (m) return toNum(m[1]);
     const t = (el.innerText || '').trim();
     if (t.length <= 12) {
       m = t.match(/^(\d[\d.,]*\s*[KM]?)$/);
       if (m) return toNum(m[1]);
     }
   }
   return null;
 }
 function commentButton(art) {
   let fallback = null;
   for (const el of art.querySelectorAll('[aria-label]')) {
     const l = el.getAttribute('aria-label') || '';
     if (!/comment/i.test(l)) continue;
     const tag = (el.tagName || '').toUpperCase();
     const role = (el.getAttribute('role') || '').toLowerCase();
     if (tag === 'INPUT' || tag === 'TEXTAREA' || role === 'textbox') continue;
     if (!fallback) fallback = el;
     if (tag === 'BUTTON' || role === 'button' || /^comment$/i.test(l.trim())) return el;
   }
   return fallback;
 }
 function entryKey(name, cc, text) {
   const head = (text || '').replace(/\s+/g, ' ').trim().slice(0, 80);
   return name + '|' + (cc === null || cc === undefined ? '' : cc) + '|' + head;
 }
 function isNested(art) {
   let anc = art.parentElement;
   while (anc) {
     if (anc.tagName === 'ARTICLE') return true;
     if (anc.getAttribute && anc.getAttribute('role') === 'article') return true;
     anc = anc.parentElement;
   }
   return false;
 }
 for (const art of document.querySelectorAll('article, div[role="article"]')) {
   if (isNested(art)) continue;
   const lab = art.getAttribute('aria-label') || '';
   if (/^\s*(Comment|Reply) by /i.test(lab)) continue;
   const text = (art.innerText || '');
   if (/^\s*Loading\.\.\./.test(text)) continue;
   const name = authorName(art);
   const cc = commentCount(art);
   const btn = commentButton(art);
   if (!btn) continue;
   if (entryKey(name, cc, text) !== key) continue;
   try { art.scrollIntoView({block: 'center'}); } catch (e) {}
   try { btn.click(); return true; } catch (e) { return false; }
 }
 return false;
}"""

# JS: close the single-post dialog (its Close button, else Escape).
# Returns true when no dialog remains. Test doubles return their
# canned result when they see "close-dialog".
_CLOSE_DIALOG_JS = r"""() => {
 /* close-dialog */
 const dlg = document.querySelector('div[role="dialog"]');
 if (!dlg) return true;
 const btn = dlg.querySelector('[aria-label="Close"]');
 if (btn) {
   try { btn.click(); } catch (e) {}
 } else {
   try { document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true})); } catch (e) {}
   try { document.dispatchEvent(new KeyboardEvent('keyup', {key: 'Escape', bubbles: true})); } catch (e) {}
 }
 return !document.querySelector('div[role="dialog"]');
}"""

# JS: extract ONE post from its modal dialog — a port of
# extension/structured.js dialog mode, extended with timestamps.
# Returns {author_name, author_url, text, comments: [{author_name,
# author_url, text, posted_at_label, posted_at_exact, replies: [...]}]}
# or null when no post dialog is present. posted_at_label is the
# visible relative label ("5d"); posted_at_exact is the timestamp
# element's title / aria-describedby text
# ("Wednesday 11 November 2026 at 05:43"), or null.
# Test doubles return their canned data when they see "extract-post".
_EXTRACT_POST_JS = r"""() => {
 /* extract-post */
 var NAV = new Set(['search','groups','pages','events','marketplace','watch','login','settings','notifications','messages','friends','photos','videos','reels','reel','video','photo','story','gaming','fundraisers','saved','bookmarks','home','privacy','help','about','ads','business','developers','policies','dialog','plugins','sharer','tr','campaign','boost','live','stories','groups_feed','profile.php','professional_dashboard','creator_studio','monetization','creator','insights','publishing_tools','ads_manager']);
 function profileFromHref(href) {
   if (!href) return null;
   href = href.replace(/^https?:\/\/(www\.)?facebook\.com/i, '');
   var m = href.match(/^\/profile\.php\?id=(\d+)/);
   if (m) return 'https://www.facebook.com/profile.php?id=' + m[1];
   m = href.match(/^\/groups\/\d+\/user\/(\d+)/);
   if (m) return 'https://www.facebook.com/profile.php?id=' + m[1];
   m = href.match(/^\/([A-Za-z0-9._-]+)(\?|#|$)/);
   if (!m) return null;
   if (NAV.has(m[1].toLowerCase())) return null;
   if (!/[A-Za-z]/.test(m[1])) return null;
   return 'https://www.facebook.com/' + m[1];
 }
 function ownText(el) {
   var t = (el.innerText || '').trim();
   try {
     var nested = el.querySelectorAll('div[role="article"]');
     for (var ni = 0; ni < nested.length; ni++) {
       var nt = (nested[ni].innerText || '').trim();
       if (nt && t.indexOf(nt) !== -1) t = t.split(nt).join(' ');
     }
   } catch (e) {}
   return t.trim();
 }
 function cleanCommentText(raw, name) {
   var lines = raw.split('\n').map(function (s) { return s.trim(); })
     .filter(function (s) { return s.length > 0; });
   while (lines.length > 1) {
     var first = lines[0];
     if (name && first === name) { lines.shift(); continue; }
     if (/^·$/.test(first)) { lines.shift(); continue; }
     if (/^\d+[smhdw]$/.test(first)) { lines.shift(); continue; }
     if (/^\d+mo$/.test(first)) { lines.shift(); continue; }
     if (/^\d+\s+(second|minute|hour|day|week|month|year)s?\s+ago$/i.test(first)) { lines.shift(); continue; }
     if (/^(Yesterday|Just now)$/i.test(first)) { lines.shift(); continue; }
     if (/^Follow$/i.test(first)) { lines.shift(); continue; }
     if (/^\d+(\.\d+)?[KM]?$/.test(first)) { lines.shift(); continue; }
     break;
   }
   while (lines.length > 1) {
     var last = lines[lines.length - 1];
     if (name && last === name) { lines.pop(); continue; }
     if (/^(Reply|Like|Share|See translation|See original.*)(\s+\d+(\.\d+)?[KM]?)?$/i.test(last) ||
         /^\d+(\.\d+)?[KM]?$/.test(last)) {
       lines.pop();
     } else break;
   }
   return lines.join('\n').trim();
 }
 function firstProfileLink(el) {
   var links = el.querySelectorAll('a[href]');
   for (var li = 0; li < links.length; li++) {
     var url = profileFromHref(links[li].getAttribute('href') || '');
     if (!url) continue;
     var nm = (links[li].innerText || '').trim();
     if (nm) return { name: nm, url: url };
   }
   return null;
 }
 function stripTimestamp(name) {
   return (name || '')
     .replace(/\s+\d+\s+(second|minute|hour|day|week|month|year)s?\s+ago\s*$/i, '')
     .replace(/\s+\d+mo\s*$/i, '')
     .replace(/\s+\d+[smhdw]\s*$/i, '')
     .replace(/\s+(Yesterday|Just now)\s*$/i, '').trim();
 }
 function articleKind(art) {
   var label = '';
   try { label = art.getAttribute('aria-label') || ''; } catch (e) {}
   var m = label.match(/^\s*Reply by (.+?) to (.+?)'s comment/i);
   if (m) return { kind: 'reply', author: stripTimestamp(m[1]), parent: stripTimestamp(m[2]) };
   m = label.match(/^\s*Comment by (.+?)(?:\s+·|\s*$)/i);
   if (m) return { kind: 'comment', author: stripTimestamp(m[1]), parent: null };
   return { kind: 'unknown', author: null, parent: null };
 }
 // Exact-time pattern for a timestamp description, e.g.
 // "Wednesday 11 November 2026 at 05:43" or "5 November at 21:02".
 var EXACT_RE = /(?:(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\s+)?\d{1,2}\s+[A-Za-z]+\s+(?:\d{4}\s+)?at\s+\d{1,2}:\d{2}/i;
 var LABEL_RE = /(\d+\s+(?:second|minute|hour|day|week|month|year)s?\s+ago|\d+mo|\d+[smhdw]|Yesterday(?:\s+at\s+.*)?|Just now)\s*$/i;
 var LABEL_LINE_RE = /^(\d+[smhdw]|\d+mo|\d+\s+(second|minute|hour|day|week|month|year)s?\s+ago|Yesterday|Just now)$/i;
 // Per-article timestamps: posted_at_label is the visible relative
 // label (aria-label trailing timestamp, else the leading timestamp
 // line of the article text); posted_at_exact is the timestamp
 // element's title attribute, else the text of the element its
 // aria-describedby points at — whichever matches the exact-time
 // pattern. Both may be null when Facebook shows neither.
 function timestampInfo(art) {
   var label = null;
   var exact = null;
   var ariaLabel = '';
   try { ariaLabel = art.getAttribute('aria-label') || ''; } catch (e) {}
   var lm = ariaLabel.match(LABEL_RE);
   if (lm) label = lm[1].trim();
   var described = [];
   try {
     var els = art.querySelectorAll('[title], [aria-describedby]');
     for (var ei = 0; ei < els.length; ei++) {
       var el = els[ei];
       var title = el.getAttribute('title') || '';
       var tm = title.match(EXACT_RE);
       if (tm) { exact = tm[0]; break; }
       var ids = (el.getAttribute('aria-describedby') || '').split(/\s+/);
       for (var di = 0; di < ids.length; di++) {
         if (!ids[di]) continue;
         var target = document.getElementById(ids[di]);
         if (!target) continue;
         var dtxt = (target.textContent || '').trim();
         var dm = dtxt.match(EXACT_RE);
         if (dm) { exact = dm[0]; described.push(dtxt); break; }
       }
       if (exact) break;
     }
   } catch (e) {}
   if (!label) {
     var lines = ownText(art).split('\n');
     for (var li = 0; li < lines.length; li++) {
       var line = (lines[li] || '').trim();
       if (LABEL_LINE_RE.test(line)) { label = line; break; }
     }
   }
   return { label: label, exact: exact };
 }
 // The comment's own id lives in its timestamp permalink
 // (...?comment_id=123 or ...&reply_comment_id=456).
 function commentIds(art) {
   var out = { comment_id: null, reply_comment_id: null };
   try {
     var as = art.querySelectorAll('a[href*="comment_id="]');
     for (var ci = 0; ci < as.length; ci++) {
       var h = as[ci].getAttribute('href') || '';
       var m1 = h.match(/[?&]comment_id=(\d+)/);
       var m2 = h.match(/[?&]reply_comment_id=(\d+)/);
       if (m1 || m2) {
         out.comment_id = m1 ? m1[1] : null;
         out.reply_comment_id = m2 ? m2[1] : null;
         break;
       }
     }
   } catch (e) {}
   return out;
 }
 function buildCommentTree(articles) {
   var roots = [];
   var flat = [];
   for (var i = 0; i < articles.length; i++) {
     var art = articles[i];
     var author = firstProfileLink(art);
     if (!author) {
       var kind0 = articleKind(art);
       if (kind0.author) author = { name: kind0.author, url: null };
     }
     if (!author) continue;
     var ctext = cleanCommentText(ownText(art), author.name);
     if (!ctext) continue;
     var kind = articleKind(art);
     var ts = timestampInfo(art);
     var node = { author_name: author.name, author_url: author.url, text: ctext,
                  posted_at_label: ts.label, posted_at_exact: ts.exact, replies: [] };
     var cids = commentIds(art);
     node.fb_comment_id = cids.reply_comment_id || cids.comment_id;
     node.fb_parent_comment_id = cids.reply_comment_id ? cids.comment_id : null;
     if (kind.kind === 'reply') {
       var parent = null;
       for (var j = flat.length - 1; j >= 0; j--) {
         if (flat[j].author_name === kind.parent) { parent = flat[j]; break; }
       }
       if (!parent) {
         for (var k = roots.length - 1; k >= 0; k--) {
           parent = roots[k]; break;
         }
       }
       if (parent) parent.replies.push(node);
       else roots.push(node);
     } else {
       roots.push(node);
     }
     flat.push(node);
   }
   return roots;
 }
 function cleanPostText(raw, authorName) {
   var t = raw;
   if (authorName && t.indexOf(authorName) !== -1) {
     t = t.split(authorName).join(' ');
   }
   t = t.replace(/'s post\b/g, ' ');
   t = t.replace(/\bFollow\b/g, ' ');
   t = t.replace(/^\s*(\d+\s+(second|minute|hour|day|week|month|year)s?\s+ago|\d+[smhdw]|\d+mo|Yesterday at [^ ]+ [^ ]+|Just now)\s*/i, ' ');
   t = t.replace(/(?:Facebook\s+){2,}/gi, ' ');
   var lines = t.split('\n').map(function (s) { return s.trim(); })
     .filter(function (s) { return s.length > 0; });
   lines = lines.filter(function (s) {
     if (/^Facebook$/i.test(s)) return false;
     if (/^View \d+ repl(?:y|ies)$/i.test(s)) return false;
     if (/^Most relevant$/i.test(s)) return false;
     if (/^Comment as /i.test(s)) return false;
     return true;
   });
   while (lines.length > 1) {
     var last = lines[lines.length - 1];
     if (/^(Comment|Share|React|Like|Most relevant|See who reacted.*|View .* replies?)$/i.test(last) ||
         /^\d+(\.\d+)?[KM]?$/.test(last)) {
       lines.pop();
     } else break;
   }
   return lines.join(' ').replace(/\s+/g, ' ').trim();
 }
 var dialogs = document.querySelectorAll('div[role="dialog"]');
 for (var di = 0; di < dialogs.length; di++) {
   var dlg = dialogs[di];
   var dlgText = (dlg.innerText || '');
   if (!/'s post/i.test(dlgText)) continue;
   var author = null;
   var hm = (dlg.innerText || '').match(/^\s*(.+?)'s post\b/im);
   var headingName = hm ? hm[1].trim() : null;
   if (headingName) {
     var links = dlg.querySelectorAll('a[href]');
     for (var li = 0; li < links.length; li++) {
       var url = profileFromHref(links[li].getAttribute('href') || '');
       if (!url) continue;
       var nm = (links[li].innerText || '').trim();
       if (nm && nm === headingName) { author = { name: nm, url: url }; break; }
     }
     if (!author) author = { name: headingName, url: null };
   }
   if (!author) author = firstProfileLink(dlg);
   if (!author) continue;
   var postText = cleanPostText(ownText(dlg), author.name);
   var articles = dlg.querySelectorAll('div[role="article"]');
   // The dialog header states the total ("229 comments") — the
   // completeness check compares the collected count against it.
   var tm = dlgText.match(/([\d,]+)\s+comments/i);
   return { author_name: author.name, author_url: author.url, text: postText,
            comment_total: tm ? parseInt(tm[1].replace(/,/g, ''), 10) : null,
            comments: buildCommentTree(articles) };
 }
 return null;
}"""

# JS: click expand buttons so hidden content enters the DOM — "See more"
# (truncated post/comment text), "View more comments" / "View previous
# comments" (hidden comments), "View replies" / "N replies" (comment
# replies). Returns how many buttons it clicked (cap 15 per call).
# In the single-post dialog there is no "View more comments" button —
# scrolling the dialog loads more comments — but the "View N replies"
# buttons here are what reveal replies. Test doubles return 0 when
# they see the "expand-buttons" marker.
_EXPAND_JS = r"""() => {
 /* expand-buttons */
 const pats = [/see more/i, /view more comments/i, /view more answers/i, /view previous comments/i,
 /view .*replies/i, /^\d+ replies?$/i, /show .*replies/i, /view all comments/i];
 const els = [];
 document.querySelectorAll('div[role="button"], span, a').forEach(el => {
   const t = (el.innerText || '').trim();
   if (!t || t.length > 60) return;
   if (pats.some(p => p.test(t))) els.push(el);
 });
 let clicked = 0;
 for (const el of els.slice(0, 15)) {
   try { el.click(); clicked++; } catch (e) {}
 }
 return clicked;
}"""

# JS: how many article-ish elements are currently in the DOM —
# literal <article> tags AND div[role="article"] (the live feed
# uses literal <article> tags; the dialog's comments use the role
# form). Used to wait for the feed to actually render before the
# first extraction. Test doubles return their canned count when
# they see "article-count".
_ARTICLE_COUNT_JS = r"""() => {
 /* article-count */
 try { return document.querySelectorAll('article, div[role="article"]').length; }
 catch (e) { return 0; }
}"""

# JS: state of the single-post dialog for the exhaustiveness loop —
# the post's stated comment total (dialog stats "229 comments", else
# the Comment button aria-label), how many top-level comment articles
# ("Comment by ...") have loaded, and how many "Loading..."
# placeholder articles remain. Test doubles return their canned
# state when they see "dialog-state".
_DIALOG_STATE_JS = r"""() => {
 /* dialog-state */
 const dlg = document.querySelector('div[role="dialog"]');
 if (!dlg) return null;
 function toNum(s) {
   const m = /(\d[\d.,]*)\s*([KM])?/i.exec(s || '');
   if (!m) return null;
   if (m[2]) return Math.round(parseFloat(m[1].replace(/,/g, '')) * (m[2].toUpperCase() === 'K' ? 1e3 : 1e6));
   return parseInt(m[1].replace(/[.,]/g, ''), 10);
 }
 let total = null;
 const txt = dlg.innerText || '';
 const m = txt.match(/([\d,]+)\s+comments/i);
 if (m) total = parseInt(m[1].replace(/,/g, ''), 10);
 if (total === null) {
   for (const el of dlg.querySelectorAll('[aria-label]')) {
     const lab = el.getAttribute('aria-label') || '';
     const cm = lab.match(/Comment on (.+?)'s post,\s*(\d[\d.,]*\s*[KM]?)\s+comments?/i);
     if (cm) { total = toNum(cm[2]); break; }
   }
 }
 let top = 0, loading = 0;
 for (const art of dlg.querySelectorAll('div[role="article"]')) {
   const lab = art.getAttribute('aria-label') || '';
   if (/^\s*Comment by /i.test(lab)) top++;
   if (/^\s*Loading\.\.\./.test((art.innerText || ''))) loading++;
 }
 return {total: total, top_comments: top, loading: loading};
}"""

# JS: scroll the single-post dialog down one screen so more comments
# load (the dialog has no "View more comments" button).
_DIALOG_SCROLL_JS = r"""() => {
 /* dialog-scroll */
 const dlg = document.querySelector('div[role="dialog"]');
 if (!dlg) return false;
 dlg.scrollTop = dlg.scrollTop + dlg.clientHeight;
 return true;
}"""


# ----------------------------------------------------------------------
# Ported from ~/workspace/client-hunting/app/facebook.py (the tested
# sources finder). These helpers + methods are VERBATIM copies of the
# proven code — do not "improve" them without a live reason. They
# power keyword search, the comments gate, join/leave and the member
# count used by the collect-sources job (see jobs.py).
# ----------------------------------------------------------------------

# URL path segments that are never a person/page profile.
_NAV_PATHS = {
    "search",
    "groups",
    "pages",
    "events",
    "marketplace",
    "watch",
    "login",
    "settings",
    "notifications",
    "messages",
    "friends",
    "photos",
    "videos",
    "reels",
    "reel",
    "video",
    "photo",
    "story",
    "gaming",
    "fundraisers",
    "saved",
    "bookmarks",
    "home",
    "privacy",
    "help",
    "about",
    "ads",
    "business",
    "developers",
    "policies",
    "dialog",
    "plugins",
    "sharer",
    "tr",
    "campaign",
    "boost",
    "live",
    "stories",
    "groups_feed",
    "profile.php",
    # Facebook internal product pages — these appear as links in group
    # and page chrome (e.g. "Creator Dashboard" in a group header) and
    # must NEVER become a lead. A real person is never named after one
    # of these; a false lead here destroys trust in Step 1 quality.
    "professional_dashboard",
    "professional",
    "creator_studio",
    "monetization",
    "creator",
    "creators",
    "insights",
    "publishing_tools",
    "ads_manager",
    "business_suite",
    "meta_business_suite",
    "commerce_manager",
    "creator_support",
    "support_inbox",
    "activity_log",
    "memories",
    "feeds",
    "explore",
    "discover",
    "jobs",
    "offers",
    "services",
    "notes",
    "weather",
    "birthdays",
    "subscriptions",
    "payments",
    "orders",
    "apps",
    "games",
    "instant_games",
    "shows",
    "places",
    "local",
    "community",
    "support",
    "directory",
    "nearby",
    "meta",
    "ai",
}

_FILE_EXT_RE = re.compile(
    r"\.(jpg|jpeg|png|gif|webp|svg|html|htm|php|pdf|mp4|css|js|json|ico)(\?|#|$)", re.I
)


def _clean_text(text: str, limit: int = 200) -> str:
    """Collapse whitespace and truncate a snippet for logging."""
    return re.sub(r"\s+", " ", text or "").strip()[:limit]


def _same_url(a: str, b: str) -> bool:
    """Same Facebook page, ignoring scheme/host case, a trailing
    slash and any query/fragment — a feed already open at the
    target URL must not be reloaded (a same-URL reload of a heavy
    feed is slow and can time out even with the goto retry)."""

    def norm(u):
        try:
            p = urlparse((u or "").strip())
            return (p.scheme.lower(), p.netloc.lower(), (p.path.rstrip("/") or "/"))
        except Exception:
            return ("", "", (u or "").strip().rstrip("/"))

    return bool(a and b) and norm(a) == norm(b)


# ----------------------------------------------------------------------
# Member counts
# ----------------------------------------------------------------------

_MEMBER_COUNT_RE = re.compile(
    r"(\d[\d,]*\.?\d*)\s*([KMkm]?)\s*(members?|followers?)", re.I
)


def _parse_member_count(text: str) -> int | None:
    """Parse a member/follower count from nearby text, or None.

    Handles "12K members" (12000), "1,234 members" (1234),
    "5.2K followers" (5200), "10k followers" (10000) and
    "1.2M members" (1200000). Returns None when no count pattern
    matches — a missing count must never block a run.
    """
    if not text:
        return None
    try:
        m = _MEMBER_COUNT_RE.search(str(text))
        if not m:
            return None
        num = float(m.group(1).replace(",", ""))
        suffix = (m.group(2) or "").upper()
        if suffix == "K":
            num *= 1_000
        elif suffix == "M":
            num *= 1_000_000
        return int(num)
    except Exception:
        return None


def _clean_title(title: str) -> str:
    """Strip a trailing ' | Facebook' suffix from a page title."""
    title = _clean_text(title or "", 120)
    title = re.sub(r"\s*\|\s*Facebook\s*$", "", title, flags=re.I).strip()
    return title


# JS: walk an anchor's ancestors (bounded) to the nearest container
# whose text is longer than the link text. Prefers a [role="article"]
# or comment-like container; falls back to the first longer ancestor.
_COMMENT_JS = (
    "(el) => {"
    " if (!el) return '';"
    " const linkText = (el.innerText || '').trim();"
    " let node = el.parentElement; let fallback = '';"
    " for (let i = 0; i < 10 && node; i++) {"
    "   const t = (node.innerText || '').trim();"
    "   if (t && t.length > linkText.length + 10) {"
    "     if (!fallback) fallback = t;"
    "     const role = node.getAttribute ? node.getAttribute('role') : null;"
    "     const html = (node.outerHTML || '').slice(0, 2000);"
    "     if (role === 'article' || /comment/i.test(html)) return t.slice(0, 500);"
    "   }"
    "   node = node.parentElement;"
    " }"
    " return fallback.slice(0, 500);"
    "}"
)

# JS: same ancestor walk, but any longer container counts (used for the
# member/follower count printed near a group/page result card).
_NEARBY_JS = (
    "(el) => {"
    " if (!el) return '';"
    " const linkText = (el.innerText || '').trim();"
    " let node = el.parentElement;"
    " for (let i = 0; i < 10 && node; i++) {"
    "   const t = (node.innerText || '').trim();"
    "   if (t && t.length > linkText.length + 10) return t.slice(0, 1000);"
    "   node = node.parentElement;"
    " }"
    " return '';"
    "}"
)

# JS: count posts + comments straight from the Comment buttons'
# aria-labels ("Comment on X's post, 223 comments"). One button = one
# post, the sum = the total. In the group feed the posts are NOT
# div[role="article"] (those are the comments themselves), so article
# iteration finds no posts at all — the button count IS the post
# count. Test doubles return their canned data when they see
# "gate-count".
_GATE_COUNT_JS = (
    "() => {"
    " /* gate-count */"
    " const RE = /(\\d[\\d.,]*\\s*[KM]?)\\s+comments?\\b/i;"
    " const toNum = s => {"
    "   const m = /(\\d[\\d.,]*)\\s*([KM])?/i.exec(s || '');"
    "   if (!m) return 0;"
    "   if (m[2]) return Math.round(parseFloat(m[1].replace(/,/g, '')) * (m[2].toUpperCase() === 'K' ? 1e3 : 1e6));"
    "   return parseInt(m[1].replace(/[.,]/g, ''), 10);"
    " };"
    " let posts = 0, total = 0, active = 0; const seen = new Set();"
    " for (const el of document.querySelectorAll('[aria-label]')) {"
    "   const lab = el.getAttribute('aria-label') || '';"
    "   const m = RE.exec(lab);"
    "   if (m && !seen.has(el)) { seen.add(el); posts++; const n = toNum(m[1]); total += n; if (n > 0) active++; }"
    " }"
    " return {posts: posts, comments: total, active: active};"
    "}"
)

# JS: are "Loading..." placeholders still present in the feed?
# Facebook lazy-loads the group feed — only ~1 post is on the
# first screen and more arrive as you scroll, with empty
# "Loading..." placeholder articles in between. A gate count taken
# while placeholders remain undercounts. Test doubles return their
# canned data when they see "feed-loading".
_FEED_LOADING_JS = (
    "() => {"
    " /* feed-loading */"
    " const arts = document.querySelectorAll('article, [role=\"article\"]');"
    " for (const a of arts) {"
    "   const t = (a.innerText || '').trim();"
    "   if (t === 'Loading...' || t.indexOf('Loading...') === 0) return {loading: true};"
    " }"
    " return {loading: false};"
    "}"
)

# JS: diagnostic for the comment-count check — how many [aria-label]
# elements exist inside feed articles, how many carry a comment total
# ("142 comments"), and how many look like the Comment action button
# (label contains "comment" but is not a "view more" link) with a
# number in their visible text. This tells us, on a live run, which
# signal the count parsing can actually see. Test doubles return None
# for unknown JS, so the diagnostic is zeros there.
_DIAG_ARIA_JS = (
    "() => {"
    " /* diag-aria */"
    " let total = 0, matched = 0, btns = 0, btnNums = 0; const samples = [];"
    " const articles = document.querySelectorAll('div[role=\"article\"]');"
    " for (const art of articles) {"
    "   const labelled = art.querySelectorAll('[aria-label]');"
    "   for (const el of labelled) {"
    "     total++;"
    "     const lab = (el.getAttribute('aria-label') || '').trim();"
    "     if (/([\\d,]+)\\s+comments?/i.test(lab)) {"
    "       matched++;"
    "       if (samples.length < 3) samples.push(lab.slice(0, 80));"
    "     }"
    "     if (/comment/i.test(lab) && !/view more/i.test(lab) && !/view previous/i.test(lab) && !/replies/i.test(lab)) {"
    "       btns++;"
    "       const t = (el.innerText || '').trim();"
    "       if (/[\\d,]+/.test(t)) { btnNums++; if (samples.length < 3) samples.push('btn:' + t.slice(0, 40)); }"
    "     }"
    "   }"
    " }"
    " const parentBtns = [];"
    " const first = articles[0];"
    " if (first && first.parentElement) {"
    "   const pbtns = first.parentElement.querySelectorAll('[role=\"button\"]');"
    "   for (const b of pbtns) {"
    "     if (parentBtns.length >= 8) break;"
    "     parentBtns.push(((b.getAttribute('aria-label') || '') + ' | ' + (b.textContent || '').trim()).slice(0, 80));"
    "   }"
    " }"
    " return {total: total, matched: matched, btns: btns, btnNums: btnNums, samples: samples, parentBtns: parentBtns};"
    "}"
)

# JS: read the messages of ONE open Messenger conversation. Marker "chat-thread-messages".
# Round 4: it reads ONLY the message pane of a real conversation - never the contacts list, the
# "new message" screen, the sidebar or any UI text - and fails closed: when it cannot find the
# conversation it returns {"rejected": why} and nothing is read.
# Returns {"header": name shown on top, "rows": [{text, side}]} in DOM order; side is "me" /
# "them" / "unknown" (screen-reader label or sender heading first, bubble alignment second).
_THREAD_MESSAGES_JS = r"""() => {
 /* chat-thread-messages */
 const SKIP = '[role="navigation"],[role="complementary"],[role="listbox"],[role="option"],[role="banner"],[role="menu"],[role="dialog"]';
 const norm = s => (s || '').replace(/\s+/g, ' ').trim();
 if (/\/messages\/new(\/|$)/.test(location.pathname)) return {rejected: 'new message screen'};
 const main = document.querySelector('[role="main"]');
 if (!main) return {rejected: 'no conversation pane'};
 if (main.querySelector('input[aria-label^="Send message to" i], input[placeholder="To:" i], input[aria-label="To:" i], [role="combobox"][aria-label^="To" i]'))
   return {rejected: 'new message screen'};
 const box = main.querySelector('div[contenteditable="true"]');
 if (!box) return {rejected: 'no message box'};
 const pane = main.querySelector('[aria-label^="Messages in conversation" i]')
   || main.querySelector('[role="grid"][aria-label*="message" i]')
   || main.querySelector('[role="log"]') || main.querySelector('[role="grid"]');
 const rows = Array.from((pane || main).querySelectorAll('[role="row"]')).filter(r => !r.closest(SKIP));
 if (!rows.length) return {rejected: 'no message rows'};
 let header = '';
 for (const h of main.querySelectorAll('h1, h2, [role="heading"]')) {
   if (pane && pane.contains(h)) continue;
   const t = norm(h.innerText); if (t && t.length < 80) { header = t; break; }
 }
 if (!header && pane) header = norm((pane.getAttribute('aria-label') || '').replace(/^messages in conversation (with|titled)\s*/i, ''));
 const pr = (pane || main).getBoundingClientRect();
 const mid = pr.left + pr.width / 2;
 const out = [];
 let sender = '';
 for (const row of rows) {
   const labels = [row.getAttribute('aria-label') || ''].concat(Array.from(row.querySelectorAll('[aria-label]')).slice(0, 6).map(e => e.getAttribute('aria-label') || ''));
   const head = row.querySelector('h3, h4, h5, h6');
   const headText = head ? norm(head.innerText || head.textContent) : '';
   if (headText) sender = headText;
   const mineByLabel = labels.some(l => /^(you sent|you replied|sent by you)\b/i.test(norm(l))) || /^you sent\b/i.test(headText);
   const leaves = Array.from(row.querySelectorAll('div[dir="auto"], span[dir="auto"]')).filter(n =>
     !n.querySelector('div[dir="auto"], span[dir="auto"]') && !n.closest('a, h1, h2, h3, h4, h5, h6, [role="button"], [contenteditable="true"]') && !n.closest(SKIP));
   for (const n of leaves) {
     const text = norm(n.innerText);
     if (!text) continue;
     const r = n.getBoundingClientRect();
     if (!r.width) continue;
     let side = 'unknown';
     const center = r.left + r.width / 2;
     if (mineByLabel) side = 'me';
     else if (headText && !/^you\b/i.test(headText)) side = 'them';
     else if (center > mid + 20) side = 'me';
     else if (center < mid - 20) side = 'them';
     else continue;   // centred text = system line (dates, "secured with encryption", ...)
     if (out.length && out[out.length - 1].text === text && out[out.length - 1].side === side) continue;
     out.push({text: text, side: side});
   }
 }
 return {header: header, rows: out};
}"""



# JS: the state of THE conversation composer (marker "lh-composer-state").
# The composer is looked up INSIDE [role="main"] (the conversation pane)
# with an exact "Message" aria-label first — a docked chat popup for
# another person also has a contenteditable aria-label*="Message" box,
# and picking the page-wide ".last" one sent messages to the wrong
# person. A compose popup marked data-lh-target="1" (chat_open proved
# it is the right person) wins over the main pane. Returns
# {found, text, ariaLabel, inMain}; text is what the box really holds.
_COMPOSER_STATE_JS = r"""() => {
 /* lh-composer-state */
 const marked = document.querySelector('div[contenteditable="true"][data-lh-target="1"]');
 const main = document.querySelector('[role="main"]');
 let box = marked || null;
 if (!box && main) {
   box = main.querySelector('div[contenteditable="true"][aria-label="Message"]')
     || main.querySelector('div[contenteditable="true"][aria-label^="Message " i]')
     || main.querySelector('div[contenteditable="true"]')
     || main.querySelector('textarea[aria-label="Message"]')
     || main.querySelector('textarea');
 }
 if (!box) return {found: false, text: '', ariaLabel: '', inMain: false};
 return {found: true, text: box.innerText || box.value || '',
         ariaLabel: box.getAttribute('aria-label') || '',
         inMain: !!(main && main.contains(box))};
}"""

# JS: expand truncated ("See more") message rows inside the
# conversation pane and scroll the pane to the newest message
# (marker "lh-expand-thread"). Sidebar previews are never touched:
# only [role="main"] is searched. Returns {clicked}.
_EXPAND_THREAD_JS = r"""() => {
 /* lh-expand-thread */
 const main = document.querySelector('[role="main"]');
 if (!main) return {clicked: 0};
 let clicked = 0;
 for (const el of main.querySelectorAll('[role="button"], button, a, span')) {
   const t = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
   if (/^see more$/i.test(t)) { try { el.click(); clicked++; } catch (e) {} }
 }
 const pane = main.querySelector('[aria-label^="Messages in conversation" i]')
   || main.querySelector('[role="grid"]') || main.querySelector('[role="log"]');
 let scroller = pane;
 for (let i = 0; scroller && i < 6; i++) {
   if (scroller.scrollHeight > scroller.clientHeight + 40) break;
   scroller = scroller.parentElement;
 }
 if (scroller) scroller.scrollTop = scroller.scrollHeight;
 return {clicked: clicked};
}"""

# JS: text of the conversation pane only (marker "lh-main-text") —
# never the sidebar, whose preview of our own message made an unsent
# message look verified. Returns the text or null.
_MAIN_TEXT_JS = r"""() => {
 /* lh-main-text */
 const main = document.querySelector('[role="main"]');
 return main ? (main.innerText || '') : null;
}"""

# JS: who the open conversation is with (marker
# "lh-conversation-header"): the heading inside [role="main"], or the
# message pane's aria-label. Returns {header}.
_CONVERSATION_HEADER_JS = r"""() => {
 /* lh-conversation-header */
 const main = document.querySelector('[role="main"]');
 if (!main) return {header: ''};
 const pane = main.querySelector('[aria-label^="Messages in conversation" i]');
 for (const h of main.querySelectorAll('h1, h2, [role="heading"]')) {
   if (pane && pane.contains(h)) continue;
   const t = (h.innerText || '').replace(/\s+/g, ' ').trim();
   if (t && t.length < 80) return {header: t};
 }
 if (pane) return {header: (pane.getAttribute('aria-label') || '')
   .replace(/^messages in conversation (with|titled)\s*/i, '').trim()};
 return {header: ''};
}"""


def _comment_text_for(page, anchor) -> str:
    """Comment text the anchor belongs to, or "".

    Test doubles can supply it directly via a ``comment_text``
    attribute on the anchor; otherwise the ancestor walk above runs
    through ``page.evaluate``. Never raises.
    """
    try:
        supplied = getattr(anchor, "comment_text", None)
        if isinstance(supplied, str) and supplied.strip():
            return _clean_text(supplied, 500)
    except Exception:
        pass
    try:
        text = page.evaluate(_COMMENT_JS, anchor)
    except Exception:
        return ""
    try:
        return _clean_text(text or "", 500)
    except Exception:
        return ""


def _nearby_text_for(page, anchor) -> str:
    """Text of the nearest ancestor container holding the anchor.

    Test doubles can supply it via a ``nearby_text`` (or
    ``member_count_text``) attribute; otherwise the ancestor walk
    above runs through ``page.evaluate``. Never raises.
    """
    try:
        for attr in ("member_count_text", "nearby_text"):
            supplied = getattr(anchor, attr, None)
            if isinstance(supplied, str) and supplied.strip():
                return _clean_text(supplied, 1000)
    except Exception:
        pass
    try:
        text = page.evaluate(_NEARBY_JS, anchor)
    except Exception:
        return ""
    try:
        return _clean_text(text or "", 1000)
    except Exception:
        return ""


def _found_via_for_label(label: str) -> str:
    """found_via for a _collect_from_links label.

    "comment" when the label is a comments source (group_comments /
    page_comments); "search" for search results and friend lists
    (both are search-style discovery, not a comment).
    """
    label = (label or "").lower()
    if "comment" in label:
        return "comment"
    return "search"


def _activity(ctx: dict | None, kind: str, msg: str) -> None:
    try:
        fn = (ctx or {}).get("activity")
        if callable(fn):
            fn(kind, msg)
    except Exception:
        pass


def _blocked(ctx: dict | None, reason: str) -> None:
    try:
        fn = (ctx or {}).get("blocked")
        if callable(fn):
            fn(reason)
    except Exception:
        pass


def _should_stop(ctx: dict | None) -> bool:
    try:
        fn = (ctx or {}).get("should_stop")
        return bool(fn()) if callable(fn) else False
    except Exception:
        return False


def _pace(ctx: dict | None) -> None:
    try:
        fn = (ctx or {}).get("pace")
        if callable(fn):
            fn()
    except Exception:
        pass


def _note(ctx: dict | None, msg: str) -> None:
    try:
        fn = (ctx or {}).get("note")
        if callable(fn):
            fn(msg)
    except Exception:
        pass


def _stage(ctx: dict | None, stage: str, detail: str = "") -> None:
    """Report a send step (first-message send only).

    The callback lives on ctx["stage"] when the caller wants it
    (chat.start_chat sets one); every other caller — the watcher
    included — has none, so this is a silent no-op for them. Never
    raises, never changes the send.
    """
    try:
        fn = (ctx or {}).get("stage")
        if callable(fn):
            fn(stage, detail)
    except Exception:
        pass


DECLINED_COMMENT = "Facebook declined the comment - open it on Facebook and press See feedback"

# A comment Facebook is holding for approval is NOT published yet: it
# shows "Pending" to its author but nobody else can see it. It must
# never be reported as posted/sent — only a comment Facebook has
# actually published counts. (Atharv: the app said "Comment sent"
# while Facebook showed Pending.)
PENDING_COMMENT = "comment is pending - waiting for group admin approval"


class _StableBlocked(Exception):
    """Internal control flow for a detected Facebook block marker."""


class CommentResult(dict):
    """post_comment result: {ok, detail, posted_url, pending}.

    A dict for callers that want the exact comment permalink
    (comment_flow._normalise_result), while still unpacking and
    comparing as the legacy (ok, detail) tuple.
    """

    def __init__(self, ok: bool, detail: str, posted_url: str = "",
                 pending: bool = False) -> None:
        super().__init__(ok=bool(ok), detail=detail or "",
                         posted_url=posted_url or "",
                         permalink=posted_url or "",
                         pending=bool(pending))

    def __iter__(self):
        yield self["ok"]
        yield self["detail"]

    def __eq__(self, other):
        if isinstance(other, (tuple, list)):
            return (self["ok"], self["detail"]) == tuple(other)
        return super().__eq__(other)


class FacebookWorker:
    """Facebook browsing worker. Methods take a live ``page`` + ``ctx``."""

    key = "facebook"
    display_name = "Facebook"
    base_url = "https://www.facebook.com"
    login_url = "https://www.facebook.com/login"
    home_url = "https://www.facebook.com"

    # Selectors that prove a signed-in top bar. One list for both
    # check_session and the retry diagnostic below, so the
    # diagnostic can never report different selectors than the
    # check itself uses. (label, selector) pairs.
    _LOGGED_IN_SELECTORS = (
        ("Your profile", 'a[aria-label="Your profile"]'),
        ("Account", 'a[aria-label="Account"]'),
        ("/me/", 'a[href="/me/"]'),
        ("Messenger", '[aria-label="Messenger"]'),
    )

    # ------------------------------------------------------------------
    # Login / block detection
    # ------------------------------------------------------------------
    def check_session(self, page: Page, ctx: dict | None = None) -> str:
        """Classify the current page: ok | logged_out | checkpoint |
        blocked | empty. Never raises.

        'empty' means the page never rendered any content — different
        from logged out, and it must not be treated as "0 results".
        A login prompt ("log in to continue") is logged_out, never a
        block. Login wall is checked before generic block markers.
        """
        try:
            url = (page.url or "").lower()
        except Exception:
            url = ""
        try:
            title = page.title() or ""
        except Exception:
            title = ""
        try:
            body = page.inner_text("body") or ""
        except Exception:
            body = ""
        low = body.lower()
        if "/checkpoint" in url or "checkpoint" in url:
            return "checkpoint"
        if "verify your identity" in low or "checkpoint" in low or "confirm you're human" in low or "confirm you are human" in low:
            return "checkpoint"
        try:
            if page.locator('input[type="password"]').count() > 0:
                return "logged_out"
        except Exception:
            pass
        if "/login" in url:
            return "logged_out"
        if title.strip().lower() in ("log in", "login", "log into facebook"):
            return "logged_out"
        if "log in to continue" in low:
            return "logged_out"
        for marker in BLOCK_MARKERS:
            if marker in low:
                return "blocked"
        # Logged-in chrome present -> ok even if the body is thin.
        for _label, selector in self._LOGGED_IN_SELECTORS:
            try:
                if page.locator(selector).count() > 0:
                    return "ok"
            except Exception:
                continue
        if not body.strip():
            try:
                links = page.query_selector_all("a[href]")
            except Exception:
                links = []
            if not links:
                return "empty"
        return "ok"

    def check_session_with_retry(
        self, page: Page, ctx: dict | None = None, retries: int = 3, delay: float = 0.5
    ) -> str:
        """Re-check the session, retrying ONLY a transient "empty".

        Gemini's diagnosis of the live second-press failure: on the
        second Scrap the check runs immediately on the already-open
        page, and if Facebook's SPA is mid re-hydration / feed
        update at that instant, every read momentarily returns
        empty or throws — a false-positive "empty". A non-empty
        state (ok / logged_out / checkpoint / blocked) is a real
        answer and returns at once, with no extra attempts. When
        the page stays "empty" after all retries, one diagnostic
        note names what the page actually looked like. Never
        raises.
        """
        attempts = max(1, retries)
        state = "empty"
        for attempt in range(attempts):
            try:
                state = self.check_session(page, ctx)
            except Exception:
                state = "empty"
            if state != "empty":
                return state
            if attempt < attempts - 1:
                try:
                    time.sleep(delay)
                except Exception:
                    pass
        self._note_session_empty(page, ctx, attempts)
        return "empty"

    def session_diagnostic(self, page: Page) -> dict:
        """Structured detail for a session check: URL, title, body
        length, link count, and each logged-in selector's count
        ("error" when the read itself threw, -1 when the body/link
        read threw). Never raises — a diagnostic must not fail the
        check it explains. Used by the Agent Control page and by
        _note_session_empty (same reads, one place)."""
        try:
            url = page.url or "?"
        except Exception:
            url = "?"
        try:
            title = (page.title() or "")[:80]
        except Exception:
            title = "?"
        try:
            body_len = len(page.inner_text("body") or "")
        except Exception:
            body_len = -1
        try:
            links_count = len(page.query_selector_all("a[href]") or [])
        except Exception:
            links_count = -1
        selectors: dict[str, int | str] = {}
        for label, selector in self._LOGGED_IN_SELECTORS:
            try:
                selectors[label] = page.locator(selector).count()
            except Exception:
                selectors[label] = "error"
        return {
            "url": url,
            "title": title,
            "body_len": body_len,
            "links_count": links_count,
            "selectors": selectors,
        }

    def _note_session_empty(self, page: Page, ctx: dict | None, attempts: int) -> None:
        """Note what the page actually looked like when the session
        check stayed "empty" after all retries: URL, title, body
        length, link count, and each logged-in selector's count
        ("error" when the read itself threw, -1 when the body /
        link read threw). Never raises — a diagnostic must not
        fail the job it explains.
        """
        try:
            d = self.session_diagnostic(page)
            parts = [f"{label}={count}" for label, count in d["selectors"].items()]
            _note(
                ctx,
                f"session check empty after {attempts} attempts: "
                f"url={d['url']}, title={d['title']!r}, body_len={d['body_len']}, "
                f"links_count={d['links_count']}, "
                f"selectors={{{', '.join(parts)}}}",
            )
        except Exception:
            pass

    def session_state(self, page: Page, ctx: dict | None = None) -> dict:
        """Full session snapshot for logs / health."""
        try:
            url = page.url or ""
        except Exception:
            url = "?"
        try:
            title = page.title() or ""
        except Exception:
            title = ""
        try:
            body = page.inner_text("body") or ""
        except Exception:
            body = ""
        try:
            login_form = page.locator('input[type="password"]').count() > 0
        except Exception:
            login_form = False
        checkpoint = "checkpoint" in (url + " " + body).lower()
        try:
            links = len(page.query_selector_all("a[href]"))
        except Exception:
            links = 0
        return {
            "state": self.check_session(page, ctx),
            "url": url,
            "title": title.strip()[:120],
            "body_len": len(body),
            "login_form": login_form,
            "checkpoint": checkpoint,
            "links": links,
        }

    def search_url(self, keyword: str, kind: str = "groups") -> str:
        """Facebook search URL for ``keyword`` ("groups" or "pages").

        Single place that builds the search URL, so the session
        check and the search itself can never disagree about it.
        """
        return f"{self.base_url}/search/{kind}?q={quote(keyword)}"

    def verify_session(
        self, page: Page, ctx: dict | None, target_url: str | None = None
    ) -> str:
        """Classify the session, returning 'ok' when it is alive.
        Callers must STOP the job on any non-ok state. Never raises.

        The Facebook home page is NEVER used as the session gate:
        home hangs in this Chromium, so a home load cannot tell a
        live session from a dead one. The check is, in order:
        (0) one bounded readiness wait, so a mid-render page (still
            loading feed content after the previous run's scrolling)
            is not misread as "empty";
        (1) the page the browser is already on — a loaded,
            signed-in group/feed page proves the session with no
            navigation at all. The check retries briefly when it
            reads "empty", so a transient SPA teardown (the live
            second-press failure) does not fail the job;
        (2) the job's own target page (the source's group/page URL
            for scrape/sync, the search URL for collect) — if it
            loads with a live session the job is already where it
            needs to be, so the page is left there for the job's
            own load to reuse. When the browser is ALREADY on the
            target URL the reload is skipped entirely: a same-URL
            reload of a heavy Facebook feed is slow (domcontentloaded
            can exceed the 20s timeout even with the retry) and is
            pure cost when the page is already there. The re-check
            on the already-open target retries "empty" the same way;
        (3) otherwise the actual detected state (logged_out /
            checkpoint / blocked / empty) — an unloaded page is
            reported as "empty", never as "not signed in". On
            failure the path taken is noted AND stored on the
            worker as last_session_path (current URL + state,
            whether the target navigation was skipped or attempted
            and failed) so the job error in the app names the exact
            step that broke — the agent console alone is not
            visible to the user.
        """
        target = (target_url or "").strip()
        target_nav = "no target"
        # The failure path of THIS check only — cleared first so a
        # previous job's failure can never leak into the next one.
        self.last_session_path = None
        try:
            self._wait_ready(page, ctx)
        except Exception:
            pass
        try:
            current_url = page.url or ""
        except Exception:
            current_url = ""
        try:
            state = self.check_session_with_retry(page, ctx)
        except Exception:
            state = "empty"
        if state == "ok":
            return "ok"
        if target:
            if _same_url(current_url, target):
                # Already on the target: wait for it to settle and
                # check as-is — never reload it.
                target_nav = "skipped (already on target)"
                try:
                    self._wait_ready(page, ctx)
                except Exception:
                    pass
                try:
                    state = self.check_session_with_retry(page, ctx)
                except Exception:
                    state = "empty"
                if state == "empty":
                    # The page we are sitting on is dead/hung (typical
                    # after a long scrolled feed). Do NOT give up:
                    # drop it to a blank page and load the target
                    # fresh, then check again.
                    target_nav = "skipped (already on target), reloaded"
                    try:
                        try:
                            page.goto("about:blank", timeout=15000)
                        except Exception:
                            pass
                        if self._goto(
                            page, target, ctx, "session_recover", timeout_ms=45000
                        ):
                            if not self._wait_ready(page, ctx):
                                self._wait_ready(page, ctx)
                            state = self.check_session_with_retry(page, ctx)
                        else:
                            state = "empty"
                            target_nav += " (goto failed)"
                    except Exception as exc:  # noqa: BLE001
                        _note(ctx, f"session recover failed: {exc}")
                        state = "empty"
            else:
                target_nav = "attempted"
                try:
                    if self._goto(
                        page, target, ctx, "session_target", timeout_ms=45000
                    ):
                        if not self._wait_ready(page, ctx):
                            # Slow SPA load: one more bounded readiness
                            # wait before calling the page empty.
                            self._wait_ready(page, ctx)
                        state = self.check_session(page, ctx)
                    else:
                        state = "empty"
                        target_nav = "attempted, goto failed"
                except Exception as exc:  # noqa: BLE001 - never raise
                    _note(ctx, f"session check failed: {exc}")
                    state = "empty"
                    target_nav = "attempted, raised"
        if state != "ok":
            # The path is stored on the worker as well as noted: the
            # agent console is not visible to the user, so jobs.py
            # appends last_session_path to the job's stored error
            # and the app UI shows the exact step that broke.
            self.last_session_path = (
                f"session check: state={state}, "
                f"current_url={current_url or '?'}, "
                f"target_nav={target_nav}"
            )
            _note(
                ctx,
                f"session check failed: state={state} "
                f"current_url={current_url or '?'} "
                f"target={target or 'none'} target_nav={target_nav}",
            )
            if state == "empty":
                _note(
                    ctx,
                    "Facebook session state: empty — the target "
                    "page did not load; the browser may still "
                    "be signed in.",
                )
            else:
                _note(
                    ctx,
                    f"Facebook session state: {state} — sign in to "
                    "Facebook in the agent Chrome window.",
                )
        return state

    # ------------------------------------------------------------------
    # Page loading
    # ------------------------------------------------------------------
    def _goto(
        self,
        page: Page,
        url: str,
        ctx: dict | None,
        label: str,
        timeout_ms: int = 20000,
    ) -> bool:
        """Goto with an explicit timeout + ONE retry on failure.
        Returns True when the navigation completed. Never raises."""
        for attempt in (1, 2):
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                return True
            except Exception as exc:  # noqa: BLE001 - retry once, then give up
                # A heavy Facebook page often hits the domcontentloaded
                # timeout although the navigation already happened and
                # the page is usable. Treat that as loaded - the
                # readiness / session checks decide if it is really OK.
                try:
                    if _same_url(page.url, url):
                        _note(
                            ctx,
                            f"goto {label} timed out but the page "
                            f"is already on the target - continuing",
                        )
                        return True
                except Exception:
                    pass
                if attempt == 1:
                    _note(ctx, f"goto {label} failed, retrying once: {exc}")
                    try:
                        page.wait_for_timeout(3000)
                    except Exception:
                        time.sleep(3)
                    continue
                _note(ctx, f"goto {label} failed after retry: {exc}")
                return False
        return False

    def _wait_ready(
        self, page: Page, ctx: dict | None, timeout_s: float = 10.0, poll_ms: int = 500
    ) -> bool:
        """Poll until the page shows real content (or the bound expires).
        Facebook is a React SPA: domcontentloaded fires long before the
        content renders. Bounded by poll count so it can never hang.
        Never raises."""
        polls = max(1, int(timeout_s * 1000 / poll_ms))
        for _ in range(polls):
            if _should_stop(ctx):
                return False
            try:
                if (page.inner_text("body") or "").strip():
                    return True
            except Exception:
                pass
            try:
                if page.query_selector_all("a[href]"):
                    return True
            except Exception:
                pass
            try:
                if page.locator("h1").count() > 0:
                    return True
            except Exception:
                pass
            try:
                page.wait_for_timeout(poll_ms)
            except Exception:
                time.sleep(poll_ms / 1000.0)
        return False

    def _load(
        self,
        page: Page,
        url: str,
        ctx: dict | None,
        label: str,
        timeout_ms: int = 20000,
    ) -> bool:
        """Load a page: pace, goto+retry, readiness wait, session check.
        Returns True only when the page loaded with a live session.
        On a dead session returns False (noted once) — the caller must
        stop. Never raises."""
        _pace(ctx)
        if not self._goto(page, url, ctx, label, timeout_ms=timeout_ms):
            return False
        self._wait_ready(page, ctx)
        state = self.check_session_with_retry(page, ctx)
        if state == "logged_out" and self.auto_login_prefilled(page, ctx):
            # Facebook showed its login wall with the browser's saved email + password already filled in
            # (owner, 12 Dec: "press Log In by yourself"). One press, then the page is loaded again.
            if self._goto(page, url, ctx, label, timeout_ms=timeout_ms):
                self._wait_ready(page, ctx)
                state = self.check_session_with_retry(page, ctx)
        if state != "ok":
            _note(ctx, f"session {state} on {label}")
            return False
        return True

    # A login wall whose email and password are ALREADY filled in (the browser / BitBrowser profile saved
    # them): press its Log In button, once in a while. The agent never types, reads or stores a
    # credential - it only presses the button of a form that is already complete - and it never tries
    # again when Facebook answers with a security check.
    _LOGIN_PRESS_GAP_SECONDS = 20 * 60
    _last_login_press: dict = {}  # per browser context: one account's press must not block another's

    _FILLED_LOGIN_JS = r"""() => {
      const vis = (e) => { const r = e.getBoundingClientRect(); return r.width > 20 && r.height > 8 &&
        (!e.checkVisibility || e.checkVisibility({visibilityProperty: true})); };
      // Chrome hides an AUTOFILLED password from page scripts (value is '' until a user gesture), but the
      // field still matches :-webkit-autofill - that is how a saved login looks (1.8.40 live test).
      const filled = (e) => (e.value || '').length > 0 || (() => { try { return e.matches(':-webkit-autofill') || e.matches(':autofill'); } catch (x) { return false; } })();
      for (const pass of document.querySelectorAll('input[type="password"]')) {
        if (!vis(pass) || !filled(pass)) continue;
        let root = pass.closest('form') || pass.closest('[role="dialog"]') || pass.parentElement;
        for (let i = 0; i < 4 && root && !root.querySelector('input[type="text"], input[type="email"], input[name="email"]'); i++) root = root.parentElement;
        if (!root) continue;
        const user = Array.from(root.querySelectorAll('input[type="text"], input[type="email"], input[name="email"]'))
          .find(e => vis(e) && filled(e));
        if (!user) continue;
        const btn = Array.from(root.querySelectorAll('button, [role="button"], input[type="submit"]'))
          .find(b => vis(b) && /^log ?in$/i.test(((b.innerText || b.value || '')).trim()));
        if (!btn) continue;
        for (const o of document.querySelectorAll('[data-lh-login]')) o.removeAttribute('data-lh-login');
        btn.setAttribute('data-lh-login', '1');
        return true;
      }
      return false;
    }"""

    def auto_login_prefilled(self, page: Page, ctx: dict | None = None) -> bool:
        """Press Log In on a login wall whose email and password are already filled. True when the
        press was made AND the login wall is gone afterwards. Never raises."""
        import time as _t

        try:
            key = id(page.context)
            if _t.time() - FacebookWorker._last_login_press.get(key, 0.0) < self._LOGIN_PRESS_GAP_SECONDS:
                return False
            if not page.evaluate(self._FILLED_LOGIN_JS):
                return False
            FacebookWorker._last_login_press[key] = _t.time()
            _note(ctx, "Facebook showed its login wall with the saved login already filled in - pressing Log In")
            _pace(ctx)
            page.locator('[data-lh-login="1"]').first.click(timeout=5000)
            page.wait_for_timeout(7000)
            if self.detect_block(page):
                _note(ctx, "Facebook answered the login with a security check - stopping, nothing more is tried")
                return False
            gone = page.locator('input[type="password"]').count() == 0
            _note(ctx, "logged in again" if gone else "the login wall is still there after pressing Log In")
            return bool(gone)
        except Exception as exc:  # noqa: BLE001
            _note(ctx, f"auto login failed: {exc}")
            return False

    def _wait_for_articles(
        self, page: Page, ctx: dict | None, timeout_s: float = 20.0, poll_ms: int = 500
    ) -> int:
        """Poll _ARTICLE_COUNT_JS until articles appear (up to 20s).
        Returns the last count seen (0 when the feed never rendered).
        Never raises."""
        count = 0
        polls = max(1, int(timeout_s * 1000 / poll_ms))
        for _ in range(polls):
            if _should_stop(ctx):
                break
            try:
                count = int(page.evaluate(_ARTICLE_COUNT_JS) or 0)
            except Exception:
                count = 0
            if count > 0:
                return count
            try:
                page.wait_for_timeout(poll_ms)
            except Exception:
                time.sleep(poll_ms / 1000.0)
        return count

    def _feed_diagnostic(self, page: Page, ctx: dict | None = None):
        """One diagnostic pass over the feed when a scrape finds 0
        new posts: how many article-ish elements exist, in which
        form, how many are top-level / headed / linkable / openable
        — plus the first 3 top-level samples with which opening path
        each has. Noted to the job log and returned as text (None
        when the pass fails). Never raises."""
        try:
            diag = page.evaluate(_FEED_DIAG_JS) or {}
        except Exception:
            return None
        if not isinstance(diag, dict) or not diag:
            return None
        samples = []
        for s in (diag.get("samples") or [])[:3]:
            s = s or {}
            hrefs = s.get("hrefs") or []
            labels = s.get("comment_labels") or []
            parts = [
                f"\"{s.get('aria_label') or ''}\" ",
                f"\"{s.get('text_head') or ''}\" ",
                f"(bare permalink: "
                f"{'yes' if s.get('has_bare_permalink') else 'no'}, "
                f"comment button: "
                f"{'yes' if s.get('has_comment_button') else 'no'})",
            ]
            if hrefs:
                parts.append(f" hrefs: [{', '.join(hrefs)}]")
            if labels:
                parts.append(f" comment labels: [{', '.join(labels)}]")
            samples.append("".join(parts))
        text = (
            f"feed diagnostic: {diag.get('total') or 0} article-ish elements "
            f"({diag.get('article_tags') or 0} <article>, "
            f"{diag.get('role_articles') or 0} div[role=\"article\"]), "
            f"{diag.get('top_level') or 0} top-level, "
            f"{diag.get('non_comment_top') or 0} non-comment top-level, "
            f"{diag.get('with_heading') or 0} with \"<Name>'s post\" heading, "
            f"{diag.get('with_permalink') or 0} with permalink, "
            f"{diag.get('with_bare_permalink') or 0} with bare permalink, "
            f"{diag.get('with_comment_button') or 0} with comment button, "
            f"{diag.get('with_comment_label') or 0} with comment label; "
            f"document-wide: {diag.get('doc_post_links') or 0} post links, "
            f"{diag.get('doc_comment_id_links') or 0} comment links, "
            f"{diag.get('doc_comment_labels') or 0} comment labels "
            f"{diag.get('doc_label_samples') or []} "
            f"{diag.get('doc_link_samples') or []}"
            + (f"; samples: {'; '.join(samples)}" if samples else "")
        )
        _note(ctx, text)
        return text

    def _close_dialog(self, page: Page, ctx: dict | None = None) -> bool:
        """Close the single-post dialog (its Close button, else
        Escape) so the next post starts from a clean page. Returns
        True when no dialog remains. Never raises."""
        for _ in range(2):
            try:
                closed = page.evaluate(_CLOSE_DIALOG_JS)
            except Exception:
                return True
            if closed is not False:
                return True
            try:
                page.wait_for_timeout(500)
            except Exception:
                time.sleep(0.5)
        return False

    def _ensure_on_feed(
        self, page: Page, source_url: str, ctx: dict | None = None
    ) -> bool:
        """Make sure the browser is on the source feed: skip the
        reload when it is already there (a same-URL reload of a
        heavy feed is slow), else load it. Returns False when the
        feed did not load with a live session. Never raises."""
        try:
            if _same_url(page.url, source_url):
                self._wait_ready(page, ctx)
                if self.check_session_with_retry(page, ctx) == "ok":
                    return True
        except Exception:
            pass
        return self._load(page, source_url, ctx, "source", timeout_ms=45000)

    # ------------------------------------------------------------------
    # Feed collection + single-post extraction
    # ------------------------------------------------------------------
    def collect_feed_posts(
        self,
        page: Page,
        source_url: str,
        known_urls,
        limit: int,
        ctx: dict | None = None,
    ):
        """Collect NEW feed posts as entries {post_url|None,
        author_name, comment_count, has_comment_button, key}.

        Loads the feed, waits for articles, then rounds of
        _FEED_POSTS_JS + scroll. Stops at ``limit``, after a streak
        of 10 already-known URLs, or after 5 rounds that bring
        nothing new (Facebook loads lazily, so a few empty rounds
        are normal). A post with no /permalink/ or /posts/ link
        (e.g. a photo post) is kept when it has a comment button —
        it is opened via that button later. Returns (entries, diag):
        ``diag`` is the 0-found diagnostic text when nothing new
        was found, else None. Never raises.
        """
        known = set(known_urls or [])
        if not self._ensure_on_feed(page, source_url, ctx):
            return [], (
                "feed did not load - Facebook never showed the "
                "source page with a live session"
            )
        self._wait_for_articles(page, ctx, timeout_s=30.0)
        found: list = []
        seen = set(known)
        seen_keys = set()
        known_streak = 0
        empty_rounds = 0
        for _ in range(60):
            if _should_stop(ctx):
                break
            if len(found) >= limit:
                break
            try:
                rows = page.evaluate(_FEED_POSTS_JS) or []
            except Exception:
                rows = []
            new_this_round = 0
            for row in rows or []:
                url = (row or {}).get("post_url")
                key = (row or {}).get("key") or ""
                if url:
                    if url in known:
                        known_streak += 1
                        if known_streak >= 10:
                            break
                        continue
                    if url in seen:
                        continue
                    seen.add(url)
                else:
                    if not (row or {}).get("has_comment_button"):
                        continue
                    if key and key in seen_keys:
                        continue
                    if key:
                        seen_keys.add(key)
                found.append(row)
                new_this_round += 1
                known_streak = 0
                if len(found) >= limit:
                    break
            if known_streak >= 10:
                break
            if new_this_round == 0:
                empty_rounds += 1
                if empty_rounds >= 5:
                    break
            else:
                empty_rounds = 0
            try:
                page.evaluate("window.scrollBy(0, window.innerHeight)")
            except Exception:
                try:
                    page.mouse.wheel(0, 800)
                except Exception:
                    pass
            try:
                page.wait_for_timeout(2000)
            except Exception:
                time.sleep(2)
        diag = None
        if not found:
            # Facebook empties posts that are scrolled far out of view.
            # Go back to the top, let them re-render, and look once more.
            try:
                page.evaluate("window.scrollTo(0, 0)")
            except Exception:
                pass
            try:
                page.wait_for_timeout(4000)
            except Exception:
                time.sleep(4)
            try:
                rows = page.evaluate(_FEED_POSTS_JS) or []
            except Exception:
                rows = []
            for row in rows or []:
                url = (row or {}).get("post_url")
                if url and url not in seen and url not in known:
                    seen.add(url)
                    found.append(row)
                    if len(found) >= limit:
                        break
        if not found:
            diag = self._feed_diagnostic(page, ctx)
        return found, diag

    def collect_feed_post_urls(
        self,
        page: Page,
        source_url: str,
        known_urls,
        limit: int,
        ctx: dict | None = None,
    ) -> list:
        """URLs of new feed posts (see collect_feed_posts). Kept for
        callers that only need links; posts without a permalink are
        dropped here — use collect_feed_posts to open those via
        their comment button. Never raises.
        """
        entries, _ = self.collect_feed_posts(page, source_url, known_urls, limit, ctx)
        return [e.get("post_url") for e in entries if e.get("post_url")]

    def _dialog_state(self, page: Page) -> dict:
        """Current dialog state via _DIALOG_STATE_JS, or {} when there
        is no dialog / the check fails. Never raises."""
        try:
            state = page.evaluate(_DIALOG_STATE_JS)
        except Exception:
            return {}
        return state if isinstance(state, dict) else {}

    def _scroll_dialog_until_loaded(self, page: Page, ctx: dict | None = None) -> dict:
        """Scroll the post dialog until the loaded top-level comment
        count reaches the post's stated total, OR until 5 consecutive
        scrolls bring no new comments and no "Loading..." placeholders
        remain. Each scroll is followed by a ~1.5s wait. Returns the
        last dialog state. Never raises."""
        state = self._dialog_state(page)
        total = (state or {}).get("total")
        prev_top = (state or {}).get("top_comments") or 0
        no_new = 0
        for _ in range(60):
            if _should_stop(ctx):
                break
            if total and prev_top >= total:
                break
            if no_new >= 5 and not (state or {}).get("loading"):
                break
            try:
                page.evaluate(_DIALOG_SCROLL_JS)
            except Exception:
                pass
            try:
                page.wait_for_timeout(1500)
            except Exception:
                time.sleep(1.5)
            state = self._dialog_state(page)
            top = (state or {}).get("top_comments") or 0
            total = (state or {}).get("total") or total
            if top > prev_top:
                prev_top = top
                no_new = 0
            else:
                no_new += 1
        return state

    def _expand_all(self, page: Page, ctx: dict | None = None) -> int:
        """Click EVERY expand button ("View N replies", "View more
        comments" / "View more answers", "See more", ...) until a full
        pass clicks 0 — re-scanning after each round, because replies
        that appear may themselves contain nested expand buttons.
        Capped at 200 clicks per post. Returns the clicks made.
        Never raises."""
        total_clicked = 0
        while total_clicked < 200:
            if _should_stop(ctx):
                break
            try:
                clicked = int(page.evaluate(_EXPAND_JS) or 0)
            except Exception:
                clicked = 0
            total_clicked += clicked
            if clicked == 0:
                break
            try:
                page.wait_for_timeout(1000)
            except Exception:
                time.sleep(1)
        if total_clicked:
            _note(ctx, f"expanded {total_clicked} buttons in post dialog")
        return total_clicked

    def _extract_dialog_contents(
        self, page: Page, ctx: dict | None = None, label: str = "post"
    ) -> dict | None:
        """Wait for the post dialog, then repeat scroll+expand
        cycles until a full pass adds nothing new: scroll the dialog
        until the stated comment total is loaded (or 5 no-new
        scrolls with no "Loading..." placeholders left), click every
        expand button until a pass clicks 0, then scroll again
        (expanding can trigger more loading). Only then is the post
        extracted. The returned dict carries ``comment_total`` (the
        post's stated total, or None) alongside the usual
        author/text/comments. Returns None when the dialog never
        appears. Never raises. The caller closes the dialog."""
        data = None
        for _ in range(40):  # up to ~20s for the dialog to appear
            if _should_stop(ctx):
                return None
            try:
                data = page.evaluate(_EXTRACT_POST_JS)
            except Exception:
                data = None
            if data and data.get("author_name"):
                break
            try:
                page.wait_for_timeout(500)
            except Exception:
                time.sleep(0.5)
        if not data or not data.get("author_name"):
            _note(ctx, f"post dialog never appeared: {label}")
            return None
        for _ in range(6):  # scroll+expand cycles until a pass adds nothing
            if _should_stop(ctx):
                break
            before = self._dialog_state(page)
            before_top = (before or {}).get("top_comments") or 0
            self._scroll_dialog_until_loaded(page, ctx)
            clicked = self._expand_all(page, ctx)
            self._scroll_dialog_until_loaded(page, ctx)
            after = self._dialog_state(page)
            after_top = (after or {}).get("top_comments") or 0
            if clicked == 0 and after_top == before_top:
                break
        try:
            fresh = page.evaluate(_EXTRACT_POST_JS)
        except Exception:
            fresh = None
        if fresh and fresh.get("author_name"):
            data = fresh
        state = self._dialog_state(page)
        if data.get("comment_total") is None and state.get("total") is not None:
            data["comment_total"] = state.get("total")
        return data

    def extract_post(
        self, page: Page, post_url: str, ctx: dict | None = None
    ) -> dict | None:
        """Extract one post (with comments/replies) from its dialog —
        EXHAUSTIVELY. No comment or reply may be missed.

        Gotos the post URL, waits up to 20s for the dialog, then
        extracts via _extract_dialog_contents. The dialog is closed
        before returning so the next post starts from a clean page —
        a dialog left open is what left the second post stranded
        (its navigation then reported "page did not load").
        Returns None when the dialog never appears. Never raises.
        """
        if not self._goto(page, post_url, ctx, "post"):
            return None
        self._wait_ready(page, ctx)
        data = self._extract_dialog_contents(page, ctx, post_url)
        self._close_dialog(page, ctx)
        return data

    def extract_post_via_comment_button(
        self, page: Page, source_url: str, entry, ctx: dict | None = None
    ):
        """Open a feed post that has no permalink URL by clicking its
        comment button ("Comment on <Name>'s post, N comments") —
        the button opens the post as a dialog — then extract from
        the dialog with the same exhaustive code. The real post URL
        is read from the address bar once the dialog opens, and is
        used for dedupe/saving. Returns (post_url, data) or None
        when the post cannot be opened (noted, never raised — the
        job skips it and moves on to the next post). The dialog is
        closed before returning so the next post starts clean.
        """
        entry = entry or {}
        key = (entry.get("key") or "").strip()
        author = entry.get("author_name") or "post"
        if not key:
            _note(
                ctx, f"cannot open post by comment button " f"(no feed key): {author}"
            )
            return None
        if not self._ensure_on_feed(page, source_url, ctx):
            return None
        self._wait_for_articles(page, ctx)
        opened = False
        for _ in range(20):  # scroll the feed until the post is found
            if _should_stop(ctx):
                return None
            try:
                opened = bool(page.evaluate(_OPEN_FEED_POST_JS, key))
            except Exception:
                opened = False
            if opened:
                break
            try:
                page.evaluate("window.scrollBy(0, window.innerHeight)")
            except Exception:
                try:
                    page.mouse.wheel(0, 800)
                except Exception:
                    pass
            try:
                page.wait_for_timeout(1500)
            except Exception:
                time.sleep(1.5)
        if not opened:
            _note(
                ctx,
                f"could not open post by comment button "
                f"(not found in feed): {author}",
            )
            return None
        data = self._extract_dialog_contents(page, ctx, f"comment-button:{author}")
        try:
            post_url = (page.url or "").strip() or None
        except Exception:
            post_url = None
        self._close_dialog(page, ctx)
        if not data:
            return None
        if not post_url or _same_url(post_url, source_url):
            _note(
                ctx,
                f"post opened via comment button but no post "
                f"URL could be read: {author}",
            )
            return None
        return (post_url, data)

    # ------------------------------------------------------------------
    # Ported from client-hunting: block detection, page state, search,
    # comments gate, join / leave. Verbatim copies of the tested code.
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # Messenger (Inbox chat) — ported from client-hunting's proven
    # read_threads / read_thread / send_message (same selectors, same
    # reload-and-verify discipline). No official Messenger API exists
    # for personal profiles, so the agent drives the user's own
    # logged-in browser. A message counts as sent ONLY when it is
    # still present after a reload.
    # ------------------------------------------------------------------
    def open_chat_with_profile(
        self, page: Page, profile_url: str, ctx: dict | None
    ) -> tuple[str | None, str]:
        """Open a Messenger chat with a profile page.

        Goes to the profile, clicks its "Message" button, and returns
        the thread URL (``/messages/t/<id>``) — either from the page
        URL after navigation or from the chat tab's thread link.
        Returns (None, detail) when no chat opens: the profile may
        not accept messages from this account. Never raises.
        """
        if _should_stop(ctx):
            return None, "stopped"
        try:
            _pace(ctx)
            if not self._goto(page, profile_url, ctx, "open_chat"):
                return None, "profile page did not load"
            try:
                page.wait_for_timeout(2500)
            except Exception:
                time.sleep(2.5)
            if self._check_block(page, ctx):
                return None, "blocked"
            clicked = self._click_first_visible(
                page,
                (
                    'a[aria-label="Message"]',
                    'div[role="button"][aria-label="Message"]',
                    'button:has-text("Message")',
                    'div[role="button"]:has-text("Message")',
                ),
            )
            if not clicked:
                return None, "no Message button on this profile"
            try:
                page.wait_for_timeout(2500)
            except Exception:
                time.sleep(2.5)
            try:
                current = page.url or ""
            except Exception:
                current = ""
            m = re.search(r"/messages/t/(\d+)", current or "")
            if m:
                return f"{self.base_url}/messages/t/{m.group(1)}", "opened"
            for href, _text in self._links(page):
                m = re.search(r"/messages/(?:e2ee/)?t/(\d+)", href or "")
                if m:
                    return (
                        f"{self.base_url}/messages/t/{m.group(1)}",
                        "opened (chat tab)",
                    )
            # Facebook often opens a small docked chat and the URL does
            # not change. Fall back to the thread URL from the numeric id.
            user_id = self._profile_numeric_id(page, profile_url)
            if not user_id:
                _note(ctx, "open chat: no numeric id | " + self._page_state(page))
                return (
                    None,
                    "Message clicked but no chat thread opened (profile id not found)",
                )
            direct_url = f"{self.base_url}/messages/t/{user_id}"
            if not self._goto(page, direct_url, ctx, "open_chat_thread"):
                return None, "chat thread page did not load"
            for _ in range(20):
                if self.messenger_gate(page, ctx) != "clear":
                    return (
                        None,
                        "needs your help: Messenger PIN (see the card above)",
                    )
                try:
                    if page.locator('div[contenteditable="true"]').count() > 0:
                        break
                except Exception:
                    pass
                try:
                    page.wait_for_timeout(500)
                except Exception:
                    time.sleep(0.5)
            self._wait_ready(page, ctx)
            try:
                page.wait_for_timeout(2500)
            except Exception:
                time.sleep(2.5)
            try:
                has_box = False
                for _ in range(30):
                    if (
                        page.locator(
                            'div[contenteditable="true"], [role="textbox"], textarea'
                        ).count()
                        > 0
                    ):
                        has_box = True
                        break
                    page.wait_for_timeout(500)
            except Exception:
                has_box = False
            if not has_box:
                try:
                    self.report_stuck(
                        page, ctx, "chat opened but the message box was not found"
                    )
                    page.screenshot(path="open_chat_debug.png")
                except Exception:
                    pass
                _note(
                    ctx,
                    "open chat: no message box | page end: "
                    + _clean_text((page.inner_text("body") or "")[-300:], 300),
                )
                return (
                    None,
                    "chat page opened but no message box | " + self._page_state(page),
                )
            wanted = ((ctx or {}).get("profile_name") or "").strip().lower()
            if wanted:
                try:
                    body_low = (page.inner_text("body") or "").lower()
                except Exception:
                    body_low = ""
                if wanted.split()[0] not in body_low:
                    return (
                        None,
                        f"chat opened but name '{wanted}' not seen on page, not sending",
                    )
            return direct_url, "opened (direct thread URL)"
        except Exception as exc:  # noqa: BLE001
            _note(ctx, f"open chat failed ({profile_url}): {exc}")
            return None, str(exc)

    def _profile_numeric_id(self, page: Page, profile_url: str) -> str | None:
        """Numeric Facebook id of the profile page we are on."""
        m = re.search(r"[?&]id=(\d+)", profile_url or "")
        if m:
            return m.group(1)
        try:
            html = page.content() or ""
        except Exception:
            return None
        for pattern in (
            r"fb://profile/(\d+)",
            r'"entity_id":"(\d+)"',
            r'"profile_id":"(\d+)"',
            r'"userID":"(\d+)"',
        ):
            m = re.search(pattern, html)
            if m and m.group(1) != "0":
                return m.group(1)
        return None

    def pin_screen_present(self, page: Page) -> bool:
        """True when Messenger is showing its PIN screen."""
        try:
            low = (page.inner_text("body") or "").lower()
        except Exception:
            return False
        return "enter your pin" in low or "restore your chats" in low

    def messenger_gate(self, page: Page, ctx: dict | None) -> str:
        """'clear' | 'needs_pin' | 'pin_wrong'. When Messenger asks for
        its PIN: ask the user (help card) if we have none, else type it."""
        if not self.pin_screen_present(page):
            return "clear"
        import help_requests

        pin = help_requests.get_pin()
        if not pin:
            help_requests.raise_help(
                "pin",
                "Messenger is asking for its PIN. Enter the PIN below — "
                "the agent will handle the rest itself.",
            )
            _note(ctx, "Messenger asks for its PIN - waiting for the user")
            return "needs_pin"
        try:
            box = page.locator('div[role="dialog"] input').first
            if box.count() > 0:
                box.click(timeout=3000)
        except Exception:
            pass
        try:
            page.keyboard.type(pin, delay=150)
        except Exception:
            _note(ctx, "could not type the PIN")
        for _ in range(40):
            try:
                page.wait_for_timeout(500)
            except Exception:
                time.sleep(0.5)
            if not self.pin_screen_present(page):
                _note(ctx, "Messenger PIN accepted")
                return "clear"
        help_requests.clear_pin()
        help_requests.raise_help(
            "pin", "Messenger did not accept the PIN. Enter the correct PIN again."
        )
        return "pin_wrong"

    def report_stuck(self, page: Page, ctx: dict | None, what: str) -> None:
        """Ask the user for help (with a screenshot) instead of failing blindly."""
        import os

        import help_requests

        try:
            here = os.path.dirname(os.path.abspath(__file__))
            page.screenshot(path=os.path.join(here, "last_problem.png"))
        except Exception:
            pass
        # Round 2: this is NOT a human-only problem any more. The agent
        # keeps the screenshot, logs it and retries by itself (see
        # selfheal.py). The help card is only for PIN / login / checkpoint.
        _note(ctx, f"stuck (will retry by itself): {what}")

    def read_messenger_threads(
        self, page: Page, ctx: dict | None, source: str = "inbox"
    ) -> list[dict]:
        """Messenger thread list -> [{thread_url, name, last_text,
        unread, source}]. ``source`` is "inbox" (/messages) or
        "message_requests" (/messages/requests) — a first message to
        a stranger lands in Message Requests until they accept.
        Ported from client-hunting's _collect_threads. Best-effort;
        never raises.
        """
        url = (
            f"{self.base_url}/messages/requests"
            if source in ("message_requests", "spam")
            else f"{self.base_url}/messages"
        )
        if _should_stop(ctx):
            return []
        try:
            if not self._load(page, url, ctx, f"threads:{source}"):
                return []
            if self.messenger_gate(page, ctx) != "clear":
                return []
            if source == "spam":
                # Requests has a "Spam" tab; open it (best effort).
                self._click_first_visible(page, (
                    'div[role="tab"]:has-text("Spam")',
                    'a:has-text("Spam")',
                    'div[role="button"]:has-text("Spam")',
                ))
                try:
                    page.wait_for_timeout(1500)
                except Exception:
                    time.sleep(1.5)
            self._scroll_and_collect(page, ctx, rounds=1, wait_ms=800)
            seen: dict[str, int] = {}
            out: list[dict] = []
            try:
                anchors = page.query_selector_all("a[href]")
            except Exception:
                anchors = []
            for a in anchors:
                try:
                    href = a.get_attribute("href") or ""
                    text = a.inner_text() or ""
                    aria = a.get_attribute("aria-label") or ""
                except Exception:
                    continue
                m = re.search(r"/messages/(?:e2ee/)?t/(\d+)", href or "")
                if not m:
                    continue
                thread_url = f"{self.base_url}/messages/{'e2ee/' if 'e2ee/' in href else ''}t/{m.group(1)}"
                lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
                name = next(
                    (ln for ln in lines if not re.match(r"^active\b", ln, re.I)), ""
                )
                if not name and aria:
                    name = _clean_text(aria.split(",")[0].replace("unread", ""), 120)
                last_text = _clean_text(
                    " ".join(
                        ln
                        for ln in lines
                        if ln != name and not re.match(r"^active\b", ln, re.I)
                    ),
                    300,
                )
                if name and last_text.lower().startswith(name.lower()):
                    last_text = _clean_text(last_text[len(name) :], 300)
                row = f"{aria} {text}".lower()
                unread = "unread" in row or "mark as read" in text.lower()
                if thread_url in seen:
                    stored = out[seen[thread_url]]
                    if not stored.get("name") and name:
                        stored["name"] = name
                    if not stored.get("last_text") and last_text:
                        stored["last_text"] = last_text
                    stored["unread"] = bool(stored.get("unread") or unread)
                    continue
                seen[thread_url] = len(out)
                out.append(
                    {
                        "thread_url": thread_url,
                        "name": _clean_text(name, 120),
                        "last_text": last_text,
                        "unread": unread,
                        "source": source,
                    }
                )
            if not out:
                _note(ctx, f"0 threads ({source}): {self._page_state(page)}")
            return out
        except Exception as exc:  # noqa: BLE001
            _note(ctx, f"read threads failed ({source}): {exc}")
            return []

    def read_thread_messages(
        self, page: Page, thread_url: str, ctx: dict | None
    ) -> list[dict]:
        """Read one thread -> [{text, side}] oldest first, side "me" /
        "them" / "unknown" (bounding-rect heuristic, see
        _THREAD_MESSAGES_JS). Never raises; [] on failure."""
        if _should_stop(ctx):
            return []
        try:
            if not self._load(page, thread_url, ctx, "read_thread"):
                return []
            try:
                self._wait_composer(page)
                page.wait_for_timeout(1500)
                # A long message shows truncated ("See more") until
                # expanded; checkSent must read it in full or an
                # already-sent message looks unsent.
                self._expand_thread_rows(page)
                got = page.evaluate(_THREAD_MESSAGES_JS) or []
            except Exception:
                got = []
            rows = self._accept_read(page, thread_url, got, ctx)
            out = []
            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, dict):
                    continue
                text = _clean_text(str(row.get("text") or ""), 2000)
                if not text:
                    continue
                side = row.get("side") or "unknown"
                if chat_noise.is_ui_noise(text):
                    continue
                out.append(
                    {
                        "text": text,
                        "side": side if side in ("me", "them") else "unknown",
                    }
                )
            if chat_noise.looks_like_contact_list([m["text"] for m in out]):
                _note(ctx, f"read thread: this looks like the contacts list, nothing read ({thread_url})")
                return []
            return out
        except Exception as exc:  # noqa: BLE001
            _note(ctx, f"read thread failed ({thread_url}): {exc}")
            return []

    def _accept_read(self, page, thread_url, got, ctx) -> list:
        """The rows of a read, only when the open page really is THAT conversation with the
        expected person; otherwise nothing."""
        try:
            now = str(page.url or "")
        except Exception:
            now = ""
        want = re.search(r"/messages/(?:e2ee/)?t/(\d+)", thread_url or "")
        have = re.search(r"/messages/(?:e2ee/)?t/(\d+)", now)
        if "/messages/new" in now or (want and have and want.group(1) != have.group(1)):
            _note(ctx, f"read thread: another page is open ({now}), nothing read")
            return []
        if isinstance(got, list):
            return got
        if not isinstance(got, dict) or got.get("rejected"):
            _note(ctx, f"read thread: not a conversation ({(got or {}).get('rejected') if isinstance(got, dict) else 'no answer'})")
            # Evidence for the next fix: what the real Messenger page looked like when the reader found
            # no rows (live fault 12 Dec: the reader failed on every real thread, so a new client who
            # messaged first was never adopted). At most one snapshot an hour.
            try:
                import time as _t

                if _t.time() - getattr(FacebookWorker, "_last_unreadable_snap", 0.0) > 3600:
                    FacebookWorker._last_unreadable_snap = _t.time()
                    import sourcing_engine

                    sourcing_engine.snapshot(page, "messenger-thread-unreadable", lambda m: _note(ctx, m))
            except Exception:
                pass
            return []
        name = ((ctx or {}).get("profile_name") or "").strip().lower()
        header = str(got.get("header") or "").strip().lower()
        if name and header and not any(part in header for part in name.split() if len(part) > 1):
            _note(ctx, f"read thread: the chat on screen is '{header}', expected '{name}' - nothing read")
            return []
        rows = got.get("rows")
        return rows if isinstance(rows, list) else []

    # ---- Messenger composer discipline ---------------------------------
    # A docked chat popup for ANOTHER person carries its own
    # contenteditable aria-label*="Message" box; the old page-wide
    # ".last" pick typed into that popup. The composer is therefore
    # always scoped to the [role="main"] conversation pane (exact
    # "Message" aria-label first), docked popups are closed before a
    # thread send, the header/thread is re-verified before typing,
    # the box must provably hold the text before Enter, and when
    # Enter-to-send is off the pane's own Send button is pressed.
    _COMPOSER_SELECTORS = (
        '[role="main"] div[contenteditable="true"][aria-label="Message"]',
        '[role="main"] div[contenteditable="true"][aria-label^="Message " i]',
        '[role="main"] div[contenteditable="true"]',
        '[role="main"] textarea[aria-label="Message"]',
        '[role="main"] textarea',
    )

    @staticmethod
    def _visible_locators(page, selector) -> list:
        """Every visible element matching ``selector`` (best effort)."""
        try:
            loc = page.locator(selector)
            count = loc.count()
        except Exception:
            return []
        out = []
        for i in range(count or 0):
            try:
                item = loc.nth(i) if hasattr(loc, "nth") else (loc.first if i == 0 else None)
            except Exception:
                item = None
            if item is None:
                break
            try:
                if item.is_visible():
                    out.append(item)
            except Exception:
                continue
        return out

    def _messenger_composer(self, page, compose: bool = False):
        """THE conversation composer, or None.

        Scoped to [role="main"] with an exact "Message" aria-label —
        never a docked popup's box. A compose popup already proved to
        be the right person (data-lh-target, see chat_open) is the one
        exception. The only unscoped fallback is an exact-"Message"
        box when exactly ONE is visible on the whole page, so there
        is nothing it could be confused with.
        """
        if compose:
            marked = self._visible_locators(
                page, 'div[contenteditable="true"][data-lh-target="1"]')
            if marked:
                return marked[0]
        for selector in self._COMPOSER_SELECTORS:
            found = self._visible_locators(page, selector)
            if found:
                return found[0]
        exact = self._visible_locators(
            page, 'div[contenteditable="true"][aria-label="Message"]')
        if len(exact) == 1:
            return exact[0]
        return None

    def _close_docked_chats(self, page, ctx=None) -> int:
        """Close docked chat popups so their composer can never steal
        a send meant for the open conversation. Never used for a
        compose send, where the popup IS the target. Returns how
        many were closed."""
        closed = 0
        for _ in range(6):
            hit = None
            for selector in ('[aria-label="Close chat"]',
                             '[aria-label^="Close chat" i]'):
                found = self._visible_locators(page, selector)
                if found:
                    hit = found[0]
                    break
            if hit is None:
                break
            try:
                hit.click(timeout=2000)
                closed += 1
                page.wait_for_timeout(400)
            except Exception:
                break
        if closed:
            _note(ctx, f"closed {closed} docked chat popup(s) before sending")
        return closed

    def _verify_conversation(self, page, thread_url: str, ctx) -> str:
        """'' when the open page is provably this conversation, else
        why not. Only a POSITIVE mismatch refuses: a different thread
        id in the URL, or a header naming someone else. An unreadable
        header does not block a chat open_chat already verified."""
        want = re.search(r"/messages/(?:e2ee/)?t/(\d+)", thread_url or "")
        try:
            have = re.search(r"/messages/(?:e2ee/)?t/(\d+)", page.url or "")
        except Exception:
            have = None
        if want and have and want.group(1) != have.group(1):
            return (f"cannot confirm the chat: thread {have.group(1)} is open, "
                    f"expected {want.group(1)} - nothing was sent")
        name = ((ctx or {}).get("profile_name") or "").strip()
        if not name:
            return ""
        header = ""
        try:
            got = page.evaluate(_CONVERSATION_HEADER_JS)
            if isinstance(got, dict):
                header = str(got.get("header") or "").strip()
        except Exception:
            header = ""
        if header:
            low = header.lower()
            if not any(part in low for part in name.lower().split() if len(part) > 1):
                return (f"cannot confirm the chat: on screen is '{header}', "
                        f"expected '{name}' - nothing was sent")
        return ""

    def _composer_text(self, page, box) -> str | None:
        """What the composer really holds, or None when it cannot be
        read. The DOM read (_COMPOSER_STATE_JS) is authoritative on a
        real page; the locator read is the fallback. An empty locator
        read with no DOM answer counts as unreadable, not as proof
        the box is empty."""
        try:
            got = page.evaluate(_COMPOSER_STATE_JS)
        except Exception:
            got = None
        if isinstance(got, dict) and "found" in got:
            return str(got.get("text") or "") if got.get("found") else ""
        try:
            left = box.inner_text(timeout=2000)
        except Exception:
            return None
        if isinstance(left, str) and left.strip():
            return left
        return None

    @staticmethod
    def _box_holds(current: str | None, text: str) -> bool:
        """True when the box text provably contains our message
        (head AND tail for a long one)."""
        if not current:
            return False
        norm = selfheal._norm(current)
        head, tail = selfheal.probes_of(text)
        return bool(head) and head in norm and tail in norm

    def _clear_box(self, page, box) -> None:
        try:
            box.click(timeout=3000)
            page.keyboard.press("Control+A")
            page.keyboard.press("Backspace")
        except Exception:
            pass

    def _type_into_box(self, page, box, text: str, ctx) -> str:
        """Type ``text`` and prove the box holds it before any send
        key. Returns '' on success, else why nothing was sent.

        Focus can be lost between click and typing (a popup, a
        re-render): the old flow pressed Enter anyway. Now the box
        is read back; an empty/partial box is refocused and retyped
        ONCE, and a box holding someone else's draft is never
        overwritten or sent.
        """
        current = self._composer_text(page, box)
        if self._box_holds(current, text):
            return ""  # an earlier attempt already typed it; send that
        if current and current.strip():
            norm_cur, norm_text = selfheal._norm(current), selfheal._norm(text)
            if norm_text.startswith(norm_cur) or selfheal.head_probe_of(text, 25) in norm_cur:
                self._clear_box(page, box)  # our own partial typing
            else:
                return ("the message box already holds other text - "
                        "nothing was sent")
        for attempt in range(2):
            try:
                box.click(timeout=5000)
            except Exception:
                pass
            try:
                self._human_type(page, text)
            except Exception:
                try:
                    page.keyboard.type(text, delay=60)
                except Exception:
                    return "could not type the message"
            try:
                page.wait_for_timeout(800)
            except Exception:
                time.sleep(0.8)
            current = self._composer_text(page, box)
            if current is None or self._box_holds(current, text):
                return ""
            # Readable box, wrong content: focus was lost or the text
            # landed elsewhere. Clear only our own partial text, then
            # refocus and retype once; never press Enter on a box
            # that does not hold the message.
            if current.strip():
                norm_cur, norm_text = selfheal._norm(current), selfheal._norm(text)
                if norm_text.startswith(norm_cur) or selfheal.head_probe_of(text, 25) in norm_cur:
                    self._clear_box(page, box)
                else:
                    return ("the message did not stay in the message box - "
                            "nothing was sent")
            _note(ctx, "message box did not hold the text after typing - refocusing and retyping once")
        return "the message did not stay in the message box - nothing was sent"

    def _press_send_button(self, page, compose: bool = False) -> bool:
        """Press the conversation pane's own Send button (the
        Enter-to-send-off fallback). Scoped to [role="main"]; a
        compose popup's button is used only when exactly one exact
        "Send" button is visible on the page."""
        for selector in ('[role="main"] [aria-label="Send"]',
                         '[role="main"] [role="button"][aria-label^="Send" i]',
                         '[role="main"] button[aria-label^="Send" i]'):
            found = self._visible_locators(page, selector)
            if found:
                try:
                    found[0].click(timeout=3000)
                    return True
                except Exception:
                    continue
        if compose:
            exact = self._visible_locators(page, '[aria-label="Send"]')
            if len(exact) == 1:
                try:
                    exact[0].click(timeout=3000)
                    return True
                except Exception:
                    return False
        return False

    def _expand_thread_rows(self, page) -> None:
        """Expand "See more" rows and scroll to the newest message,
        so a long sent message is readable in full (best effort)."""
        try:
            page.evaluate(_EXPAND_THREAD_JS)
        except Exception:
            pass

    def _verify_sent_in_thread(self, page, thread_url: str, text: str, ctx) -> bool:
        """Structured proof the message is in THIS thread after reload.

        Reads the conversation pane's rows (side=me, head AND tail,
        "See more" expanded) — never the sidebar preview, whose copy
        of our text made unsent messages look sent, and never a
        tail-only body search, which a truncated row fails. The
        whole-body search remains only as a degraded fallback when
        neither the rows nor the pane text can be read at all.
        """
        head, tail = selfheal.probes_of(text)
        main_text_tried = False
        pane_text_cache = None
        for attempt in range(3):
            self._expand_thread_rows(page)
            rows = []
            try:
                got = page.evaluate(_THREAD_MESSAGES_JS)
            except Exception:
                got = None
            if got is not None:
                rows = self._accept_read(page, thread_url, got, ctx)
            if rows and selfheal.text_already_there(rows, text):
                return True
            main_text = None
            try:
                got_main = page.evaluate(_MAIN_TEXT_JS)
                if isinstance(got_main, str) and got_main.strip():
                    main_text = got_main
            except Exception:
                main_text = None
            if main_text is None and pane_text_cache is not None:
                main_text = pane_text_cache
            elif main_text is None and not main_text_tried:
                # Selector-scoped pane text (still never the sidebar)
                # when the JS read is unavailable. Tried once: on a
                # page with no pane this read can only time out.
                main_text_tried = True
                try:
                    pane_text = page.inner_text('[role="main"]')
                    if isinstance(pane_text, str) and pane_text.strip():
                        main_text = pane_text_cache = pane_text
                except Exception:
                    main_text = None
            if main_text is not None:
                norm = selfheal._norm(main_text)
                if head and head in norm and tail in norm:
                    return True
            elif not rows:
                # Degraded fallback: no structured read at all.
                body = self._body_after_send(page, text)
                norm = selfheal._norm(body or "")
                if head and head in norm and tail in norm:
                    return True
                return False
            if attempt < 2:
                try:
                    page.wait_for_timeout(1000)
                except Exception:
                    time.sleep(1)
        return False

    def _save_sent_proof(self, page, ctx, thread_url: str) -> str:
        """Screenshot proof of a SUCCESSFUL send (not only problems),
        stored through shots.py; the file name/path are left on ctx
        as proof_shot / proof_shot_path for the caller to attach to
        the chat timeline. Never fails the send."""
        try:
            import shots

            tid = str((ctx or {}).get("thread_id")
                      or (ctx or {}).get("threadId") or "")
            if not tid:
                m = re.search(r"/messages/(?:e2ee/)?t/(\d+)", thread_url or "")
                tid = m.group(1) if m else "messenger-sent"
            name = shots.save(page, tid, "sent-proof")
            if name and ctx is not None:
                ctx["proof_shot"] = name
                path = shots.path_of(name)
                ctx["proof_shot_path"] = str(path) if path else ""
            return name or ""
        except Exception:
            return ""

    def send_thread_message(
        self, page: Page, thread_url: str, text: str, ctx: dict | None
    ) -> tuple[bool, str]:
        """Send one message, then RELOAD the thread and confirm it is
        still present before counting it delivered. Returns (ok,
        detail). Types letter by letter; reads the thread's latest
        state first so our message does not pile on top of the other
        person's own message. Ported from client-hunting's
        send_message. Never raises.

        Composer discipline: docked popups are closed, the composer
        is the [role="main"] pane's exact-"Message" box (never a
        popup's), the header/thread is re-verified before typing,
        the box must hold the text before Enter, Enter-to-send-off
        falls back to the pane's Send button, verification is the
        structured thread rows (head+tail), and a successful send
        stores a proof screenshot (ctx["proof_shot"]).
        """
        if _should_stop(ctx):
            return False, "stopped"
        if ctx is not None:
            ctx["enter_pressed"] = False
            ctx["unverified"] = False
        compose = thread_url.startswith("compose:")
        try:
            _pace(ctx)
            # Already on this verified chat (open_chat just proved it):
            # do not navigate again — repeated Messenger loads were
            # where first messages sat at "Sending to Messenger".
            _already_here = bool((ctx or {}).get("chat_open_verified")) and (
                compose
                or _same_url(page.url or "", thread_url)
                or "/messages/" in (page.url or "")
            )
            if not _already_here and not compose and not self._goto(
                page, thread_url, ctx, "send_message", timeout_ms=15000
            ):
                return False, "page did not load"
            try:
                page.wait_for_timeout(800 if _already_here else 2500)
            except Exception:
                time.sleep(0.8 if _already_here else 2.5)
            if self._check_block(page, ctx):
                return False, "blocked"
            self.dismiss_known_popups(page, ctx)
            if not compose:
                # A docked popup for someone else must not steal this
                # send (its composer matches the same aria-label).
                self._close_docked_chats(page, ctx)
            if self.messenger_gate(page, ctx) != "clear":
                return False, "needs your help: Messenger PIN"
            # Chat page gone (deleted chat / stale link): find the person again.
            try:
                gone = "this content isn't available" in (
                    page.inner_text("body") or ""
                ).lower().replace("\u2019", "'")
            except Exception:
                gone = False
            if gone:
                import chat_open

                found = chat_open._open_via_search(
                    self, page, (ctx or {}).get("profile_name") or "", ctx
                )
                if not found:
                    return (
                        False,
                        "chat page not available and person not found in Messenger search",
                    )
                thread_url = found
                compose = False
            # Latest state first (discipline: never pile on). A chat
            # open_chat just verified had its history imported by the
            # caller, so re-reading it only adds another navigation.
            if not compose and not (ctx or {}).get("chat_open_verified"):
                self.read_thread_messages(page, thread_url, ctx)
            box = None
            for _ in range(40):
                if self.messenger_gate(page, ctx) != "clear":
                    return False, "needs your help: Messenger PIN"
                box = self._messenger_composer(page, compose=compose)
                if box is not None:
                    break
                try:
                    if (
                        "before this chat was secured"
                        in (page.inner_text("body") or "").lower()
                    ):
                        cont = page.locator(
                            'div[role="button"]:has-text("Continue"), button:has-text("Continue")'
                        ).last
                        if cont.count() > 0 and cont.is_visible():
                            cont.click(timeout=3000)
                    page.wait_for_timeout(500)
                except Exception:
                    time.sleep(0.5)
            if _should_stop(ctx):
                return False, "stopped"
            if box is None:
                try:
                    cont = page.locator(
                        'div[role="button"]:has-text("Continue"), button:has-text("Continue")'
                    ).last
                    if cont.count() > 0 and cont.is_visible():
                        cont.click(timeout=3000)
                        page.wait_for_timeout(2500)
                    box = self._messenger_composer(page, compose=compose)
                except Exception:
                    pass
                if box is None:
                    return False, (
                        self.report_stuck(page, ctx, "message box not found")
                        or "message box not found"
                    )
            if compose:
                # Prove the popup/new-message screen is the right
                # person BEFORE touching its box (the old flow clicked
                # a page-wide box first).
                import chat_open

                who = (ctx or {}).get("profile_name") or ""
                if not (chat_open.mark_popup(page, who) or chat_open.mark_new_message(page, who)):
                    try:
                        import sourcing_engine

                        sourcing_engine.snapshot(page, "chat-popup-mismatch", lambda m: _note(ctx, m))
                    except Exception:
                        pass
                    return (
                        False,
                        "chat popup is not the right person's - nothing was sent",
                    )
                box = self._messenger_composer(page, compose=True)
                if box is None:
                    return False, "message box not found"
            else:
                # Re-verify header/thread right before typing: the
                # page may have been navigated by a watcher pass or a
                # popup since the chat was opened.
                mismatch = self._verify_conversation(page, thread_url, ctx)
                if mismatch:
                    return False, mismatch
            typed_error = self._type_into_box(page, box, text, ctx)
            if typed_error:
                return False, typed_error
            if not compose:
                mismatch = self._verify_conversation(page, thread_url, ctx)
                if mismatch:
                    return False, mismatch
            if ctx is not None:
                if callable(ctx.get("before_send")):
                    ctx["before_send"]()  # from here on a restart must never type it again
                ctx["enter_pressed"] = True
            page.keyboard.press("Enter")
            try:
                page.wait_for_timeout(1500)
            except Exception:
                time.sleep(1.5)
            if self._still_in_box(box, text, page):
                # Enter-to-send may be OFF (Enter only added a line):
                # press the pane's own Send button before giving up.
                if self._press_send_button(page, compose=compose):
                    _note(ctx, "Enter did not send - pressed the Send button")
                    try:
                        page.wait_for_timeout(1500)
                    except Exception:
                        time.sleep(1.5)
            if self.message_limit_reached(page):
                return False, "Facebook message request limit reached"
            if self._still_in_box(box, text, page):
                if ctx is not None:
                    ctx["enter_pressed"] = False
                return False, "the message stayed in the message box - it was not sent"
            if compose:
                import chat_open

                real = None
                for _ in range(40):
                    real = chat_open._canon(page.url or "")
                    if not real:
                        try:
                            hrefs = page.evaluate(
                                "(n) => { const out = []; for (const a of document.querySelectorAll('a[href*=\"/messages/\"]')) { const h = a.getAttribute('href') || ''; if (!/\\/messages\\/(e2ee\\/)?t\\/\\d+/.test(h)) continue; const t = (a.innerText || '').toLowerCase(); if (a.getAttribute('aria-current') === 'page' || (n && t.indexOf(n.toLowerCase()) !== -1)) out.push(h); } return out; }",
                                (ctx or {}).get("profile_name") or "",
                            )
                            for h in hrefs or []:
                                real = chat_open._canon(h)
                                if real:
                                    break
                        except Exception:
                            pass
                    if real:
                        break
                    try:
                        page.wait_for_timeout(500)
                    except Exception:
                        time.sleep(0.5)
                if not real:
                    real = self._find_sent_thread(page, ctx, text)
                    if real:
                        self._goto(page, real, ctx, "after_send")
                if not real:
                    # The message WENT OUT; a brand-new chat only shows up in
                    # the Messenger list after a while. Report success and let
                    # the agent recover the link later (never re-send) — but
                    # mark it unverified so the watcher confirms or
                    # downgrades it once the link is recovered.
                    if ctx is not None:
                        ctx["link_pending"] = True
                        ctx["unverified"] = True
                    self._save_sent_proof(page, ctx, thread_url)
                    return True, "sent (chat link not visible yet - will be recovered later)"
                thread_url = real
                if ctx is not None:
                    ctx["new_thread_url"] = real
            # Verify after reload: the message counts ONLY if the
            # structured thread rows (or pane text) still show it.
            _stage(ctx, "verifying sent")
            try:
                page.reload(wait_until="domcontentloaded", timeout=15000)
                page.wait_for_timeout(2500)
            except Exception:
                try:
                    page.goto(thread_url, wait_until="domcontentloaded", timeout=15000)
                    page.wait_for_timeout(2500)
                except Exception:
                    pass
            if not compose:
                self._close_docked_chats(page, ctx)
            if self._verify_sent_in_thread(page, thread_url, text, ctx):
                self._save_sent_proof(page, ctx, thread_url)
                return True, "sent and confirmed after reload"
            # Enter was pressed and the box emptied, but the reload
            # cannot find the message: it is NOT sent. Say so plainly
            # — the retry (with checkSent) re-reads the thread first,
            # so nothing is ever typed twice. ctx["unverified"] stays
            # set so the watcher can still confirm or downgrade it.
            if ctx is not None:
                ctx["unverified"] = True
            return False, "sent but not confirmed after reload - could not verify the message in Messenger"
        except Exception as exc:  # noqa: BLE001
            _note(ctx, f"send message failed ({thread_url}): {exc}")
            if (ctx or {}).get("enter_pressed"):
                # Enter was pressed but something broke before the
                # reload could confirm it: same as unverified above.
                ctx["unverified"] = True
                return False, "sent but not confirmed after reload - could not verify the message in Messenger"
            return False, str(exc)

    def _still_in_box(self, box, text, page=None) -> bool:
        """True only when the message box clearly still holds our text
        (head AND tail) — it did not go out."""
        current = self._composer_text(page, box) if page is not None else None
        if current is None and page is None:
            try:
                left = box.inner_text(timeout=2000)
                current = left if isinstance(left, str) and left.strip() else None
            except Exception:
                current = None
        return self._box_holds(current, text)

    _POPUP_BUTTONS = (
        'div[role="button"]:has-text("Not now")',
        'button:has-text("Not now")',
        'div[role="button"]:has-text("Maybe later")',
        'div[role="button"]:has-text("Dismiss")',
        'div[role="button"][aria-label="Close"]',
    )

    @staticmethod
    def _is_post_dialog_close(loc) -> bool:
        """True when a Close button belongs to a dialog that shows a post / comments (Facebook opens a
        post link as a dialog over the Home feed). Live fault 12 Dec: popup cleanup pressed that X, the
        post vanished, only the feed was left and every comment said "comment box not found" (the real
        snapshots show the feed with no dialog)."""
        try:
            return bool(loc.evaluate(
                """e => { const d = e.closest('[role="dialog"]'); if (!d) return false;
                  if (d.querySelector('[role="article"], article, [contenteditable="true"], [role="textbox"]')) return true;
                  return /'s (post|photo|video|reel)\\b|write a comment|comment as/i.test((d.innerText || '').slice(0, 400)); }"""))
        except Exception:
            return False

    def dismiss_known_popups(self, page, ctx=None) -> int:
        """Close harmless popups by themselves (Messenger "Not now",
        restore-chats and notification prompts). Never touches PIN,
        login, captcha or checkpoint screens. Returns how many closed."""
        closed = 0
        try:
            if self.pin_screen_present(page):
                return 0
        except Exception:
            pass
        for _ in range(3):
            hit = False
            for sel in self._POPUP_BUTTONS:
                try:
                    loc = page.locator(sel).first
                    if loc.count() > 0 and loc.is_visible():
                        if self._is_post_dialog_close(loc):
                            continue  # the X of the POST we came to comment on: never close it
                        loc.click(timeout=2000)
                        closed += 1
                        hit = True
                        try:
                            page.wait_for_timeout(600)
                        except Exception:
                            time.sleep(0.6)
                        break
                except Exception:
                    continue
            if not hit:
                break
        if closed:
            _note(ctx, f"closed {closed} popup(s) automatically")
        return closed

    def message_limit_reached(self, page) -> bool:
        """True when Messenger shows the 24h message-request limit notice."""
        try:
            body = (page.inner_text("body") or "").lower().replace("\u2019", "'")
        except Exception:
            return False
        return any(
            m in body
            for m in (
                "reached the message request limit",
                "message request limit",
                "you've reached the limit for message requests",
            )
        )

    # ---- Round 2: comment flow (best effort against Facebook's DOM) ----
    # Both article forms (bare <article> and div[role="article"]):
    # seeing only the div form read collapsed/tag-form replies as
    # missing. Pending is scoped to OUR article + adjacent siblings
    # only — never page-wide, where another held comment (or a post
    # mentioning "pending") condemned or cleared ours wrongly.
    _COMMENT_ARTICLES_JS = r"""(arg) => {
      const name = (arg.name || '').toLowerCase();
      const norm = (t) => (t || '').toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, '');
      const ours = norm(arg.ours).slice(-40);
      const arts = Array.from(document.querySelectorAll('article, div[role="article"]'));
      const outside = (root) => { const c = root.cloneNode(true);
        c.querySelectorAll('[contenteditable="true"]').forEach(n => n.remove()); return c.textContent || ''; };
      let target = null, oursFound = false, oursPending = false, oursFailed = false, replies = [], reactions = 0, hrefs = [];
      for (const a of arts) {
        const label = (a.getAttribute('aria-label') || '').toLowerCase();
        const text = (a.innerText || '').replace(/\s+/g, ' ').toLowerCase();
        const by = /^(?:comment|reply) by (.+?)(?: to .+?'s (?:comment|reply))?(?: (?:\d+|an?|about) .*ago| yesterday| just now)?$/.exec(label);
        const author = by ? by[1] : '';
        if (ours && norm(outside(a)).indexOf(ours) !== -1 && !(name && author.indexOf(name) === 0)) {
          oursFound = true;
          // Facebook shows a held comment to its author with a Pending
          // marker in its article or an adjacent sibling: found but
          // NOT published. A marker elsewhere on the page is not ours.
          const sibs = [a.previousElementSibling, a.nextElementSibling]
            .filter(s => s && !s.querySelector('article, div[role="article"]'))
            .map(s => s.innerText || '');
          const markerRe = /^\s*(pending|your comment is pending|waiting for|submitted for approval|pending approval)\b/i;
          oursPending = /\bpending\b|waiting for approval|submitted for approval/i.test(a.innerText || '')
            || sibs.some(t => markerRe.test(t) && t.trim().length <= 80);
          const failedRe = /couldn['\u2019]?t post your comment|could not post your comment|comment failed to post/i;
          oursFailed = failedRe.test(a.innerText || '') || sibs.some(t => failedRe.test(t));
          hrefs = Array.from(a.querySelectorAll('a[href]')).map(x => x.getAttribute('href') || '');
          const m = text.match(/(\d+)\s*(reaction|like)/);
          if (m) reactions = parseInt(m[1], 10);
        }
        if (!target && name && label.indexOf('comment by ' + name) !== -1) target = a;
      }
      if (target) {
        for (const a of arts) {
          const label = (a.getAttribute('aria-label') || '').toLowerCase();
          const m = label.match(/^reply by (.+?) to (.+?)'s comment/);
          if (m && m[2].indexOf(name) !== -1) {
            const author = m[1];
            const t = (a.innerText || '').replace(/\s+/g, ' ').trim();
            if (ours && norm(t).indexOf(ours) !== -1) continue; // our own reply
            replies.push({author: author, text: t.slice(0, 200)});
          }
        }
      }
      return {found: !!target, oursFound: oursFound, oursPending: oursPending, oursFailed: oursFailed, replies: replies, reactions: reactions, hrefs: hrefs};
    }"""

    def read_comment_activity(self, page, url: str, our_text: str, ctx) -> dict:
        """Open the comment/post link and report: our comment present?, replies
        under their comment, reactions on ours. Best effort; never raises.
        ``ours_pending`` means our text is on the page but Facebook is
        holding it for approval — found, NOT published."""
        out = {"ours_found": False, "ours_pending": False, "ours_failed": False, "replies": [], "reactions": 0,
               "found": False, "posted_url": "", "permalink": ""}
        try:
            if not url or not self._load(page, url, ctx, "comment_activity"):
                return out
            try:
                page.wait_for_timeout(2500)
            except Exception:
                time.sleep(2.5)
            if self._open_reel_comments(page):
                page.wait_for_timeout(1000)
            # Collapsed replies hide our comment: expand before reading.
            try:
                import comment_links

                comment_links.expand_replies(page)
                page.wait_for_timeout(800)
            except Exception:
                pass
            got = page.evaluate(self._COMMENT_ARTICLES_JS, {"name": (ctx or {}).get("profile_name") or "", "ours": our_text or ""}) or {}
            out["declined"] = self.comment_declined(page, our_text)
            out["ours_found"] = bool(got.get("oursFound"))
            out["ours_pending"] = bool(got.get("oursPending"))
            out["ours_failed"] = bool(got.get("oursFailed"))
            out["replies"] = got.get("replies") or []
            out["reactions"] = int(got.get("reactions") or 0)
            out["found"] = bool(got.get("found"))
            try:
                import comment_links

                posted = comment_links.extract_permalink(got.get("hrefs") or [], url)
                if comment_links.has_comment_id(posted):
                    out["posted_url"] = out["permalink"] = posted
            except Exception:
                pass
        except Exception as exc:  # noqa: BLE001
            _note(ctx, f"read comment activity failed: {exc}")
        return out

    _LOAD_MORE_COMMENTS_JS = r"""() => {
      let n = 0;
      const re = /^(view|see) (\d+ )?(more|previous|earlier)( \d+)? (comments?|replies|reply)|^view all \d+ (comments?|replies)/i;
      for (const b of document.querySelectorAll('div[role="button"], span[role="button"]')) {
        const t = (b.innerText || '').trim();
        if (t.length < 60 && re.test(t)) { try { b.click(); n++; } catch (e) {} }
      }
      for (const el of document.querySelectorAll('[role="dialog"] *, [role="complementary"] *, [role="main"]')) {
        if (el.scrollHeight > el.clientHeight + 40) { try { el.scrollTop = el.scrollTop + 600; } catch (e) {} }
      }
      window.scrollBy(0, 600);
      return n;
    }"""

    # Find their comment without relying on Facebook's labels: a visible "Reply" button whose own
    # block starts with their name and holds their words. Marks that block.
    _MARK_BY_TEXT_JS = r"""(arg) => {
      const norm = (t) => (t || '').normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, '');
      const seen = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && (!e.checkVisibility || e.checkVisibility({visibilityProperty: true})) && !e.closest('[aria-hidden="true"]'); };
      for (const e of document.querySelectorAll('[data-lh-art]')) e.removeAttribute('data-lh-art');
      const name = norm(arg.name), words = norm(arg.text).slice(0, 24);
      if (!name) return false;
      const isReply = (b) => (b.innerText || '').trim() === 'Reply';
      const all = Array.from(document.querySelectorAll('[role="button"], button')).filter(b => isReply(b) && seen(b));
      all.sort((a, b) => (b.closest('[role="dialog"]') ? 1 : 0) - (a.closest('[role="dialog"]') ? 1 : 0));
      for (const btn of all) {
        let c = btn;
        for (let i = 0; i < 9 && c.parentElement; i++) {
          c = c.parentElement;
          if (all.filter(x => c.contains(x)).length > 1) break;
          const t = norm(c.innerText);
          const at = t.indexOf(name);
          if (at >= 0 && at < 40 && (!words || t.indexOf(words) !== -1)) { c.setAttribute('data-lh-art', '1'); return true; }
        }
      }
      return false;
    }"""

    # A Reel opens as a video with its comments closed: press the comment icon of the reel on screen.
    _OPEN_REEL_COMMENTS_JS = r"""() => {
      const seen = (e) => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && r.bottom > 0 && r.top < innerHeight && (!e.checkVisibility || e.checkVisibility({visibilityProperty: true})) && !e.closest('[aria-hidden="true"]'); };
      if (Array.from(document.querySelectorAll('article[aria-label^="Comment by"], div[role="article"][aria-label^="Comment by"]')).some(seen)) return false;
      if (Array.from(document.querySelectorAll('[contenteditable="true"]')).some(b => seen(b) && /comment|answer|reply/i.test((b.getAttribute('aria-label') || '') + (b.getAttribute('aria-placeholder') || '')))) return false;
      const reel = /\/(reel|watch|videos)\b/.test(location.pathname);
      const btn = Array.from(document.querySelectorAll('[role="button"][aria-label]')).find(b => {
        const l = b.getAttribute('aria-label').trim();
        return seen(b) && (/^comment, [\d.,]+\s*[km]? comments?$/i.test(l) || (reel && /^(comment|leave a comment)$/i.test(l)));
      });
      if (!btn) return false;
      btn.click();
      return true;
    }"""

    def _open_reel_comments(self, page) -> bool:
        try:
            if page.evaluate(self._OPEN_REEL_COMMENTS_JS) is True:
                page.wait_for_timeout(2500)
                return True
        except Exception:
            pass
        return False

    # Facebook writes "Declined - See feedback" under a comment it (or the group) refused.
    _DECLINED_JS = r"""(probe) => {
      const norm = (t) => (t || '').toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, '');
      if (!probe) return false;
      for (const e of document.querySelectorAll('span, div, a')) {
        if (e.childElementCount !== 0 || norm(e.textContent) !== 'seefeedback') continue;
        let c = e;
        for (let i = 0; i < 10 && c.parentElement; i++) {
          c = c.parentElement;
          if (c.querySelectorAll('article, [role="article"]').length > 1) break;  // now it holds other comments too
          const t = norm(c.textContent);
          if (t.length > probe.length + 500) break;
          if (t.indexOf(probe) !== -1) { if (t.indexOf('declined') !== -1) return true; break; }
        }
      }
      return false;
    }"""

    def comment_declined(self, page, text: str) -> bool:
        probe = re.sub(r"[\W_]+", "", (text or "").lower())[-30:]
        try:
            return page.evaluate(self._DECLINED_JS, probe) is True
        except Exception:
            return False

    @staticmethod
    def _visible_match(loc, last: bool):
        """The first (or last) match that can really be seen; Facebook keeps hidden
        copies of a comment behind the post window. Prefers the one in a dialog."""
        found = []
        for i in range(min(loc.count(), 12)):
            one = loc.nth(i)
            if one.is_visible():
                found.append((bool(one.evaluate("e => !!e.closest('[role=\"dialog\"]')")), one))
        if not found:
            return None
        pool = [o for d, o in found if d] or [o for _, o in found]
        return pool[-1] if last else pool[0]

    def _has_reply(self, art) -> bool:
        try:
            buttons = art.locator('[role="button"], button').filter(has_text=re.compile(r"^\s*Reply\s*$"))
            return self._visible_match(buttons, False) is not None
        except Exception:
            return False

    def _show_all_comments(self, page):
        """Facebook hides comments under "Most relevant": switch to all of them."""
        try:
            btn = page.locator('div[role="button"]:has-text("Most relevant")').last
            if btn.count() and btn.is_visible():
                btn.click(timeout=3000)
                page.wait_for_timeout(800)
                opt = page.locator('div[role="menuitem"]:has-text("All comments")').first
                if opt.count() and opt.is_visible():
                    opt.click(timeout=3000)
                    page.wait_for_timeout(2000)
        except Exception:
            pass

    def _find_comment_article(self, page, url: str, name: str, ctx, rounds: int = 8):
        """The lead's own comment/reply on the open post (a VISIBLE one), or None.

        By the comment id in the stored link, then by name in Facebook's label,
        then by their name and words next to a "Reply" button. While it is not on
        screen: expand "View more comments", scroll, show "All comments"."""
        cid = re.search(r"[?&]comment_id=(\d+)", url or "")
        rid = re.search(r"[?&]reply_comment_id=(\d+)", url or "")
        tries = []  # (selector, pick_last)
        if rid:
            tries.append((f':is(article, div[role="article"])[aria-label^="Reply by"]:has(a[href*="reply_comment_id={rid.group(1)}"])', True))
        elif cid:
            tries.append((f':is(article, div[role="article"])[aria-label^="Comment by"]:has(a[href*="comment_id={cid.group(1)}"])', False))
        nm = (name or "").strip().replace("\\", " ").replace('"', " ")
        if nm:
            tries.append((f':is(article, div[role="article"])[aria-label*="Comment by {nm}" i], :is(article, div[role="article"])[aria-label*="Reply by {nm}" i]', False))
        for i in range(max(1, rounds)):
            if i in (0, 3):
                self._open_reel_comments(page)
            hit = None
            for sel, last in tries:
                try:
                    hit = self._visible_match(page.locator(sel), last)
                    if hit is not None:
                        break
                except Exception:
                    continue
            if hit is not None and self._has_reply(hit):
                return hit
            words = (ctx or {}).get("their_text") or ""
            if words and not rid:
                try:
                    if page.evaluate(self._MARK_BY_TEXT_JS, {"name": name, "text": words}):
                        return page.locator('[data-lh-art="1"]').first
                except Exception:
                    pass
            if hit is not None:
                return hit
            if _should_stop(ctx):
                return None
            try:
                if i == 2:
                    self._show_all_comments(page)
                page.evaluate(self._LOAD_MORE_COMMENTS_JS)
                page.wait_for_timeout(1500)
            except Exception:
                time.sleep(1.5)
        return None

    # Mark the text boxes already on the page, so the one "Reply" opens can be told apart.
    _MARK_OLD_BOXES_JS = r"""() => {
      for (const b of document.querySelectorAll('[data-lh-old],[data-lh-box]')) { b.removeAttribute('data-lh-old'); b.removeAttribute('data-lh-box'); }
      for (const b of document.querySelectorAll('[contenteditable="true"], [contenteditable=""], [role="textbox"], textarea')) b.setAttribute('data-lh-old', '1');
    }"""

    # Reply-box fallback when PICK_BOX_JS finds no reply/blank-labelled
    # box: Facebook often labels the reply editor "Comment as <name>",
    # which no label rule can tell from the post box — but it is the
    # box that just APPEARED (no data-lh-old) or holds the cursor.
    _FRESH_BOX_JS = r"""() => {
      const visible = (e) => { const r = e.getBoundingClientRect(); return r.width > 40 && r.height > 8 && (!e.checkVisibility || e.checkVisibility({visibilityProperty: true})) && !e.closest('[aria-hidden="true"]'); };
      const label = (e) => ((e.getAttribute('aria-label') || '') + ' ' + (e.getAttribute('aria-placeholder') || '')).toLowerCase().trim();
      const composer = /what'?s on your mind|create (a )?post|write something|share (an? )?(update|photo|post)|add a caption/;
      const boxes = Array.from(document.querySelectorAll('[contenteditable="true"], [contenteditable=""], [role="textbox"], textarea'))
        .filter(e => visible(e) && !composer.test(label(e)) && !/^(message|search)\b/.test(label(e)));
      const art = document.querySelector('[data-lh-art="1"]');
      const under = (e) => { if (!art) return 1e9; const d = e.getBoundingClientRect().top - art.getBoundingClientRect().bottom; return d > -80 && d < 320 ? Math.abs(d) : 1e9; };
      const nearest = (list) => list.slice().sort((a, b) => under(a) - under(b))[0] || null;
      const fresh = boxes.filter(e => !e.hasAttribute('data-lh-old'));
      const act = document.activeElement;
      const hit = (fresh.length ? nearest(fresh) : null)
        || (act && boxes.indexOf(act) !== -1 && !/^write a (public )?comment/.test(label(act)) ? act : null)
        || nearest(boxes.filter(e => under(e) < 1e9));
      if (!hit) return false;
      for (const b of document.querySelectorAll('[data-lh-box]')) b.removeAttribute('data-lh-box');
      hit.setAttribute('data-lh-box', '1');
      return true;
    }"""

    # Facebook may swap the box for a new editor when it is clicked: follow the cursor.
    _FOLLOW_CURSOR_JS = r"""() => {
      const a = document.activeElement;
      if (!a || !(a.isContentEditable || a.getAttribute('role') === 'textbox' || a.tagName === 'TEXTAREA') || /^message\b/i.test(a.getAttribute('aria-label') || '')) return !!document.querySelector('[data-lh-box="1"]');
      for (const b of document.querySelectorAll('[data-lh-box]')) b.removeAttribute('data-lh-box');
      a.setAttribute('data-lh-box', '1');
      return true;
    }"""

    # Is our text really on the page as a comment (NOT just still
    # sitting in the box, and NOT a sidebar/preview copy)? "shown" is
    # scoped to OUR article (both article forms) or, when Facebook
    # renders it without an article wrapper, the smallest comment-area
    # element holding it outside navigation/sidebar. "pending" is
    # scoped to that article + adjacent siblings only — the old
    # page-wide pending word let another held comment condemn ours,
    # and a page-wide shown let a preview clear an unsent comment.
    _COMMENT_STATE_JS = r"""(probe) => {
      const norm = (t) => (t || '').toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, '');
      const outside = (root) => { const c = root.cloneNode(true); c.querySelectorAll('[contenteditable="true"]').forEach(n => n.remove()); return c.textContent || ''; };
      const box = document.querySelector('[data-lh-box="1"]');
      let ours = null;
      for (const a of document.querySelectorAll('article, div[role="article"]')) {
        if (probe && norm(outside(a)).indexOf(probe) !== -1) { ours = a; break; }
      }
      if (!ours && probe) {
        let best = null;
        for (const e of document.querySelectorAll('[role="dialog"] div, [role="dialog"] span, [role="main"] div, [role="main"] span')) {
          if (e.closest('[role="navigation"], [role="complementary"], [role="banner"], [contenteditable="true"]')) continue;
          if (e.querySelector('[contenteditable="true"]')) continue;
          const t = norm(e.textContent);
          if (t.indexOf(probe) === -1 || t.length > probe.length + 300) continue;
          if (!best || t.length < norm(best.textContent).length) best = e;
        }
        ours = best;
      }
      const sibs = ours ? [ours.previousElementSibling, ours.nextElementSibling]
        .filter(s => s && !s.querySelector('article, div[role="article"]'))
        .filter(s => /^\s*(pending|your comment is pending|waiting for|submitted for approval|pending approval)\b/i.test(s.innerText || '')
          && (s.innerText || '').trim().length <= 80)
        .map(s => s.innerText || '') : [];
      const scopedPendingText = ours ? ((ours.innerText || '') + ' ' + sibs.join(' ')) : '';
      return {
        shown: !!ours,
        inBox: !!box && norm(box.textContent).indexOf(probe) !== -1,
        pending: /\bpending\b|submitted for approval|waiting for (admin )?approval/i.test(scopedPendingText),
        failed: !!ours && /couldn['\u2019]?t post your comment|could not post your comment|comment failed to post/i.test((ours.innerText || '') + ' ' + sibs.join(' ')),
        pendingNotice: /your comment is pending|pending (admin )?approval|submitted for approval|waiting for (admin )?approval/i.test(document.body.innerText || ''),
        hrefs: ours ? Array.from(ours.querySelectorAll('a[href]')).map(x => x.getAttribute('href') || '') : [],
      };
    }"""

    def _pick_box(self, page, mode: str, ctx, tries: int = 16):
        """The visible box to type in, marked data-lh-box.

        comment_links.PICK_BOX_JS is the picker (it excludes the
        "What's on your mind?" post composer, message and search
        boxes). Reply mode falls back to the just-appeared/cursor
        box when Facebook labels the reply editor "Comment as
        <name>", which no label rule can identify.
        """
        import comment_links

        for _ in range(tries):
            if _should_stop(ctx):
                return None
            try:
                if page.evaluate(comment_links.PICK_BOX_JS, mode):
                    return page.locator('[data-lh-box="1"]').first
            except Exception:
                pass
            if mode == "reply":
                try:
                    if page.evaluate(self._FRESH_BOX_JS):
                        return page.locator('[data-lh-box="1"]').first
                except Exception:
                    pass
            page.wait_for_timeout(500)
        return None

    def _open_reply_box(self, page, art, ctx):
        """Press "Reply" under the lead's comment and return the box it opens, or None.
        (Facebook puts that box NEXT TO the comment, not inside it.)"""
        try:
            art.scroll_into_view_if_needed(timeout=4000)
        except Exception:
            pass
        art.evaluate("e => e.setAttribute('data-lh-art', '1')")
        all_btn = art.locator('[role="button"], button').filter(has_text=re.compile(r"^\s*Reply\s*$"))
        if all_btn.count() == 0:
            return None
        btn = self._visible_match(all_btn, False)
        page.evaluate(self._MARK_OLD_BOXES_JS)
        try:
            if btn is None:
                raise RuntimeError("hidden")
            btn.click(timeout=4000)
        except Exception:
            (btn or all_btn.first).evaluate("e => e.click()")
        return self._pick_box(page, "reply", ctx)

    def _open_post_box(self, page, ctx):
        """The box for a comment on the post itself; opens the
        collapsed comment area if no editor is in the DOM yet.

        Rk Smart Investor: the post rendered in the feed with only a
        comment-count icon ("Comment, 1 comment") and no editor, so
        the exact-"Comment" click never fired and every retry said
        "comment box not found". Now: pick -> click the comment
        action / "Comment as <name>" placeholder (comment_links.
        OPEN_COMMENT_BOX_JS) -> pick again -> scroll/load-more ->
        open again -> pick. The placeholder click can also be what
        turns a role="textbox" shell into the real editor."""
        import comment_links

        self._open_reel_comments(page)
        page.evaluate(self._MARK_OLD_BOXES_JS)
        box = self._pick_box(page, "post", ctx, tries=8)
        if box is not None:
            return box
        for attempt in range(3):
            opened = False
            try:
                opened = comment_links.open_comment_box(page)
            except Exception:
                opened = False
            if not opened:
                self._click_first_visible(page, (
                    'div[role="button"][aria-label="Leave a comment"]',
                    'div[role="button"][aria-label="Comment"]',
                    'div[role="button"][aria-label^="Comment,"]',
                    'div[role="button"]:text-is("Comment")',
                ))
            page.wait_for_timeout(1200)
            box = self._pick_box(page, "post", ctx, tries=8)
            if box is not None:
                return box
            if attempt == 1:
                try:
                    page.evaluate(self._LOAD_MORE_COMMENTS_JS)
                except Exception:
                    pass
                page.wait_for_timeout(800)
        return None

    def _why_no_box(self, page) -> str:
        try:
            low = (page.inner_text("body") or "").lower().replace("\u2019", "'")
            empty = page.locator('article, [role="article"], [contenteditable="true"]').count() == 0
        except Exception:
            low, empty = "", False
        # the same words also appear inside shared posts: believe them only on an empty page
        if empty and "this content isn't available" in low:
            return "the post is no longer available"
        if re.search(r"(turned off commenting|commenting has been turned off|limited who can comment|comments are turned off)", low):
            return "comments are turned off on this post"
        if re.search(r"\bjoin group\b", low):
            return "this account must join the group before it can comment"
        return "comment box not found"

    def _focus_box(self, page, box):
        try:
            box.click(timeout=4000)
        except Exception:
            try:
                box.evaluate("e => { e.scrollIntoView({block: 'center'}); e.focus(); }")
            except Exception:
                pass
        page.wait_for_timeout(700)
        page.evaluate(self._FOLLOW_CURSOR_JS)
        try:
            editable = page.evaluate(
                "() => { const b = document.querySelector('[data-lh-box=\"1\"]');"
                " return !!b && (b.isContentEditable || b.tagName === 'TEXTAREA'); }")
        except Exception:
            editable = True
        if not editable:
            # The picked box was the collapsed "Comment as <name>"
            # shell; clicking it swaps in the real editor - pick that.
            import comment_links

            for mode in ("post", "reply"):
                try:
                    if page.evaluate(comment_links.PICK_BOX_JS, mode):
                        page.locator('[data-lh-box="1"]').first.click(timeout=3000)
                        page.wait_for_timeout(500)
                        page.evaluate(self._FOLLOW_CURSOR_JS)
                        break
                except Exception:
                    continue

    def _ours_pending(self, page, text: str, ctx, name: str = "") -> bool:
        """True when OUR comment's article (or an adjacent sibling)
        carries a Pending marker. Collapsed replies are expanded
        first. Article-scoped only: a pending word elsewhere on the
        page never condemns ours. Best effort; never raises."""
        try:
            import comment_links

            got = comment_links.read_ours(page, text, getattr(page, "url", "") or "")
            if got:
                return bool(got.get("ours_pending"))
        except Exception:
            pass
        try:
            got = page.evaluate(self._COMMENT_ARTICLES_JS,
                                {"name": (ctx or {}).get("profile_name") or name or "",
                                 "ours": text or ""}) or {}
            return bool(got.get("oursPending"))
        except Exception:
            return False

    def post_comment(self, page, url: str, text: str, name: str, is_post_author: bool, ctx) -> CommentResult:
        """Reply under the lead's comment (or comment on their post, mentioning
        them). Types like a person, then verifies the comment is on the page
        in OUR article (outside the typing box, pending scoped to that
        article + adjacent siblings). Never raises.

        Returns CommentResult {ok, detail, posted_url, pending} — also
        unpacks/compares as the legacy (ok, detail) tuple.

        ctx honoured: ``target_mode`` ("post" uses the post's comment
        box), ``article_search_rounds`` (bounded article hunt, default
        comment_links.ARTICLE_SEARCH_ROUNDS=3, was 8 rounds forever),
        ``fallback_to_post_box`` (article/reply box not found -> the
        post's own comment box instead of failing).
        """
        if _should_stop(ctx):
            return CommentResult(False, "stopped")
        try:
            _pace(ctx)
            if not url or not self._load(page, url, ctx, "post_comment"):
                return CommentResult(False, "page did not load")
            if self._check_block(page, ctx):
                return CommentResult(False, "blocked")
            self.dismiss_known_popups(page, ctx)
            page.wait_for_timeout(2500)
            text = re.sub(r"\s+", " ", text or "").strip()  # a line break would press Enter too early

            def snap(tag):
                try:  # evidence for the next look: what the agent's browser really showed
                    import sourcing_engine
                    sourcing_engine.snapshot(page, tag, lambda m: _note(ctx, m))
                except Exception:
                    pass

            def posted_url_of(got) -> str:
                try:
                    import comment_links

                    posted = comment_links.extract_permalink(
                        (got or {}).get("hrefs") or [], url)
                    return posted if comment_links.has_comment_id(posted) else ""
                except Exception:
                    return ""

            ctx = ctx or {}
            post_mode = bool(is_post_author) or ctx.get("target_mode") == "post"
            fallback = bool(ctx.get("fallback_to_post_box"))
            try:
                rounds = int(ctx.get("article_search_rounds") or 3)
            except (TypeError, ValueError):
                rounds = 3
            rounds = max(1, min(rounds, 8))

            box = None
            if post_mode:
                box = self._open_post_box(page, ctx)
                if box is None and self._why_no_box(page) == "comment box not found":
                    # The post may have closed (it opens as a dialog over the feed) or not finished
                    # opening: load it once more and look again before giving up.
                    snap("comment-box-not-found-first")
                    _note(ctx, "comment box not found - opening the post again once")
                    if self._load(page, url, ctx, "post_comment_retry"):
                        page.wait_for_timeout(3000)
                        box = self._open_post_box(page, ctx)
                if box is None:
                    snap("comment-box-not-found")
                    return CommentResult(False, self._why_no_box(page))
            else:
                art = self._find_comment_article(page, url, name, ctx, rounds=rounds)
                if art is not None:
                    box = self._open_reply_box(page, art, ctx)
                if box is None and fallback:
                    # Their article/reply box could not be found in the
                    # bounded search: comment on the post itself rather
                    # than hunting forever and never posting.
                    _note(ctx, "reply target not found - falling back to the post comment box")
                    box = self._open_post_box(page, ctx)
                if box is None:
                    if art is None:
                        snap("comment-not-found")
                        return CommentResult(False, "their comment was not found on the page")
                    snap("reply-box-not-found")
                    why = self._why_no_box(page)
                    return CommentResult(
                        False,
                        "the Reply box under their comment did not open"
                        if why == "comment box not found" else why)
            self._focus_box(page, box)
            try:
                self._human_type(page, text)
            except Exception:
                page.keyboard.type(text, delay=70)
            page.wait_for_timeout(900)
            probe = re.sub(r"[\W_]+", "", text.lower())[-30:]

            def state():
                try:
                    return page.evaluate(self._COMMENT_STATE_JS, probe) or {}
                except Exception:
                    return {}

            if probe and not state().get("inBox"):  # nothing arrived: focus again, put the text in at once
                self._focus_box(page, page.locator('[data-lh-box="1"]').first)
                if not state().get("inBox"):
                    page.keyboard.insert_text(text)
                    page.wait_for_timeout(900)
            if probe and not state().get("inBox"):
                snap("comment-not-typed")
                return CommentResult(False, "the text did not go into the comment box (nothing was sent)")
            page.keyboard.press("Enter")
            got = {}
            for i in range(24):
                page.wait_for_timeout(1000)
                got = state()
                if got.get("shown") and not got.get("inBox"):
                    page.wait_for_timeout(6000)  # a refusal appears a few seconds later
                    if self.comment_declined(page, text):
                        snap("comment-declined")
                        return CommentResult(False, DECLINED_COMMENT)
                    # Expand collapsed replies, then re-read scoped:
                    # the text showing is NOT proof it published —
                    # Facebook shows a held comment to its author with
                    # a Pending marker on its article/adjacent sibling.
                    try:
                        import comment_links

                        comment_links.expand_replies(page)
                    except Exception:
                        pass
                    got = state()
                    if got.get("failed"):
                        # "Couldn't post your comment. Try again" - the
                        # text showing is a local failure bubble, NOT a
                        # posted comment (Atharv). Press Facebook's own
                        # Try again once, then re-read truthfully.
                        try:
                            import comment_links

                            if comment_links.click_retry_failed(page, text):
                                _note(ctx, "Facebook could not post the comment - pressed Try again")
                                page.wait_for_timeout(4000)
                                got = state()
                        except Exception:
                            pass
                        if got.get("failed"):
                            snap("comment-couldnt-post")
                            return CommentResult(
                                False, "Facebook could not post the comment (Try again) - retrying automatically")
                    if got.get("pending") or self._ours_pending(page, text, ctx, name):
                        snap("comment-pending")
                        return CommentResult(False, PENDING_COMMENT,
                                             posted_url_of(got), pending=True)
                    # A published comment ALWAYS has its own permalink
                    # (timestamp link with comment_id); a Couldn't-post
                    # bubble or a Pending comment does not (live fault
                    # 12 Dec, Atharv: "posted" while Facebook showed
                    # Couldn't post + Pending). No link = not proven.
                    link = posted_url_of(got)
                    if not link:
                        try:
                            import comment_links

                            seen = comment_links.read_ours(page, text, url)
                            link = seen.get("posted_url") or ""
                            if seen.get("ours_failed") and not seen.get("ours_pending"):
                                snap("comment-couldnt-post")
                                return CommentResult(False, "Facebook could not post the comment (Try again) - retrying automatically")
                            if seen.get("ours_pending"):
                                snap("comment-pending")
                                return CommentResult(False, PENDING_COMMENT, pending=True)
                        except Exception:
                            link = ""
                    if not link:
                        snap("comment-unconfirmed")
                        return CommentResult(
                            False, "sent but not confirmed - Facebook shows the text but no comment link yet; "
                                   "it will be checked again, never posted twice")
                    return CommentResult(True, "comment posted", link)
                if i == 3 and got.get("inBox"):
                    # Enter left the text in the box (mention
                    # autocomplete swallowed it, or Enter-to-send is
                    # off): press the box's own Comment/Reply button
                    # BEFORE any Enter retry.
                    try:
                        import comment_links

                        if comment_links.click_send_button(page):
                            _note(ctx, "Enter left the comment in the box - pressed its send button")
                        else:
                            raise RuntimeError("no send button")
                    except Exception:
                        try:
                            self._focus_box(page, page.locator('[data-lh-box="1"]').first)
                            page.keyboard.press("End")
                            page.keyboard.press("Enter")
                        except Exception:
                            pass
                if i == 8 and got.get("inBox"):
                    try:  # still sitting there: one last Enter retry
                        self._focus_box(page, page.locator('[data-lh-box="1"]').first)
                        page.keyboard.press("End")
                        page.keyboard.press("Enter")
                    except Exception:
                        pass
            snap("comment-unconfirmed")
            if got.get("inBox"):
                return CommentResult(False, "the comment was typed but Facebook did not send it")
            if got.get("pending") or got.get("pendingNotice"):
                # Scoped pending on our article/sibling, or Facebook's
                # own submission notice ("Your comment is pending
                # approval"): held for approval, never published. A
                # generic pending word elsewhere on the page no
                # longer counts either way.
                return CommentResult(False, PENDING_COMMENT,
                                     posted_url_of(got), pending=True)
            return CommentResult(False, "sent but not confirmed - open it on Facebook and check before retrying")
        except Exception as exc:  # noqa: BLE001
            _note(ctx, f"post comment failed: {exc}")
            return CommentResult(False, str(exc))

    # ---- Stable mode: the agent's own post / story (stable_mode.py) ----
    def _stable_snap(self, page, tag, ctx):
        try:
            import sourcing_engine

            sourcing_engine.snapshot(page, tag, lambda m: _note(ctx, m))
        except Exception:
            pass

    @staticmethod
    def _stable_dry_run() -> bool:
        """Internal supervised-check flag: stop before the final
        click. Default is live."""
        import os

        return (os.environ.get("LEADHUNTER_STABLE_DRY_RUN") or "").strip().lower() in (
            "1", "true", "yes")

    @staticmethod
    def _stable_page_alive(page) -> bool:
        """Explicit closed/disconnected probe; fake/minimal pages
        without Playwright handles are not condemned by absence."""
        try:
            is_closed = getattr(page, "is_closed", None)
            if callable(is_closed) and is_closed():
                return False
        except Exception:
            return False
        try:
            context = getattr(page, "context", None)
            browser = getattr(context, "browser", None)
            is_connected = getattr(browser, "is_connected", None)
            if callable(is_connected) and not is_connected():
                return False
        except Exception:
            return False
        return True

    def _stable_gate(self, page, url, ctx, label) -> str:
        """Load a page for stable mode, recovering in the SAME run.

        A transient empty Facebook page gets: primary navigation
        (with _goto's own retry), one reload, then home/profile
        warm-up navigation back to the target. Checkpoint/logged-out/
        blocked stops immediately. '' when usable, else plain detail.
        Never raises."""
        if not self._stable_page_alive(page):
            return ("BitBrowser profile is not alive (page closed or "
                    "browser disconnected); stable mode will retry "
                    "automatically.")
        warm_urls = []
        for candidate in (self.base_url, f"{self.base_url}/me"):
            if candidate != url and candidate not in warm_urls:
                warm_urls.append(candidate)

        def usable() -> bool:
            marker = self.detect_block(page)
            if marker:
                self._stable_snap(page, f"stable-{label}-blocked", ctx)
                raise _StableBlocked(marker)
            self.dismiss_known_popups(page, ctx)
            return True

        try:
            if self._load(page, url, ctx, label, timeout_ms=45000):
                usable()
                return ""
            state = self.check_session(page, ctx)
            if state in ("checkpoint", "logged_out", "blocked"):
                self._stable_snap(page, f"stable-{label}-{state}", ctx)
                return f"{state}: Facebook session is not usable"
            if not self._stable_page_alive(page):
                return ("BitBrowser profile is not alive (page closed or "
                        "browser disconnected); stable mode will retry "
                        "automatically.")

            # Reload the hung/empty tab before giving up this run.
            _note(ctx, f"stable {label}: page did not load, reloading once")
            try:
                page.reload(wait_until="domcontentloaded", timeout=45000)
            except Exception as exc:  # noqa: BLE001
                _note(ctx, f"stable {label}: reload failed: {exc}")
            self._wait_ready(page, ctx)
            state = self.check_session_with_retry(page, ctx)
            if state == "ok":
                usable()
                return ""
            if state in ("checkpoint", "logged_out", "blocked"):
                self._stable_snap(page, f"stable-{label}-{state}", ctx)
                return f"{state}: Facebook session is not usable"

            # Warm the session on home/profile, then return to the
            # exact post/story target in this same run.
            for warm_url in warm_urls:
                if not self._stable_page_alive(page):
                    return ("BitBrowser profile is not alive (page closed or "
                            "browser disconnected); stable mode will retry "
                            "automatically.")
                _note(ctx, f"stable {label}: trying {warm_url} then target")
                if not self._load(
                        page, warm_url, ctx, f"{label}-warm",
                        timeout_ms=45000):
                    state = self.check_session(page, ctx)
                    if state in ("checkpoint", "logged_out", "blocked"):
                        self._stable_snap(
                            page, f"stable-{label}-{state}", ctx)
                        return f"{state}: Facebook session is not usable"
                    continue
                if self._load(page, url, ctx, label, timeout_ms=45000):
                    usable()
                    return ""
                state = self.check_session(page, ctx)
                if state in ("checkpoint", "logged_out", "blocked"):
                    self._stable_snap(page, f"stable-{label}-{state}", ctx)
                    return f"{state}: Facebook session is not usable"
        except _StableBlocked as exc:
            return f"blocked: {exc}"
        except Exception as exc:  # noqa: BLE001 - gate never raises
            _note(ctx, f"stable {label}: load recovery failed: {exc}")
            if not self._stable_page_alive(page):
                return ("BitBrowser profile is not alive (page closed or "
                        "browser disconnected); stable mode will retry "
                        "automatically.")
        return "page did not load"

    def _stable_first_visible(self, page, selectors):
        for selector in selectors:
            try:
                loc = page.locator(selector).first
                if loc.count() > 0 and loc.is_visible():
                    return loc
            except Exception:
                continue
        return None

    def _stable_wait_visible(self, page, selectors, tries=20):
        for _ in range(tries):
            loc = self._stable_first_visible(page, selectors)
            if loc is not None:
                return loc
            try:
                page.wait_for_timeout(500)
            except Exception:
                time.sleep(0.5)
        return None

    def _stable_image_sources(self, page):
        sources = []
        try:
            imgs = page.locator(
                'div[role="dialog"] img, img[src^="blob:"], '
                'img[src^="data:image"]')
            for i in range(min(imgs.count(), 30)):
                try:
                    item = imgs.nth(i) if hasattr(imgs, "nth") else imgs.first
                    src = item.get_attribute("src") if hasattr(
                        item, "get_attribute") else None
                except Exception:
                    src = None
                sources.append(src or f"image-{i}")
        except Exception:
            pass
        return sources

    def _stable_preview_present(self, page, baseline=None) -> bool:
        baseline = baseline if baseline is not None else getattr(
            self, "_stable_preview_baseline", [])
        current = self._stable_image_sources(page)
        if any(src not in baseline for src in current):
            return True
        # Attachment controls only appear for an uploaded item; the
        # profile avatar alone must never count as a poster preview.
        return self._stable_first_visible(page, (
            'div[role="dialog"] [aria-label="Remove photo"]',
            'div[role="dialog"] [aria-label="Remove attachment"]',
            '[aria-label="Remove photo"]',
            '[aria-label="Remove attachment"]',
        )) is not None

    def _stable_wait_preview(self, page, baseline, tries=10) -> bool:
        for _ in range(tries):
            if self._stable_preview_present(page, baseline):
                return True
            try:
                page.wait_for_timeout(500)
            except Exception:
                time.sleep(0.5)
        return self._stable_preview_present(page, baseline)

    def _stable_attach_image(self, page, image_path, ctx, button_selectors) -> bool:
        """Attach an image and require a NEW preview (not avatar)."""
        baseline = self._stable_image_sources(page)
        self._stable_preview_baseline = baseline
        if self._stable_preview_present(page, baseline):
            return True
        selectors = (
            'div[role="dialog"] input[type="file"][accept*="image"]',
            'div[role="dialog"] input[type="file"]',
            'input[type="file"][accept*="image"]',
            'input[type="file"]',
        )
        tried = set()
        for selector in selectors:
            try:
                inputs = page.locator(selector)
                count = min(inputs.count(), 10)
            except Exception:
                continue
            for i in range(count):
                if (selector, i) in tried:
                    continue
                tried.add((selector, i))
                try:
                    item = inputs.nth(i) if hasattr(inputs, "nth") else inputs.first
                    item.set_input_files(image_path)
                except Exception:
                    continue
                if self._stable_wait_preview(page, baseline, tries=6):
                    return True
        button = self._stable_first_visible(page, button_selectors)
        if button is not None:
            try:
                with page.expect_file_chooser(timeout=8000) as chooser:
                    button.click(timeout=5000)
                chooser.value.set_files(image_path)
                if self._stable_wait_preview(page, baseline, tries=20):
                    return True
            except Exception:
                pass
            # Click may have exposed the correct hidden input.
            for selector in selectors:
                try:
                    inputs = page.locator(selector)
                    if inputs.count() > 0:
                        item = inputs.nth(0) if hasattr(inputs, "nth") else inputs.first
                        item.set_input_files(image_path)
                        if self._stable_wait_preview(page, baseline, tries=10):
                            return True
                except Exception:
                    continue
        return False

    @staticmethod
    def _stable_caption_present(page, box, text: str) -> bool:
        """True only when the FULL caption is in the composer.

        Reads the textbox itself first, then the page body (some
        composer variants expose the text only there). Whitespace and
        zero-width characters are normalised; a truncated or missing
        caption is False, so the caller must not click Post."""
        def norm(value) -> str:
            value = re.sub(r"[​-‍﻿]", "", str(value or ""))
            return re.sub(r"\s+", " ", value).strip().lower()

        want = norm(text)
        if not want:
            return False
        candidates = []
        try:
            candidates.append(box.inner_text(timeout=2000))
        except TypeError:
            try:
                candidates.append(box.inner_text())
            except Exception:
                pass
        except Exception:
            pass
        try:
            candidates.append(page.inner_text("body"))
        except Exception:
            pass
        return any(want in norm(c) for c in candidates)

    def _stable_find_textbox(self, page, tries=12):
        selectors = (
            'div[role="dialog"] div[contenteditable="true"][role="textbox"]',
            'div[role="dialog"] [role="textbox"]',
            'div[role="dialog"] div[contenteditable="true"]',
            'div[role="dialog"] [contenteditable="true"]',
            'div[role="dialog"] div[contenteditable]',
            '[contenteditable="true"][aria-label^="What\'s on your mind"]',
        )
        for attempt in range(tries):
            box = self._stable_first_visible(page, selectors)
            if box is not None:
                return box
            if attempt in (2, 6):
                # Empty Create post dialog: click its prompt/body to
                # materialise/focus the editor variant Facebook uses.
                self._click_first_visible(page, (
                    'div[role="dialog"] [aria-label^="What\'s on your mind"]',
                    'div[role="dialog"] div[role="button"]:has-text("What\'s on your mind")',
                    'div[role="dialog"] p',
                    'div[role="dialog"]',
                ))
            try:
                page.wait_for_timeout(500)
            except Exception:
                time.sleep(0.5)
        return (self._stable_first_visible(page, selectors)
                or self._stable_wait_visible(page, selectors, tries=1))

    def _stable_ensure_caption(self, page, box, text: str) -> bool:
        """Type, verify, and repair a truncated caption before Post."""
        for attempt in range(3):
            try:
                box.click(timeout=4000)
            except Exception:
                pass
            if attempt == 0:
                self._human_type(page, text)
            else:
                keyboard = getattr(page, "keyboard", None)
                try:
                    if keyboard is not None:
                        keyboard.press("Control+A")
                        keyboard.press("Backspace")
                        if hasattr(keyboard, "insert_text"):
                            keyboard.insert_text(text)
                        else:
                            self._human_type(page, text)
                    elif hasattr(box, "fill"):
                        box.fill(text)
                    else:
                        self._human_type(page, text)
                except Exception:
                    try:
                        self._human_type(page, text)
                    except Exception:
                        pass
            try:
                page.wait_for_timeout(800)
            except Exception:
                time.sleep(0.8)
            if self._stable_caption_present(page, box, text):
                return True
        return False

    def create_post(self, page, text: str, image_path: str = "",
                    ctx: dict | None = None) -> tuple[bool, str]:
        """Publish one post on the account's own profile, with the
        account's default audience (never changed here). Returns
        (ok, detail); an unconfirmed publish says so plainly and is
        never resent by the caller. Never raises."""
        ctx = ctx or {"note": lambda m: None, "should_stop": lambda: False}
        if not image_path:
            return False, "poster image required (nothing posted)"
        try:
            box = None
            textbox_selectors = (
                'div[role="dialog"] div[contenteditable="true"][role="textbox"]',
                'div[role="dialog"] [contenteditable="true"]',
                '[contenteditable="true"][aria-label^="What\'s on your mind"]',
            )
            opener_selectors = (
                '[aria-label^="What\'s on your mind"]',
                'div[role="button"]:has-text("What\'s on your mind")',
                '[aria-label="Create a post"]',
                'div[role="button"]:has-text("Create post")',
                '[aria-label="Create post"]',
                'div[role="button"]:has-text("Write something")',
            )
            last_gate = ""
            for url in (f"{self.base_url}/me", self.base_url,
                        f"{self.base_url}/me"):
                gate = self._stable_gate(page, url, ctx, "stable-post")
                if gate:
                    last_gate = gate
                    if gate == "page did not load":
                        continue  # profile -> home -> profile fallback
                    return False, gate
                try:
                    page.wait_for_timeout(2000)
                except Exception:
                    time.sleep(2)
                try:
                    self.dismiss_known_popups(page, ctx)
                except Exception:
                    pass
                box = self._stable_find_textbox(page, tries=2)
                if box is not None:
                    break
                if self._click_first_visible(page, opener_selectors):
                    box = self._stable_find_textbox(page, tries=16)
                    if box is not None:
                        break
                try:
                    page.keyboard.press("Escape")
                except Exception:
                    pass
                try:
                    page.mouse.wheel(0, 600)
                except Exception:
                    pass
            if box is None:
                self._stable_snap(page, "stable-post-no-composer", ctx)
                if last_gate == "page did not load":
                    return False, last_gate
                if self._stable_first_visible(page, ('div[role="dialog"]',)):
                    return False, "post textbox did not open (nothing posted)"
                return False, "post composer not found (nothing posted)"
            if image_path:
                if not self._stable_attach_image(page, image_path, ctx, (
                        'div[role="dialog"] [aria-label="Photo/video"]',
                        'div[role="dialog"] div[role="button"]:has-text("Photo/video")',
                        '[aria-label="Photo/video"]',
                )):
                    self._stable_snap(page, "stable-post-no-preview", ctx)
                    return False, "image preview did not appear (nothing posted)"
                box = self._stable_wait_visible(page, (
                    'div[role="dialog"] div[contenteditable="true"][role="textbox"]',
                    'div[role="dialog"] [contenteditable="true"]',
                )) or box
            if not self._stable_ensure_caption(page, box, text):
                self._stable_snap(page, "stable-post-caption-incomplete", ctx)
                return False, ("caption incomplete in composer (nothing posted) - "
                               "retryable: the full caption text was not present before Post")
            if image_path and hasattr(self, "_stable_preview_baseline") and not self._stable_preview_present(page):
                self._stable_snap(page, "stable-post-no-preview", ctx)
                return False, "image preview did not appear (nothing posted)"
            if self._stable_dry_run():
                self._stable_snap(page, "stable-post-dry-run", ctx)
                return False, "dry run: stopped before the final Post click (nothing posted)"
            post_selectors = (
                'div[role="dialog"] div[role="button"][aria-label="Post"]',
                'div[role="dialog"] div[role="button"]:text-is("Post")',
                'div[role="dialog"] button:text-is("Post")',
            )
            if not self._wait_for_visible(page, post_selectors, timeout_ms=5000):
                self._stable_snap(page, "stable-post-no-button", ctx)
                return False, "Post button not found (nothing posted)"
            if not self._click_first_visible(page, post_selectors):
                self._stable_snap(page, "stable-post-no-button", ctx)
                return False, "Post button not found (nothing posted)"
            probe = re.sub(r"\s+", " ", text or "").strip()[:60].lower()
            for _ in range(30):
                try:
                    page.wait_for_timeout(500)
                except Exception:
                    time.sleep(0.5)
                try:
                    body = (page.inner_text("body") or "").lower()
                except Exception:
                    body = ""
                if "your post is now" in body or "post published" in body:
                    return True, "post published"
                dialog_box = self._stable_first_visible(page, (
                    'div[role="dialog"] [contenteditable="true"]',))
                if dialog_box is None:
                    return True, "post published (composer closed)"
                if probe and probe in body and "create post" not in body:
                    return True, "post published"
            self._stable_snap(page, "stable-post-unconfirmed", ctx)
            return False, ("sent but not confirmed - open Facebook and "
                           "check before retrying")
        except Exception as exc:  # noqa: BLE001
            _note(ctx, f"stable post failed: {exc}")
            self._stable_snap(page, "stable-post-failed", ctx)
            return False, str(exc)

    def _stable_story_share_selectors(self):
        return (
            'div[role="button"][aria-label="Share to story"]',
            'div[role="button"][aria-label="Share to Story"]',
            '[role="button"][aria-label*="Share to story" i]',
            'div[role="button"]:has-text("Share to story")',
            'button:has-text("Share to story")',
            '[role="button"]:has-text("Share to Story")',
            'div[role="button"][aria-label="Share"]',
            'div[role="button"]:text-is("Share")',
            'button:text-is("Share")',
        )

    def _stable_story_completed(self, page, share_selectors) -> bool:
        try:
            body = (page.inner_text("body") or "").lower()
            url = (page.url or "").lower()
        except Exception:
            body, url = "", ""
        if any(text in body for text in (
                "your story has been shared", "story shared",
                "story published", "your story is now",
                "your story was shared")):
            return True
        if "your story" in body and ("shared" in body or "published" in body):
            return True
        if url and "/stories/create" not in url:
            return True
        if self._stable_first_visible(page, share_selectors) is None and (
                "create a photo story" in body or "create story" in body):
            return True
        return False

    def _stable_click_story_share(self, page, ctx) -> tuple[bool, str]:
        """Click Share to Story on the preview page and verify.

        Live fault: preview stayed open and story never completed.
        The button may use capital-S aria text, sit below the fold,
        or swallow the first click. Scroll, try selector variants,
        dismiss popups, and retry only while the same preview/share
        button is still visibly present. If sharing/uploading text
        appears, wait and treat an unresolved end as unconfirmed,
        never blindly click again."""
        selectors = self._stable_story_share_selectors()
        if not self._wait_for_visible(page, selectors, timeout_ms=8000):
            # Preview controls can be below the fold.
            for scroll in ("window.scrollTo(0, document.body.scrollHeight)",
                           "window.scrollTo(0, 0)"):
                try:
                    page.evaluate(scroll)
                except Exception:
                    pass
                try:
                    page.wait_for_timeout(700)
                except Exception:
                    time.sleep(0.7)
                if self._wait_for_visible(page, selectors, timeout_ms=2500):
                    break
            else:
                return False, "Share to story button not found (nothing posted)"
        for attempt in range(3):
            try:
                self.dismiss_known_popups(page, ctx)
            except Exception:
                pass
            for scroll in ("window.scrollTo(0, document.body.scrollHeight)",
                           "window.scrollTo(0, 0)"):
                try:
                    page.evaluate(scroll)
                except Exception:
                    pass
            clicked = self._click_first_visible(page, selectors)
            if not clicked:
                # Focus + Enter fallback for a visible but overlayed
                # React button.
                loc = self._stable_first_visible(page, selectors)
                if loc is not None:
                    try:
                        loc.scroll_into_view_if_needed(timeout=3000)
                    except Exception:
                        pass
                    try:
                        loc.focus(timeout=3000)
                        page.keyboard.press("Enter")
                        clicked = True
                    except Exception:
                        pass
            if not clicked:
                return False, "Share to story button not found (nothing posted)"
            sharing_seen = False
            for _ in range(24):
                try:
                    page.wait_for_timeout(500)
                except Exception:
                    time.sleep(0.5)
                if self._stable_story_completed(page, selectors):
                    return True, "story published"
                try:
                    body = (page.inner_text("body") or "").lower()
                except Exception:
                    body = ""
                if any(text in body for text in (
                        "sharing your story", "uploading your story",
                        "posting your story", "sharing...")):
                    sharing_seen = True
                if self._stable_first_visible(page, selectors) is None:
                    # Button vanished without a completion marker:
                    # give Facebook a little longer, then unconfirmed.
                    continue
                # Same preview + Share button still present after a
                # short settle means the click was swallowed; retry.
                if attempt < 2:
                    break
            if sharing_seen:
                return False, ("sent but not confirmed - open Facebook and "
                               "check before retrying")
            _note(ctx, f"stable story: Share click {attempt + 1} did not "
                       "complete, retrying on preview page")
        if self._stable_story_completed(page, selectors):
            return True, "story published"
        if self._stable_first_visible(page, selectors) is not None:
            return False, "Share to story did not complete (nothing posted)"
        return False, ("sent but not confirmed - open Facebook and "
                       "check before retrying")

    def create_story(self, page, text: str, image_path: str = "",
                     ctx: dict | None = None) -> tuple[bool, str]:
        """Publish one story (image card preferred; the card already
        carries the text). Default audience, never changed here.
        Returns (ok, detail); unconfirmed is never resent."""
        ctx = ctx or {"note": lambda m: None, "should_stop": lambda: False}
        if not image_path:
            return False, "poster image required (nothing posted)"
        try:
            gate = self._stable_gate(
                page, f"{self.base_url}/stories/create", ctx, "stable-story")
            if gate:
                return False, gate
            try:
                page.wait_for_timeout(2000)
            except Exception:
                time.sleep(2)
            if image_path:
                if not self._stable_attach_image(page, image_path, ctx, (
                        '[aria-label="Create a photo story"]',
                        'div[role="button"]:has-text("Create a photo story")',
                        'div[role="button"]:has-text("Upload photo")',
                        'div[role="button"]:has-text("Add photo")',
                )):
                    # The create page may need its entry button first.
                    entry = self._stable_first_visible(page, (
                        '[aria-label="Create story"]',
                        'div[role="button"]:has-text("Create story")',
                    ))
                    if entry is not None:
                        entry.click(timeout=5000)
                        try:
                            page.wait_for_timeout(1500)
                        except Exception:
                            time.sleep(1.5)
                    if not self._stable_attach_image(page, image_path, ctx, (
                            '[aria-label="Create a photo story"]',
                            'div[role="button"]:has-text("Create a photo story")',
                            'div[role="button"]:has-text("Upload photo")',
                            'div[role="button"]:has-text("Add photo")',
                    )):
                        self._stable_snap(page, "stable-story-no-preview", ctx)
                        return False, "story image preview did not appear (nothing posted)"
            else:
                entry = self._stable_wait_visible(page, (
                    '[aria-label="Create a text story"]',
                    'div[role="button"]:has-text("Create a text story")',
                    'div[role="button"]:has-text("Text story")',
                ))
                if entry is not None:
                    entry.click(timeout=5000)
                    try:
                        page.wait_for_timeout(1200)
                    except Exception:
                        time.sleep(1.2)
                box = self._stable_wait_visible(page, (
                    '[contenteditable="true"][role="textbox"]',
                    'textarea',
                    '[contenteditable="true"]',
                ), tries=10)
                if box is None:
                    self._stable_snap(page, "stable-story-no-textbox", ctx)
                    return False, "story textbox did not open (nothing posted)"
                try:
                    box.click(timeout=4000)
                except Exception:
                    pass
                self._human_type(page, text)
            if image_path and hasattr(self, "_stable_preview_baseline") and not self._stable_preview_present(page):
                self._stable_snap(page, "stable-story-no-preview", ctx)
                return False, "story image preview did not appear (nothing posted)"
            if self._stable_dry_run():
                self._stable_snap(page, "stable-story-dry-run", ctx)
                return False, "dry run: stopped before the final Share click (nothing posted)"
            ok, detail = self._stable_click_story_share(page, ctx)
            if not ok:
                self._stable_snap(page, "stable-story-share-incomplete", ctx)
            return ok, detail
        except Exception as exc:  # noqa: BLE001
            _note(ctx, f"stable story failed: {exc}")
            self._stable_snap(page, "stable-story-failed", ctx)
            return False, str(exc)

    def accept_message_request(self, page, thread_url: str, ctx) -> bool:
        """Open a Message Request so we can reply (best effort)."""
        try:
            if not self._goto(page, thread_url, ctx, "accept_request"):
                return False
            self._click_first_visible(page, (
                'div[role="button"]:has-text("Accept")',
                'div[role="button"]:has-text("Reply")',
                'button:has-text("Accept")',
            ))
            return True
        except Exception:
            return False

    def _find_sent_thread(self, page, ctx, text):
        """The chat we just wrote in: the inbox row whose last line is
        'You: <our text>'. The preview shows the message BEGINNING, so
        matching probes the head (selfheal.inbox_row_has_text)."""
        name = (ctx or {}).get("profile_name") or ""
        for _ in range(4):
            try:
                rows = self.read_messenger_threads(page, ctx, "inbox")
            except Exception:
                rows = []
            url = selfheal.inbox_row_has_text(rows, name, text)
            if url:
                return url
            try:
                page.wait_for_timeout(3000)
            except Exception:
                time.sleep(3)
        return None

    def _human_type(self, page, text):
        """Type like a person: key by key, uneven rhythm, small pauses."""
        for ch in text:
            page.keyboard.type(ch)
            d = random.uniform(0.03, 0.09)
            if ch in ".,!?":
                d += random.uniform(0.1, 0.35)
            elif ch == " " and random.random() < 0.08:
                d += random.uniform(0.2, 0.6)
            page.wait_for_timeout(int(d * 1000))

    def _wait_composer(self, page):
        """Wait for the conversation pane's message box (never a docked
        popup's); press Continue if a secured-chat screen blocks it."""
        for _ in range(25):
            try:
                if self._messenger_composer(page) is not None:
                    break
                cont = page.locator(
                    'div[role="button"]:has-text("Continue"), button:has-text("Continue")'
                ).last
                if cont.count() > 0 and cont.is_visible():
                    cont.click(timeout=3000)
            except Exception:
                pass
            try:
                page.wait_for_timeout(1000)
            except Exception:
                time.sleep(1)

    def _body_after_send(self, page, text):
        """Page text after reload; waits (and presses Continue) until the
        sent message's HEAD shows. Degraded fallback only — structured
        verification (_verify_sent_in_thread) is the real proof, and it
        still requires head AND tail before counting a send."""

        def norm(s):
            s = (s or "").replace("\u2019", "'").replace("\u2018", "'")
            s = s.replace("\u201c", '"').replace("\u201d", '"')
            return re.sub(r"\s+", " ", s)

        probe = norm(text).strip()[:40]
        body = ""
        for _ in range(20):
            try:
                body = norm(page.inner_text("body") or "")
            except Exception:
                body = ""
            if probe and probe in body:
                return body
            try:
                cont = page.locator(
                    'div[role="button"]:has-text("Continue"), button:has-text("Continue")'
                ).last
                if cont.count() > 0 and cont.is_visible():
                    cont.click(timeout=3000)
            except Exception:
                pass
            try:
                page.wait_for_timeout(1000)
            except Exception:
                time.sleep(1)
        return body

    def detect_block(self, page: Page) -> str | None:
        """Return the matched block marker, or None when no block is seen."""
        try:
            url = (page.url or "").lower()
            if "/checkpoint" in url or "checkpoint" in url:
                return "checkpoint"
            try:
                body = page.inner_text("body")[:20000].lower()
            except Exception:
                body = ""
            for marker in BLOCK_MARKERS:
                if marker in body:
                    return marker
            return None
        except Exception:
            return None

    def _page_state(self, page: Page) -> str:
        """One-line page state for logs: url/title/body_len/body snippet
        plus login_form / checkpoint / link count, so an empty page can
        be told apart from a login wall or a page that never rendered."""
        try:
            url = page.url or ""
        except Exception:
            url = "?"
        try:
            title = page.title() or ""
        except Exception:
            title = ""
        try:
            body = page.inner_text("body") or ""
        except Exception:
            body = ""
        try:
            login_form = page.locator('input[type="password"]').count() > 0
        except Exception:
            login_form = False
        try:
            links = len(page.query_selector_all("a[href]"))
        except Exception:
            links = 0
        checkpoint = "checkpoint" in (url + " " + body).lower()
        return (
            f"url={url} title={_clean_text(title, 120)} "
            f"body_len={len(body)} body='{_clean_text(body, 200)}' "
            f"login_form={int(login_form)} checkpoint={int(checkpoint)} "
            f"links={links}"
        )

    def _check_block(self, page: Page, ctx: dict | None) -> str | None:
        """Detect a block, report it via ctx, and return the marker."""
        marker = self.detect_block(page)
        if marker:
            _blocked(
                ctx, f"Facebook block/warning: {marker} | {self._page_state(page)}"
            )
            _activity(ctx, "blocked", f"Facebook block: {marker}")
        return marker

    def _click_first_visible(self, page: Page, selectors) -> bool:
        """Click the first visible locator among the selectors.

        Normal click first (the element is scrolled into view).
        If every normal click fails — e.g. an invisible overlay
        swallows the event, which Facebook's React can do while
        Playwright still reports the click as done — retry with
        force=True, which bypasses the actionability checks.
        Returns True when a click happened. Never raises.
        """
        for force in (False, True):
            for selector in selectors:
                try:
                    loc = page.locator(selector).first
                    if loc.count() > 0 and loc.is_visible():
                        if not force:
                            try:
                                loc.scroll_into_view_if_needed(timeout=3000)
                            except Exception:
                                pass
                        loc.click(timeout=5000, force=force)
                        return True
                except Exception:
                    continue
        return False

    def _wait_for_visible(self, page: Page, selectors, timeout_ms: int = 5000) -> bool:
        """Poll until any of the selectors is visible (or the bound
        expires). Waiting for the TEXT to exist is not enough —
        Facebook's React can leave the text in the DOM while the
        menu is still half-rendered and not clickable yet. Never
        raises."""
        polls = max(1, int(timeout_ms / 500))
        for _ in range(polls):
            for selector in selectors:
                try:
                    loc = page.locator(selector).first
                    if loc.count() > 0 and loc.is_visible():
                        return True
                except Exception:
                    continue
            try:
                page.wait_for_timeout(500)
            except Exception:
                time.sleep(0.5)
        return False

    def _wait_for_text(self, page: Page, text: str, timeout_ms: int = 5000) -> bool:
        """Poll until the body contains the text (or the bound expires)."""
        polls = max(1, int(timeout_ms / 500))
        for _ in range(polls):
            try:
                body = page.inner_text("body") or ""
                if text.lower() in body.lower():
                    return True
            except Exception:
                pass
            try:
                page.wait_for_timeout(500)
            except Exception:
                time.sleep(0.5)
        return False

    def _profile_url(self, href: str | None) -> str | None:
        """Normalise an href to a canonical profile URL, or None.

        ``profile.php?id=...`` is handled BEFORE stripping the query
        string. Dotted usernames (john.smith) are allowed; file-like
        slugs (.jpg/.html/.php) and nav paths are rejected.
        """
        if not href:
            return None
        href = href.strip()
        if not href or href.startswith(("javascript:", "#", "mailto:")):
            return None
        try:
            parsed = urlparse(href)
        except Exception:
            return None
        if parsed.netloc and "facebook.com" not in parsed.netloc.lower():
            return None
        path = (parsed.path or "").rstrip("/")
        if not path or path == "/":
            return None
        segments = [s for s in path.split("/") if s]
        if not segments:
            return None
        first = segments[0].lower()
        # profile.php?id=... — extract the id before dropping the query.
        if first == "profile.php":
            ids = parse_qs(parsed.query).get("id")
            if ids and ids[0].isdigit():
                return f"{self.base_url}/profile.php?id={ids[0]}"
            return None
        if first in _NAV_PATHS:
            return None
        if len(segments) > 2:
            return None
        # File-like slugs are not profiles (e.g. /photo.jpg, /page.html).
        if _FILE_EXT_RE.search(path):
            return None
        # Username: letters/digits/dots/underscores, must contain a letter.
        username = segments[0]
        if not re.fullmatch(r"[A-Za-z0-9._-]+", username):
            return None
        if not re.search(r"[A-Za-z]", username):
            return None
        return f"{self.base_url}/{username}"

    def _group_url(self, href: str | None) -> str | None:
        """Normalise an href to a group URL, or None."""
        if not href:
            return None
        try:
            parsed = urlparse(href.strip())
        except Exception:
            return None
        if parsed.netloc and "facebook.com" not in parsed.netloc.lower():
            return None
        path = (parsed.path or "").rstrip("/")
        m = re.fullmatch(r"/groups/([A-Za-z0-9._-]+)", path)
        if not m:
            return None
        return f"{self.base_url}/groups/{m.group(1)}"

    def _post_url(self, href: str | None) -> str | None:
        """Normalise an href to a post/permalink URL, or None."""
        if not href:
            return None
        href = href.strip()
        try:
            parsed = urlparse(href)
        except Exception:
            return None
        if parsed.netloc and "facebook.com" not in parsed.netloc.lower():
            return None
        path = parsed.path or ""
        if "/posts/" in path or "/permalink/" in path or "story_fbid" in parsed.query:
            return href if href.startswith("http") else f"{self.base_url}{href}"
        return None

    def _anchors(self, page: Page) -> list:
        """All <a href> elements currently on the page (never raises)."""
        try:
            return list(page.query_selector_all("a[href]"))
        except Exception:
            return []

    def _links(self, page: Page) -> list[tuple[str, str]]:
        """All (href, link text) pairs currently on the page."""
        out: list[tuple[str, str]] = []
        for a in self._anchors(page):
            try:
                href = a.get_attribute("href") or ""
                text = _clean_text(a.inner_text() or "", 120)
            except Exception:
                continue
            if href:
                out.append((href, text))
        return out

    def _member_count_for(self, page: Page, anchor, name: str) -> int | None:
        """Best-effort member/follower count for a group/page result.

        (1) text near the result (anchor ancestor, via _nearby_text_for);
        (2) fall back to searching the page body for "<name> ... N
        members/followers" in a short window after the name. Never
        raises; returns None when no count is exposed.
        """
        try:
            nearby = _nearby_text_for(page, anchor)
            if nearby:
                count = _parse_member_count(nearby)
                if count is not None:
                    return count
        except Exception:
            pass
        try:
            body = page.inner_text("body") or ""
            if name and body:
                idx = body.lower().find(name.lower())
                if idx >= 0:
                    window = body[idx : idx + len(name) + 120]
                    return _parse_member_count(window)
        except Exception:
            pass
        return None

    def _scroll_and_collect(
        self, page: Page, ctx: dict | None, rounds: int = 8, wait_ms: int = 2000
    ) -> None:
        """Scroll the page in steps so lazy-loaded content renders."""
        for _ in range(rounds):
            if _should_stop(ctx):
                return
            try:
                page.evaluate("window.scrollBy(0, window.innerHeight)")
            except Exception:
                try:
                    page.mouse.wheel(0, 800)
                except Exception:
                    pass
            try:
                page.wait_for_timeout(wait_ms)
            except Exception:
                time.sleep(wait_ms / 1000.0)

    def _collect_from_links(
        self, page: Page, kind: str, label: str, source_url: str
    ) -> list[dict]:
        """Build candidate dicts from the links currently on the page.

        When a profile URL is already seen, a later anchor with a
        non-empty name UPDATES the stored (blank) name — the first
        anchor for a profile is often its picture link, whose text is
        empty, so keeping the first anchor kept every name blank.

        Profile candidates also carry ``comment_text`` (the comment
        that surfaced the person, "" otherwise) and ``found_via``
        ("comment" for group/page comment sources, "search" otherwise;
        group_members sets "member" itself). Group/page results carry
        ``member_count`` (int or None — None when the page does not
        expose a count; never blocks the run).
        """
        seen: dict[str, int] = {}
        out: list[dict] = []
        for anchor in self._anchors(page):
            try:
                href = anchor.get_attribute("href") or ""
                text = _clean_text(anchor.inner_text() or "", 120)
            except Exception:
                continue
            if not href:
                continue
            if kind == "profiles":
                url = self._profile_url(href)
                if not url:
                    continue
                found_via = _found_via_for_label(label)
                comment_text = ""
                if found_via == "comment":
                    comment_text = _comment_text_for(page, anchor)
                if url in seen:
                    stored = out[seen[url]]
                    if not stored.get("name") and text:
                        stored["name"] = text
                    if not stored.get("comment_text") and comment_text:
                        stored["comment_text"] = comment_text
                    continue
                seen[url] = len(out)
                out.append(
                    {
                        "profile_url": url,
                        "name": text or "",
                        "source": label,
                        "source_url": source_url,
                        "source_detail": label,
                        "comment_text": comment_text,
                        "found_via": found_via,
                    }
                )
            elif kind == "groups":
                url = self._group_url(href)
                if not url:
                    continue
                if url in seen:
                    stored = out[seen[url]]
                    if not stored.get("name") and text:
                        stored["name"] = text
                    if stored.get("member_count") is None:
                        count = self._member_count_for(
                            page, anchor, text or stored.get("name") or ""
                        )
                        if count is not None:
                            stored["member_count"] = count
                    continue
                seen[url] = len(out)
                out.append(
                    {
                        "url": url,
                        "name": text or "",
                        "member_count": self._member_count_for(page, anchor, text),
                    }
                )
            elif kind == "pages":
                url = self._profile_url(href)
                if not url:
                    continue
                if url in seen:
                    stored = out[seen[url]]
                    if not stored.get("name") and text:
                        stored["name"] = text
                    if stored.get("member_count") is None:
                        count = self._member_count_for(
                            page, anchor, text or stored.get("name") or ""
                        )
                        if count is not None:
                            stored["member_count"] = count
                    continue
                seen[url] = len(out)
                out.append(
                    {
                        "url": url,
                        "name": text or "",
                        "member_count": self._member_count_for(page, anchor, text),
                    }
                )
            elif kind == "posts":
                url = self._post_url(href)
                if not url:
                    continue
                if url in seen:
                    continue
                seen[url] = len(out)
                out.append({"url": url})
        return out

    def _search_via_ui(
        self,
        page: Page,
        keyword: str,
        tab: str,
        ctx: dict | None,
        kind: str = "profiles",
    ) -> list[dict]:
        """Search using Facebook's own search box, then collect results.

        Search page -> search box -> type keyword -> Enter -> click
        the tab (People/Posts/Pages/Groups) -> collect from the
        results page. Used when a direct search URL yields 0 links.
        """
        if _should_stop(ctx):
            return []
        label = f"ui_search:{tab}:{keyword}"
        try:
            # Never load the home page here: home hangs in this
            # Chromium (see verify_session), so a home load can
            # stall the whole fallback. The search results page
            # itself carries the same search box — load it and
            # type the keyword there instead. (Only groups/pages
            # call this fallback; anything else loads the groups
            # search — the box + tab click still do the real work.)
            kind_url = kind if kind in ("groups", "pages") else "groups"
            if not self._load(
                page, self.search_url(keyword, kind_url), ctx, "ui_search"
            ):
                return []
            box = None
            for selector in (
                'input[placeholder*="Search Facebook"]',
                'input[aria-label="Search Facebook"]',
                'input[type="search"]',
                'input[placeholder*="Search"]',
            ):
                try:
                    loc = page.locator(selector).first
                    if loc.count() > 0 and loc.is_visible():
                        box = loc
                        break
                except Exception:
                    continue
            if box is None:
                _note(
                    ctx,
                    f"search box not found for '{keyword}': "
                    f"{self._page_state(page)}",
                )
                return []
            box.click()
            box.type(keyword, delay=60)
            box.press("Enter")
            try:
                page.wait_for_timeout(3000)
            except Exception:
                time.sleep(3)
            # Click the results tab (People / Posts / Pages / Groups).
            clicked = False
            for selector in (
                f'a[role="link"]:has-text("{tab}")',
                f'[role="tab"]:has-text("{tab}")',
                f'text="{tab}"',
            ):
                try:
                    loc = page.locator(selector).first
                    if loc.count() > 0:
                        loc.click(timeout=5000)
                        clicked = True
                        break
                except Exception:
                    continue
            if not clicked:
                _note(
                    ctx,
                    f"search tab '{tab}' not clickable for "
                    f"'{keyword}': {self._page_state(page)}",
                )
            try:
                page.wait_for_timeout(3000)
            except Exception:
                time.sleep(3)
            # Results render after the tab click — wait for real content
            # instead of assuming the fixed sleep was enough.
            self._wait_ready(page, ctx)
            if self.check_session(page, ctx) != "ok":
                _note(ctx, f"session not ok on {label}: " f"{self._page_state(page)}")
                return []
            self._scroll_and_collect(page, ctx)
            if kind == "profiles":
                candidates = self._collect_from_links(page, "profiles", label, page.url)
            elif kind == "groups":
                candidates = self._collect_from_links(page, "groups", label, page.url)
            elif kind == "pages":
                candidates = self._collect_from_links(page, "pages", label, page.url)
            else:
                candidates = self._collect_from_links(page, "posts", label, page.url)
            if not candidates:
                state = self._page_state(page)
                _note(ctx, f"0 results via search box ({label}): {state}")
                _activity(
                    ctx,
                    "browse",
                    f"Search-box fallback empty for '{keyword}' — {state}",
                )
                self._check_block(page, ctx)
            return candidates
        except Exception as exc:  # noqa: BLE001 - never raise on one bad page
            _note(ctx, f"search-box fallback failed ('{keyword}'): {exc}")
            return []

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------
    def search_groups(self, page: Page, keyword: str, ctx: dict | None) -> list[dict]:
        """Search groups -> [{url, name, member_count}]."""
        if _should_stop(ctx):
            return []
        url = self.search_url(keyword, "groups")
        try:
            if not self._load(page, url, ctx, "group_search"):
                return []
            self._scroll_and_collect(page, ctx)
            results = self._collect_from_links(page, "groups", "group_search", url)
            if not results:
                _note(ctx, f"0 groups for '{keyword}': {self._page_state(page)}")
                results = self._search_via_ui(
                    page, keyword, "Groups", ctx, kind="groups"
                )
            return results
        except Exception as exc:  # noqa: BLE001
            _note(ctx, f"group search failed ('{keyword}'): {exc}")
            return []

    def search_pages(self, page: Page, keyword: str, ctx: dict | None) -> list[dict]:
        """Search pages -> [{url, name, member_count}]."""
        if _should_stop(ctx):
            return []
        url = self.search_url(keyword, "pages")
        try:
            if not self._load(page, url, ctx, "page_search"):
                return []
            self._scroll_and_collect(page, ctx)
            results = self._collect_from_links(page, "pages", "page_search", url)
            if not results:
                _note(ctx, f"0 pages for '{keyword}': {self._page_state(page)}")
                results = self._search_via_ui(page, keyword, "Pages", ctx, kind="pages")
            return results
        except Exception as exc:  # noqa: BLE001
            _note(ctx, f"page search failed ('{keyword}'): {exc}")
            return []

    # ------------------------------------------------------------------
    # Groups
    # ------------------------------------------------------------------
    def join_group(self, page: Page, group_url: str, ctx: dict | None) -> bool:
        """Join a group. Returns True only when membership is confirmed."""
        if _should_stop(ctx):
            return False
        try:
            if not self._load(page, group_url, ctx, "join_group"):
                return False
            if self._check_block(page, ctx):
                return False
            clicked = False
            for selector in (
                'button:has-text("Join group")',
                'div[role="button"]:has-text("Join group")',
                'a:has-text("Join group")',
            ):
                try:
                    loc = page.locator(selector).first
                    if loc.count() > 0 and loc.is_visible():
                        loc.click(timeout=5000)
                        clicked = True
                        break
                except Exception:
                    continue
            if not clicked:
                # Already a member, or no join button on this page.
                try:
                    body = page.inner_text("body")[:4000]
                    if re.search(r"\b(Joined|Member|Leave group)\b", body):
                        return True
                except Exception:
                    pass
                _note(ctx, f"no Join button on {group_url}: {self._page_state(page)}")
                return False
            try:
                page.wait_for_timeout(3000)
            except Exception:
                time.sleep(3)
            try:
                body = page.inner_text("body")[:4000]
                if re.search(r"\b(Joined|Member|Request sent|Pending)\b", body):
                    return True
            except Exception:
                pass
            return clicked
        except Exception as exc:  # noqa: BLE001
            _note(ctx, f"join group failed ({group_url}): {exc}")
            return False

    def leave_group(self, page: Page, group_url: str, ctx: dict | None) -> bool:
        """Leave a group. Returns True ONLY when the page proves the
        user is no longer a member (a "Join group" button is shown).

        Steps: click "Joined" to open the menu → click "Leave group"
        in the menu → click "Leave group" in the confirmation dialog.
        Uses broad text selectors (Facebook's menu roles vary), waits
        for each step to appear, and verifies at the end. Returns
        False when the leave did not happen — the caller must NOT
        treat that as "already left". Never raises.
        """
        if _should_stop(ctx):
            return False
        try:
            if not self._load(page, group_url, ctx, "leave_group"):
                _note(ctx, f"leave group: page did not load ({group_url})")
                return False
            if self._check_block(page, ctx):
                return False
            # Already not a member?
            if self._shows_join_button(page):
                return True
            # Open the Joined menu.
            opened = self._click_first_visible(
                page,
                (
                    'button:has-text("Joined")',
                    'div[role="button"]:has-text("Joined")',
                    'text="Joined"',
                ),
            )
            if not opened:
                _note(ctx, f"leave group: no Joined button ({group_url})")
                return False
            # Wait for the menu's "Leave group" item to be VISIBLE
            # (up to 5s). The text alone is not proof — React can
            # leave it in the DOM while the menu is half-rendered
            # and not clickable yet.
            if not self._wait_for_visible(
                page,
                (
                    'div[role="menuitem"]:has-text("Leave group")',
                    '[role="menuitem"]:has-text("Leave group")',
                    'span:has-text("Leave group")',
                    'text="Leave group"',
                ),
                5000,
            ):
                _note(ctx, f"leave group: menu did not open ({group_url})")
                return False
            clicked = self._click_first_visible(
                page,
                (
                    'div[role="menuitem"]:has-text("Leave group")',
                    '[role="menuitem"]:has-text("Leave group")',
                    'text="Leave group"',
                    'span:has-text("Leave group")',
                ),
            )
            if not clicked:
                _note(ctx, f"leave group: no Leave item ({group_url})")
                return False
            # Confirm the dialog: poll up to 5s for the confirm button.
            # Facebook's dialog confirm is often a div[role="button"],
            # not a real <button> — button:has-text alone misses it
            # (cross-check: div[aria-label='Leave group'][role='button']).
            # The click result is checked: a missed confirm must report
            # "no confirm button", never silently become "still Joined".
            confirmed = False
            for _ in range(10):
                if self._click_first_visible(
                    page,
                    (
                        'button:has-text("Leave group")',
                        'div[role="button"]:has-text("Leave group")',
                        'div[aria-label="Leave group"][role="button"]',
                        'button:has-text("Leave")',
                    ),
                ):
                    confirmed = True
                    break
                try:
                    page.wait_for_timeout(500)
                except Exception:
                    time.sleep(0.5)
            if not confirmed:
                _note(ctx, f"leave group: no confirm button ({group_url})")
                return False
            try:
                page.wait_for_timeout(3000)
            except Exception:
                time.sleep(3)
            # Verify by RELOADING the page: after leaving, Facebook
            # does not always repaint the header at once, so reading
            # the same (stale) DOM can wrongly report "still Joined"
            # even when the leave actually happened. Facebook can
            # also take a few seconds to process the leave, so retry
            # the verify a few times — a single too-early check
            # wrongly reported "Could not leave" for a leave that
            # completed moments later.
            for _attempt in range(3):
                loaded = self._load(page, group_url, ctx, "leave_group_verify")
                if loaded and self._shows_join_button(page):
                    return True
                if not loaded:
                    _note(
                        ctx,
                        f"leave group: verify reload failed, "
                        f"retrying ({group_url})",
                    )
                try:
                    page.wait_for_timeout(5000)
                except Exception:
                    time.sleep(5)
            try:
                _snippet = _clean_text(page.inner_text("body") or "", 200)
            except Exception:
                _snippet = ""
            _note(
                ctx,
                f"leave group: still Joined after confirm "
                f"({group_url}) :: body='{_snippet}'",
            )
            return False
        except Exception as exc:  # noqa: BLE001
            _note(ctx, f"leave group failed ({group_url}): {exc}")
            return False

    def _shows_join_button(self, page: Page) -> bool:
        """True when the page shows a "Join group" button (not a member).

        Case-insensitive: Facebook's casing varies, and a missed
        match here wrongly reports a successful leave as failed.
        """
        try:
            body = page.inner_text("body") or ""
            return bool(re.search(r"\bJoin group\b", body, re.I))
        except Exception:
            return False

    def follow_page(self, page: Page, page_url: str, ctx: dict | None) -> bool:
        """Follow a page. True when following afterwards. Never raises."""
        if _should_stop(ctx):
            return False
        try:
            if not self._load(page, page_url, ctx, "follow_page"):
                return False
            if self._check_block(page, ctx):
                return False
            try:
                body = page.inner_text("body")[:4000]
                if re.search(r"\bFollowing\b", body):
                    return True
            except Exception:
                pass
            clicked = self._click_first_visible(
                page,
                (
                    'div[role="button"][aria-label="Follow"]',
                    'button:has-text("Follow")',
                    'div[role="button"]:has-text("Follow")',
                ),
            )
            if not clicked:
                return False
            try:
                page.wait_for_timeout(2000)
            except Exception:
                time.sleep(2)
            try:
                body = page.inner_text("body")[:4000]
                return bool(re.search(r"\bFollowing\b", body))
            except Exception:
                return False
        except Exception as exc:  # noqa: BLE001
            _note(ctx, f"follow page failed ({page_url}): {exc}")
            return False

    # ---- Round 2: join / follow with join-question handling -----------
    _QUESTION_JS = r"""() => {
      const dlg = document.querySelector('div[role="dialog"]');
      if (!dlg) return {questions: [], boxes: 0};
      const boxes = dlg.querySelectorAll('textarea, input[type="text"], div[contenteditable="true"]');
      const txt = (dlg.innerText || '');
      const lines = txt.split('\n').map(s => s.trim()).filter(s => s.length > 3 && s.length < 300);
      const qs = lines.filter(l => /\?$/.test(l) || /^(please|why|what|how|do you|are you|tell us)/i.test(l));
      return {questions: qs.slice(0, 8), boxes: boxes.length};
    }"""

    _BUTTONS_JS = r"""() => {
      const out = [];
      for (const el of document.querySelectorAll('[role="button"], button, a[role="button"]')) {
        const r = el.getBoundingClientRect();
        if (!r.width || !r.height || r.top < 0 || r.top > 650) continue;
        const t = ((el.innerText || '') || (el.getAttribute('aria-label') || '')).trim().replace(/\s+/g, ' ');
        if (t && t.length < 40) out.push(t);
      }
      return out.slice(0, 60);
    }"""

    def read_membership(self, page, kind: str = "group") -> str:
        """The REAL status shown on the open group / page: joined | requested |
        not-joined | following, or '' when it cannot tell (Round 3, Part B)."""
        import join_flow

        try:
            texts = page.evaluate(self._BUTTONS_JS) or []
        except Exception:
            texts = []
        return join_flow.classify_membership(texts, kind)

    def _group_membership(self, page) -> str:
        """joined | requested | none, read from the group page."""
        m = self.read_membership(page, "group")
        if m == "requested":
            return "requested"
        if m == "joined":
            return "joined"
        if m == "not-joined":
            return "none"
        try:
            body = page.inner_text("body")[:6000]
        except Exception:
            return "none"
        if re.search(r"\b(Cancel request|Request sent|Pending)\b", body):
            return "requested"
        if re.search(r"\b(Joined|Leave group|Invite)\b", body) and not re.search(r"\bJoin group\b", body):
            return "joined"
        return "none"

    def check_join_state(self, page, url: str, kind: str, ctx) -> dict:
        """Look again at a group/page: joined / following / requested."""
        try:
            if not self._load(page, url, ctx, "check_join"):
                return {"state": "", "detail": "page did not load"}
            real = self.read_membership(page, kind)
            if real:
                return {"state": real}
            if kind == "page":
                body = page.inner_text("body")[:4000]
                return {"state": "following" if re.search(r"\bFollowing\b", body) else "not-joined"}
            m = self._group_membership(page)
            return {"state": {"joined": "joined", "requested": "requested"}.get(m, "not-joined")}
        except Exception as exc:  # noqa: BLE001
            return {"state": "", "detail": str(exc)}

    def join_source(self, page, url: str, kind: str, answers: list, ctx) -> dict:
        """Join a group / follow a page. Returns {state, questions?, detail?}.
        Join questions are NEVER answered by the agent: without the owner's
        typed answers it closes the dialog and reports state 'questions'."""
        if _should_stop(ctx):
            return {"state": "not-joined", "detail": "stopped"}
        try:
            if kind == "page":
                ok = self.follow_page(page, url, ctx)
                return {"state": "following" if ok else "not-joined", "detail": "" if ok else "Follow button not found"}
            if not self._load(page, url, ctx, "join_source"):
                return {"state": "not-joined", "detail": "page did not load"}
            if self._check_block(page, ctx):
                return {"state": "not-joined", "detail": "blocked"}
            first = self._group_membership(page)
            if first != "none":
                return {"state": "joined" if first == "joined" else "requested"}
            _pace(ctx)
            if not self._click_first_visible(page, (
                'div[role="button"]:has-text("Join group")',
                'button:has-text("Join group")',
                'a:has-text("Join group")',
                'div[role="button"]:has-text("Join")',
            )):
                return {"state": "not-joined", "detail": "no Join button"}
            try:
                page.wait_for_timeout(3000)
            except Exception:
                time.sleep(3)
            info = {}
            try:
                info = page.evaluate(self._QUESTION_JS) or {}
            except Exception:
                info = {}
            qs = info.get("questions") or []
            if info.get("boxes"):
                if not answers:
                    # Owner has to answer: close the dialog, do not submit.
                    try:
                        page.keyboard.press("Escape")
                    except Exception:
                        pass
                    return {"state": "questions", "questions": qs or ["(this group asks join questions)"]}
                try:
                    boxes = page.locator(
                        'div[role="dialog"] textarea, div[role="dialog"] input[type="text"], '
                        'div[role="dialog"] div[contenteditable="true"]'
                    )
                    for i in range(min(boxes.count(), len(answers))):
                        boxes.nth(i).click()
                        self._human_type(page, answers[i])
                    self._click_first_visible(page, (
                        'div[role="dialog"] div[role="button"]:has-text("Submit")',
                        'div[role="dialog"] button:has-text("Submit")',
                        'div[role="dialog"] div[role="button"]:has-text("Join")',
                    ))
                    page.wait_for_timeout(3000)
                except Exception as exc:  # noqa: BLE001
                    return {"state": "questions", "questions": qs, "detail": str(exc)}
            after = self._group_membership(page)
            return {"state": "joined" if after == "joined" else "requested"}
        except Exception as exc:  # noqa: BLE001
            _note(ctx, f"join source failed ({url}): {exc}")
            return {"state": "not-joined", "detail": str(exc)}

    def unfollow_page(self, page: Page, page_url: str, ctx: dict | None) -> bool:
        """Unfollow a page. Returns True when no longer following.

        Clicks "Following" (opens the menu) then "Unfollow". Returns
        True also when the page already shows "Follow" (not
        following). Never raises.
        """
        if _should_stop(ctx):
            return False
        try:
            if not self._load(page, page_url, ctx, "unfollow_page"):
                return False
            if self._check_block(page, ctx):
                return False
            try:
                body = page.inner_text("body")[:4000]
                if re.search(r"\bFollow\b", body) and not re.search(
                    r"\bFollowing\b", body
                ):
                    return True  # already not following
            except Exception:
                pass
            opened = self._click_first_visible(
                page,
                (
                    'button:has-text("Following")',
                    'div[role="button"]:has-text("Following")',
                ),
            )
            if opened:
                try:
                    page.wait_for_timeout(1500)
                except Exception:
                    time.sleep(1.5)
                clicked = self._click_first_visible(
                    page,
                    (
                        'div[role="menuitem"]:has-text("Unfollow")',
                        'span:has-text("Unfollow")',
                        'button:has-text("Unfollow")',
                    ),
                )
                if clicked:
                    try:
                        page.wait_for_timeout(2000)
                    except Exception:
                        time.sleep(2)
                    return True
            try:
                body = page.inner_text("body")[:4000]
                if re.search(r"\bFollow\b", body) and not re.search(
                    r"\bFollowing\b", body
                ):
                    return True
            except Exception:
                pass
            return False
        except Exception as exc:  # noqa: BLE001
            _note(ctx, f"unfollow page failed ({page_url}): {exc}")
            return False

    def read_source_member_count(
        self, page: Page, url: str, name: str, ctx: dict | None
    ) -> int | None:
        """Best-effort member/follower count for one recorded source.

        Loads the source's own page (group or page) and parses the
        count from the body text — first a window right after the
        source name, then a scan of the whole body for the first
        "N members/followers" pattern. Facebook loads the count
        lazily, so the body is re-read for up to ~10s until a
        "member"/"follower" word appears. When no count is found,
        a short diagnostic snippet of the body is noted (so the real
        format can be seen and the parser fixed with real data).
        Returns None when the page does not load, the session is
        dead, or no count is exposed. Never raises; never returns 0
        for a missing count.
        """
        try:
            if not self._load(page, url, ctx, "source"):
                _note(ctx, f"count: page did not load ({url})")
                return None
            body = ""
            for _attempt in range(10):
                body = page.inner_text("body") or ""
                if body and ("member" in body.lower() or "follower" in body.lower()):
                    break
                try:
                    page.wait_for_timeout(1000)
                except Exception:
                    time.sleep(1)
            if not body:
                _note(ctx, f"count: empty body ({url})")
                return None
            if name:
                idx = body.lower().find(name.lower())
                if idx >= 0:
                    count = _parse_member_count(body[idx : idx + len(name) + 200])
                    if count is not None:
                        return count
            count = _parse_member_count(body)
            if count is None:
                # Diagnostic only: show what the page actually has
                # around the group name, so the parser can be fixed
                # with the real format instead of a guess.
                snippet = ""
                if name:
                    idx = body.lower().find(name.lower())
                    if idx >= 0:
                        snippet = body[idx : idx + 300]
                if not snippet:
                    snippet = body[:300]
                snippet = re.sub(r"\s+", " ", snippet).strip()
                _note(ctx, f"count: no count found ({url}) :: {snippet}")
            return count
        except Exception:
            return None

    def _feed_loading(self, page: Page) -> bool:
        """True while "Loading..." placeholders remain in the feed.
        Never raises — unknown means not loading."""
        try:
            got = page.evaluate(_FEED_LOADING_JS) or {}
        except Exception:
            return False
        return bool(isinstance(got, dict) and got.get("loading"))

    def check_comments_activity(
        self, page: Page, url: str, ctx: dict | None, min_comments: int | None = None
    ) -> dict:
        """Quick activity check for a group/page BEFORE joining it.

        The finder's job is to bring back sources our data can come
        from — and our data comes purely from comments. A group with
        6,000 members but no comments on any post is useless to us,
        so this samples the recent feed and counts posts + comments.
        Loads the feed, waits for posts to render, then scrolls
        PATIENTLY before deciding: the feed loads only ~1 post on
        arrival and the 2nd after one scroll, with "Loading..."
        placeholders — a count from the first screen undercounts
        and good groups get skipped. So it scrolls one screen per
        round (~1.5 s), re-counts after each, and stops when the
        gate is already passed (when min_comments is known), when
        5 straight rounds add no new posts or comments and no
        placeholders remain, or at the 8-round cap. Returns
        {"posts": n, "comments": n}. Never raises — returns zeros
        when the feed never loads.
        """
        result: dict = {"posts": 0, "comments": 0, "active": None}
        state = {"active": None}
        if _should_stop(ctx):
            return result
        try:
            if not self._load(page, url, ctx, "activity_check"):
                return result
        except Exception:
            return result
        articles = self._wait_for_articles(page, ctx, timeout_s=20.0)
        if articles == 0:
            _note(
                ctx,
                f"feed never rendered articles for {url} — "
                f"gate skipped (0 comments)",
            )
            return result

        def _count_once() -> tuple[int, int, dict]:
            # Count straight from the Comment buttons' aria-labels
            # ("Comment on X's post, 223 comments"). In the group
            # feed the posts are NOT div[role="article"] (those are
            # the comments themselves), so article iteration finds no
            # posts at all — the button count IS the post count.
            try:
                got = page.evaluate(_GATE_COUNT_JS) or {}
            except Exception:
                got = {}
            if not isinstance(got, dict):
                got = {}
            try:
                n_posts = int(got.get("posts") or 0)
            except (TypeError, ValueError):
                n_posts = 0
            try:
                n_comments = int(got.get("comments") or 0)
            except (TypeError, ValueError):
                n_comments = 0
            state["active"] = got.get("active")
            const_via = {"button aria-label": n_posts} if n_posts else {}
            return n_posts, n_comments, const_via

        n_posts, n_comments, all_via = _count_once()
        # Patient scroll — see the docstring. A single scroll is
        # not enough: the first post does not even fully reveal
        # before the feed loads the next one.
        no_new = 0
        for _ in range(8):
            if _should_stop(ctx):
                break
            if min_comments is not None and n_comments >= min_comments and n_posts >= 5:
                break
            if no_new >= 5 and not self._feed_loading(page):
                break
            try:
                self._scroll_and_collect(page, ctx, rounds=1, wait_ms=1500)
            except Exception:
                break
            prev_posts, prev_comments = n_posts, n_comments
            n_posts, n_comments, all_via = _count_once()
            if n_posts > prev_posts or n_comments > prev_comments:
                no_new = 0
            else:
                no_new += 1
        result["posts"] = n_posts
        result["comments"] = n_comments
        result["active"] = state["active"]
        # Diagnostic: did the count parsing even see aria-labels?
        # (The accessible name may be computed, not an attribute.)
        try:
            diag = page.evaluate(_DIAG_ARIA_JS) or {}
        except Exception:
            diag = {}
        if not isinstance(diag, dict):
            diag = {}
        result["diag"] = {
            "aria_labels": int(diag.get("total") or 0),
            "comment_labels": int(diag.get("matched") or 0),
            "comment_btns": int(diag.get("btns") or 0),
            "btn_with_number": int(diag.get("btnNums") or 0),
            "via": dict(all_via),
            "samples": list(diag.get("samples") or [])[:3],
            "parent_btns": list(diag.get("parentBtns") or [])[:8],
        }
        return result
