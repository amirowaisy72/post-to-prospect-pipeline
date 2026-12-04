"""Optional lead source: the owner's own Google Sheet.

The sheet is reached through a small script that the owner adds to THEIR sheet
(Extensions > Apps Script) and publishes as a web app. No Google password or
API key is given to LeadHunter, and nothing here touches Facebook or the
browser. A random key (kept on this PC) protects the web app.
"""

from __future__ import annotations

import json
import secrets

import httpx

import db

CONFIG_KEY = "sheet"
FIELDS = ("friend", "chat", "push")

_SCRIPT = r"""// LeadHunter <-> this sheet. Paste everything into Extensions > Apps Script.
const KEY = "__KEY__";
const COLUMNS = {date: "date", name: "name", profile: "profile link", city: "city", occupation: "occupation",
  age: "age", mobile: "mobile", comment: "comment", postLink: "post link", why: "why",
  firstMessage: "suggestion", friend: "friend request", chat: "chat start", push: "push"};

function doPost(e) {
  try {
    const req = JSON.parse(e.postData.contents);
    if (req.key !== KEY) return reply({error: "The key does not match. Copy the script from LeadHunter again."});
    const book = SpreadsheetApp.getActiveSpreadsheet();
    const sheet = req.tab ? book.getSheetByName(req.tab) : defaultTab(book);
    if (!sheet) return reply({error: "Tab not found: " + req.tab});
    const head = findHeader(sheet);
    if (!head) return reply({error: "No header row with 'Profile Link' on tab " + sheet.getName()});
    const last = sheet.getLastRow();
    const count = last - head.row;
    const values = count > 0 ? sheet.getRange(head.row + 1, 1, count, sheet.getLastColumn()).getDisplayValues() : [];
    const cell = (r, f) => head.col[f] === undefined ? "" : String(values[r][head.col[f]]).trim();
    if (req.action === "list") {
      const rows = [];
      for (let r = 0; r < values.length; r++) {
        if (!cell(r, "profile")) continue;
        const row = {row: head.row + 1 + r};
        for (const f in COLUMNS) row[f] = cell(r, f);
        rows.push(row);
      }
      const options = {};
      for (const f of ["friend", "chat", "push"]) options[f] = dropdown(sheet, head, f);
      return reply({tab: sheet.getName(), tabs: book.getSheets().map(s => s.getName()), rows: rows, options: options});
    }
    if (req.action === "update") {
      if (head.col[req.field] === undefined) return reply({error: "Column not found for " + req.field});
      const want = norm(req.profile);
      for (let r = 0; r < values.length; r++) {
        if (norm(cell(r, "profile")) !== want) continue;
        const options = dropdown(sheet, head, req.field);
        let value = String(req.value);
        if (options.length) {
          const hit = options.filter(o => o.toLowerCase() === value.toLowerCase())[0];
          if (!hit) return reply({error: "'" + value + "' is not in the dropdown. Choices: " + options.join(", ")});
          value = hit;
        }
        sheet.getRange(head.row + 1 + r, head.col[req.field] + 1).setValue(value);
        return reply({ok: true, row: head.row + 1 + r, value: value});
      }
      return reply({error: "This person was not found on tab " + sheet.getName()});
    }
    return reply({error: "Unknown action"});
  } catch (err) {
    return reply({error: String(err)});
  }
}

function reply(o) { return ContentService.createTextOutput(JSON.stringify(o)).setMimeType(ContentService.MimeType.JSON); }
function norm(u) { return String(u || "").trim().toLowerCase().replace(/\/+$/, ""); }

function findHeader(sheet) {
  const n = Math.min(sheet.getLastRow(), 30);
  if (!n) return null;
  const top = sheet.getRange(1, 1, n, sheet.getLastColumn()).getDisplayValues();
  for (let r = 0; r < top.length; r++) {
    const names = top[r].map(v => String(v).toLowerCase().trim());
    if (!names.some(v => v.indexOf("profile link") === 0)) continue;
    const col = {};
    for (const f in COLUMNS) {
      const i = names.findIndex(v => v.indexOf(COLUMNS[f]) === 0);
      if (i >= 0) col[f] = i;
    }
    return {row: r + 1, col: col};
  }
  return null;
}

// This month's tab ("November 2026"), otherwise the last tab that has the header.
function defaultTab(book) {
  const now = Utilities.formatDate(new Date(), book.getSpreadsheetTimeZone(), "MMMM yyyy");
  const mine = book.getSheetByName(now);
  if (mine) return mine;
  const all = book.getSheets();
  for (let i = all.length - 1; i >= 0; i--) if (findHeader(all[i])) return all[i];
  return null;
}

function dropdown(sheet, head, field) {
  if (head.col[field] === undefined) return [];
  const rule = sheet.getRange(head.row + 1, head.col[field] + 1).getDataValidation();
  if (!rule) return [];
  const type = rule.getCriteriaType(), args = rule.getCriteriaValues();
  if (type === SpreadsheetApp.DataValidationCriteria.VALUE_IN_LIST) return args[0].map(String);
  if (type === SpreadsheetApp.DataValidationCriteria.VALUE_IN_RANGE)
    return args[0].getDisplayValues().map(r => String(r[0])).filter(String);
  return [];
}
"""


class SheetError(Exception):
    pass


def get_config() -> dict:
    try:
        raw = json.loads(db.get_setting(CONFIG_KEY, "") or "{}")
    except ValueError:
        raw = {}
    cfg = {"url": str(raw.get("url") or "").strip(), "key": str(raw.get("key") or "")}
    if not cfg["key"]:
        cfg["key"] = secrets.token_urlsafe(24)
        db.set_setting(CONFIG_KEY, json.dumps(cfg))
    return cfg


def public_config() -> dict:
    c = get_config()
    return {"url": c["url"], "script": _SCRIPT.replace("__KEY__", c["key"])}


def save_config(url: str) -> None:
    url = (url or "").strip()
    if url and not (url.startswith("https://script.google.com/") and url.split("?")[0].endswith("/exec")):
        raise SheetError("Paste the web app link: it starts with https://script.google.com/ and ends with /exec")
    c = get_config()
    db.set_setting(CONFIG_KEY, json.dumps({"url": url, "key": c["key"]}))


def _post(url: str, body: dict):
    return httpx.post(url, json=body, follow_redirects=True, timeout=60)


def call(action: str, **data) -> dict:
    c = get_config()
    if not c["url"]:
        raise SheetError("The Google Sheet is not connected yet (Configurations > Google Sheet).")
    try:
        res = _post(c["url"], {"key": c["key"], "action": action, **data})
        out = res.json()
    except ValueError:
        raise SheetError("The sheet did not answer. In Apps Script deploy it as a Web app with access: Anyone.")
    except httpx.HTTPError:
        raise SheetError("Google could not be reached. Check the internet connection.")
    if not isinstance(out, dict) or out.get("error"):
        raise SheetError(str((out or {}).get("error") if isinstance(out, dict) else out)[:300])
    return out


def rows(tab: str = "") -> dict:
    return call("list", tab=tab)


def update(tab: str, profile: str, field: str, value: str) -> dict:
    if field not in FIELDS or not profile or not value:
        raise SheetError("Nothing to write.")
    return call("update", tab=tab, profile=profile, field=field, value=value)
