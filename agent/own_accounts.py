"""Is a "client" actually one of OUR OWN Facebook accounts?

Live fault 13 Dec 2026 (1.8.40 test): the client "Priya Sharma" was the owner's own account BT 2. When
BT 1 hit a security check, the cross-account fallback chose the next account - BT 2 - which then tried
to Messenger-message ITSELF. Rule: an account never contacts itself (message, comment, friend request);
the fallback skips it and uses the next account.

Matching is by the account's Facebook display name (agent accounts table) against the client's name,
compared case/space-insensitively. A name is not an ID, so a match only ever BLOCKS contact from that one
account - it never deletes or changes the client.
"""

from __future__ import annotations

import json
import re

import db

OWN_PROFILE_REASON = "own profile: this client is this account's own Facebook profile"


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


_SETTING = "accountNames"


def save_names(accounts: list[dict]) -> int:
    """The app tells the agent each account's names ([{id, name, facebookName}]): the agent's own accounts
    table is never filled, so this is where the agent learns who its accounts are."""
    table: dict[str, list[str]] = {}
    labels: dict[str, str] = {}
    for a in accounts or []:
        aid = str((a or {}).get("id") or "").strip()
        if not aid:
            continue
        names = [str(a.get("facebookName") or "").strip(), str(a.get("name") or "").strip()]
        table[aid] = [n for n in names if n]
        if names[1]:
            labels[aid] = names[1]
    db.set_setting(_SETTING, json.dumps(table))
    db.set_setting("accountLabels", json.dumps(labels))
    return len(table)


def account_names(account_id: str) -> set[str]:
    """The display names this account is known by (Facebook name, app name)."""
    names: set[str] = set()
    try:
        table = json.loads(db.get_setting(_SETTING, "") or "{}")
        for n in table.get((account_id or "").strip(), []):
            names.add(_norm(n))
    except Exception:  # noqa: BLE001
        pass
    try:
        with db._connect() as conn:
            row = conn.execute("SELECT name, facebook_name FROM accounts WHERE id=?",
                               ((account_id or "").strip(),)).fetchone()
        if row:
            names.add(_norm(row["facebook_name"]))
            names.add(_norm(row["name"]))
    except Exception:  # noqa: BLE001
        pass
    names.discard("")
    return names


def is_same(client_name: str, account_id: str) -> bool:
    """True when the client's name is this account's own name."""
    want = _norm(client_name)
    return bool(want) and want in account_names(account_id)


def label(account_id: str) -> str:
    """The account's plain number/name for the owner ("BT 2"), never the internal id ("acc-45a97009")."""
    aid = (account_id or "").strip()
    if not aid:
        return "?"
    try:
        found = json.loads(db.get_setting("accountLabels", "") or "{}").get(aid)
        if found:
            return str(found)
    except Exception:  # noqa: BLE001
        pass
    return aid
