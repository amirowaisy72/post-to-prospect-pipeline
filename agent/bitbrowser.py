"""BitBrowser backend for the LeadHunter chat agent.

BitBrowser is an optional second browser backend: instead of the
agent's own Chromium (one profile per account under
``agent/profiles/<account>``, see ``browser.py``), the agent can
drive Facebook accounts that live in BitBrowser profiles, through
BitBrowser's Local API + Playwright CDP. Everything else stays the
same — the same jobs, the same safety caps, the same human pacing,
the same review gates. Only WHERE the browser comes from changes.

How it works
------------
- BitBrowser runs on the OWNER'S PC (Windows), signed in, with its
  Local API on (default ``http://127.0.0.1:54345`` — the address
  BitBrowser shows in its own settings). The agent talks to that
  localhost API only; it never talks to BitBrowser's cloud.
- The agent NEVER needs BitBrowser's email/password. Sign-in to
  Facebook still happens by hand, in the BitBrowser window.
- One BitBrowser profile per Facebook account; the account ->
  profile-id mapping lives in the agent settings (``db``).
- Only ONE BitBrowser profile is open at a time (the owner's PC
  has 15.9 GB RAM; a profile is a full browser). Work for another
  account closes the current profile first and opens the next one
  — sequential, never parallel. ``browser.py`` enforces this.

Local API (verified against BitBrowser's docs, Dec 2026)
--------------------------------------------------------
- Every call is ``POST`` with a JSON body to the Local API base
  URL; every response is a JSON envelope ``{"success": bool,
  "data": ..., "msg": ...}``. No auth — the server binds to
  localhost only.
- ``POST /browser/update`` — create a profile (no ``id`` in the
  body) or update one (with ``id``). Returns ``data.id`` (a UUID).
  ``browserFingerPrint`` is required; an empty object means a
  random fingerprint. ``proxyMethod`` 2 = custom proxy,
  ``proxyType`` ``"noproxy"`` = no proxy.
- ``POST /browser/open`` — ``{"id", "queue": true}``. Returns
  ``data.ws`` — the CDP WebSocket URL (``ws://127.0.0.1:PORT/
  devtools/browser/<uuid>``) that Playwright connects to with
  ``chromium.connect_over_cdp(ws)``. An empty ``ws`` usually means
  the profile is already open: close it first, then open again.
- ``POST /browser/close`` — ``{"id"}``. Wait at least 5 s before
  reopening the same profile.
- ``POST /browser/list`` — ``{"page": 0-based, "pageSize": <=100}``
  returns ``data.list`` (each item has ``id`` and ``name``).
- ``POST /health`` — empty body means the Local API is up.
- BitBrowser 7.1.5+ can turn on "Enable Authentication Control"
  (Settings -> Browser Settings -> Local API): then every call
  must carry the token as an ``x-api-key`` header or the API
  refuses it. The token lives in the agent settings
  (``bitbrowser.apiKey``) and is sent only to this localhost API.

This module uses only the standard library (``urllib``) so the
agent gains no new dependency. Nothing here stores a credential:
profile ids are not secrets (they only name a local profile).
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable

__all__ = [
    "BACKEND_BITBROWSER",
    "BACKEND_CHROMIUM",
    "DEFAULT_API_URL",
    "MAX_OPEN_PROFILES",
    "BitBrowserClient",
    "BitBrowserError",
    "clear_profile_id",
    "get_api_key",
    "get_api_url",
    "get_backend",
    "get_client",
    "get_profiles",
    "preflight",
    "profile_id_for",
    "set_api_key",
    "set_api_url",
    "set_backend",
    "set_profile_id",
    "set_profiles",
    "sidecar_account",
]

DEFAULT_API_URL = "http://127.0.0.1:54345"

BACKEND_CHROMIUM = "chromium"
BACKEND_BITBROWSER = "bitbrowser"

# Only one BitBrowser profile is open at a time (PC RAM). The
# browser manager closes the current profile before opening
# another account's profile — sequential, never parallel.
MAX_OPEN_PROFILES = 1

# Local-API request timeout (seconds) for quick calls. Opening a
# profile is different: BitBrowser launches a whole browser and,
# with queue=true, may wait behind another profile that is opening
# at the same time (central all-accounts sourcing). The old single
# 10 s timeout made the first account fail with a timeout while the
# second one started fine, so /browser/open gets a long timeout
# plus transient retries with backoff.
_REQUEST_TIMEOUT = 10.0
_OPEN_TIMEOUT = 90.0
_OPEN_ATTEMPTS = 3
_OPEN_RETRY_DELAY = 5.0

# Settings keys (agent settings table, see db.py).
_SETTING_BACKEND = "browser.backend"
_SETTING_API_URL = "bitbrowser.apiUrl"
_SETTING_API_KEY = "bitbrowser.apiKey"
_SETTING_PROFILES = "bitbrowser.profiles"


class BitBrowserError(RuntimeError):
    """A BitBrowser Local API call failed — message is plain text
    for the owner (what happened + what to do about it).

    ``transient`` marks timeouts / unreachable-API failures that are
    worth waiting and retrying (central sourcing does exactly that
    instead of failing the account immediately)."""

    def __init__(self, message: str, transient: bool = False,
                 code: str = "", action_required: bool = False):
        super().__init__(message)
        self.transient = bool(transient)
        self.code = code
        self.action_required = bool(action_required)


ADMIN_MODE_MESSAGE = (
    "BitBrowser needs administrator mode: close BitBrowser, right-click "
    "it and choose 'Run as administrator', sign in again, then retry. "
    "LeadHunter will retry automatically in central runs."
)


def is_admin_mode_message(message: str) -> bool:
    text = (message or "").lower()
    return "administrator mode" in text or "run as administrator" in text


NETWORK_MESSAGE = (
    "BitBrowser could not reach its service (network/DNS). Check the "
    "internet connection, keep BitBrowser open and signed in, then "
    "retry — LeadHunter will also retry automatically."
)


def is_network_message(message: str) -> bool:
    text = (message or "").lower()
    return any(pattern in text for pattern in (
        "enotfound", "eai_again", "getaddrinfo", "dns",
        "network is unreachable", "connection reset",
        "connection refused", "socket hang up", "etimedout",
        "serviceapi", "bitbrowser.cn",
    ))


def agent_is_elevated() -> bool | None:
    """Windows: is THIS agent process elevated? BitBrowser's own
    elevation cannot be read through its Local API, so this is only
    diagnostic context, never proof of a mismatch."""
    if os.name != "nt":
        return None
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return None


def _not_running_hint(api_url: str) -> str:
    return (
        "BitBrowser is not answering on " + api_url + ". Is BitBrowser "
        "open and signed in on this PC, with the Local API on? "
        "(BitBrowser Settings shows the Local API address.)"
    )


class BitBrowserClient:
    """Thin client for the BitBrowser Local API.

    ``opener`` is injected for tests: a callable taking a
    ``urllib.request.Request`` (and a timeout) and returning an
    object with ``.read()`` returning the response bytes. Defaults
    to ``urllib.request.urlopen``.
    """

    def __init__(self, api_url: str = DEFAULT_API_URL,
                 opener: Callable[..., Any] | None = None,
                 timeout: float = _REQUEST_TIMEOUT,
                 api_key: str | None = None,
                 sleep=None) -> None:
        self.api_url = (api_url or DEFAULT_API_URL).rstrip("/")
        self._opener = opener or urllib.request.urlopen
        self._timeout = timeout
        # Local API token, when BitBrowser's "Enable Authentication
        # Control" is on (BitBrowser 7.1.5+): every call carries it
        # as an x-api-key header. Never logged or returned anywhere.
        self.api_key = (api_key or "").strip()
        self._sleep = sleep or time.sleep

    # ------------------------------------------------------------------
    def _post(self, path: str, payload: dict,
              timeout: float | None = None) -> Any:
        """POST one envelope call; return its ``data`` (or None for
        empty-body success, e.g. /health). Raises BitBrowserError
        with a plain message on any failure."""
        url = self.api_url + path
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["x-api-key"] = self.api_key
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            resp = self._opener(
                req, timeout=self._timeout if timeout is None else timeout)
            body = resp.read()
        except (TimeoutError, socket.timeout) as exc:
            raise BitBrowserError(
                f"BitBrowser timed out on {path} — it may still be "
                "opening a profile. Waiting and retrying usually "
                "fixes this.",
                transient=True,
            ) from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (TimeoutError, socket.timeout)) or \
                    "timed out" in str(reason).lower():
                raise BitBrowserError(
                    f"BitBrowser timed out on {path} — it may still "
                    "be opening a profile. Waiting and retrying "
                    "usually fixes this.",
                    transient=True,
                ) from exc
            raise BitBrowserError(
                _not_running_hint(self.api_url), transient=True) from exc
        except Exception as exc:  # noqa: BLE001 - plain message up
            raise BitBrowserError(
                f"Could not reach BitBrowser on {self.api_url}: {exc}",
                transient=True,
            ) from exc
        if not body:
            return None  # /health answers with an empty body on success
        try:
            envelope = json.loads(body.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - plain message up
            raise BitBrowserError(
                f"BitBrowser answered {path} with something that is not "
                f"JSON: {exc}"
            ) from exc
        if not isinstance(envelope, dict) or not envelope.get("success"):
            msg = ""
            if isinstance(envelope, dict):
                msg = str(envelope.get("msg") or "")
            if is_admin_mode_message(msg):
                raise BitBrowserError(
                    ADMIN_MODE_MESSAGE, transient=True,
                    code="bitbrowser-admin", action_required=True)
            if is_network_message(msg):
                raise BitBrowserError(
                    NETWORK_MESSAGE, transient=True,
                    code="bitbrowser-network", action_required=True)
            raise BitBrowserError(
                f"BitBrowser refused {path}"
                + (f": {msg}" if msg else
                   " (no reason given — is the profile id right?)")
            )
        return envelope.get("data")

    # ------------------------------------------------------------------
    def health(self, attempts: int = 1, timeout: float = 5.0) -> bool:
        """True when the Local API answers. Never raises — a dead
        API is a normal state (BitBrowser closed), not an error.
        ``attempts`` > 1 retries a transient miss with a short
        pause (preflight before central sourcing)."""
        for attempt in range(max(1, int(attempts))):
            try:
                self._post("/health", {}, timeout=timeout)
                return True
            except BitBrowserError:
                if attempt + 1 < max(1, int(attempts)):
                    self._sleep(2.0)
        return False

    def list_profiles(self, page: int = 0, page_size: int = 100,
                      timeout: float | None = None) -> list:
        """One page of profiles (``data.list``). ``page`` is
        0-based; ``page_size`` is at most 100."""
        data = self._post("/browser/list", {
            "page": max(0, int(page)),
            "pageSize": max(1, min(100, int(page_size))),
        }, timeout=timeout)
        if isinstance(data, dict):
            items = data.get("list") or []
        elif isinstance(data, list):
            items = data
        else:
            items = []
        return list(items)

    def list_all_profiles(self, timeout: float | None = None) -> list:
        """Every profile, paging until a short page."""
        out: list = []
        page = 0
        while True:
            batch = self.list_profiles(page=page, timeout=timeout)
            out.extend(batch)
            if len(batch) < 100:
                return out
            page += 1

    def create_profile(self, name: str, proxy_type: str = "noproxy") -> str:
        """Create a BitBrowser profile (no proxy by default) and
        return its new id (a UUID). The profile appears in
        BitBrowser's own list and can be edited there by hand."""
        name = (name or "").strip()
        if not name:
            raise ValueError("A BitBrowser profile needs a name.")
        data = self._post("/browser/update", {
            "name": name,
            "remark": "",
            "proxyMethod": 2,  # custom proxy (here: none)
            "proxyType": proxy_type,
            "browserFingerPrint": {},  # empty = random fingerprint
        })
        profile_id = ""
        if isinstance(data, dict):
            profile_id = str(data.get("id") or "").strip()
        if not profile_id:
            raise BitBrowserError(
                "BitBrowser said the profile was created but gave no id back."
            )
        return profile_id

    def open_profile(self, profile_id: str, queue: bool = True,
                     attempts: int = _OPEN_ATTEMPTS) -> str:
        """Open a profile; return its CDP WebSocket URL (``""`` when
        BitBrowser gave none — usually the profile is already open:
        close it first, then open again).

        Uses the long open timeout and retries transient timeouts
        with backoff: when several accounts start together,
        BitBrowser queues the opens and the first one can take far
        longer than a quick API call. A refusal (bad profile id,
        auth) is not retried."""
        profile_id = (profile_id or "").strip()
        if not profile_id:
            raise ValueError("A BitBrowser profile id is needed to open it.")
        last_error: BitBrowserError | None = None
        for attempt in range(max(1, int(attempts))):
            try:
                data = self._post(
                    "/browser/open",
                    {"id": profile_id, "queue": bool(queue)},
                    timeout=max(self._timeout, _OPEN_TIMEOUT),
                )
                break
            except BitBrowserError as exc:
                last_error = exc
                if not exc.transient or attempt + 1 >= max(1, int(attempts)):
                    raise
                self._sleep(_OPEN_RETRY_DELAY * (attempt + 1))
        else:  # pragma: no cover - loop always breaks or raises
            raise last_error  # type: ignore[misc]
        ws = ""
        if isinstance(data, dict):
            ws = str(data.get("ws") or "").strip()
        return ws

    def close_profile(self, profile_id: str) -> bool:
        """Close a profile. Returns True when BitBrowser confirmed
        it; False when the API is unreachable or refused (best
        effort — a profile that is already closed is not an error
        here; the caller logs it). Never raises."""
        profile_id = (profile_id or "").strip()
        if not profile_id:
            return False
        try:
            self._post("/browser/close", {"id": profile_id})
            return True
        except BitBrowserError:
            return False


# ----------------------------------------------------------------------
# Config — agent settings table (db.py). Imported lazily so this
# module stays importable without a database around.
# ----------------------------------------------------------------------
def _db():
    import db

    return db


def get_backend() -> str:
    """'chromium' (default) or 'bitbrowser'. Anything else stored
    reads back as 'chromium' — a bad value can never strand the
    agent on an unknown backend."""
    value = _db().get_setting(_SETTING_BACKEND, BACKEND_CHROMIUM)
    value = (value or "").strip().lower()
    if value == BACKEND_BITBROWSER:
        return BACKEND_BITBROWSER
    return BACKEND_CHROMIUM


def set_backend(value: str) -> None:
    """Switch the browser backend. Takes effect on the next browser
    launch — a running session is closed and rebuilt then, never
    mid-job."""
    value = (value or "").strip().lower()
    if value not in (BACKEND_CHROMIUM, BACKEND_BITBROWSER):
        raise ValueError(
            "Browser backend must be 'chromium' or 'bitbrowser', "
            f"not {value!r}."
        )
    _db().set_setting(_SETTING_BACKEND, value)


def get_api_url() -> str:
    """Local API base URL (default http://127.0.0.1:54345)."""
    return (_db().get_setting(_SETTING_API_URL, DEFAULT_API_URL)
            or DEFAULT_API_URL).strip()


def set_api_url(url: str) -> None:
    """Set the Local API base URL. Only a localhost address is
    accepted — the agent talks to the BitBrowser on this PC only,
    never to a remote browser."""
    url = (url or "").strip().rstrip("/")
    if not url.startswith(("http://127.0.0.1", "http://localhost",
                           "https://127.0.0.1", "https://localhost")):
        raise ValueError(
            "The BitBrowser API address must be a localhost address "
            f"(e.g. {DEFAULT_API_URL}), not {url!r}."
        )
    _db().set_setting(_SETTING_API_URL, url)


def get_api_key() -> str:
    """The stored Local API token ("" when none is set). The token
    itself is never logged or returned to the UI — only whether
    one is configured (see _bitbrowser_view in main.py)."""
    return (_db().get_setting(_SETTING_API_KEY, "") or "").strip()


def set_api_key(value: str | None) -> None:
    """Store the Local API token; an empty value (or None) clears
    it. Needed only when BitBrowser's "Enable Authentication
    Control" is on (BitBrowser 7.1.5+, Settings -> Browser
    Settings -> Local API)."""
    _db().set_setting(
        _SETTING_API_KEY, "" if value is None else str(value).strip())


def sidecar_account() -> str:
    """The one account this process serves when it runs as a
    sidecar (env ``LEADHUNTER_AGENT_ACCOUNT``), "" on the hub.
    Read fresh every call so tests can flip it with monkeypatch."""
    return (os.environ.get("LEADHUNTER_AGENT_ACCOUNT") or "").strip()


def get_profiles() -> dict:
    """Account -> BitBrowser profile id mapping ({} when unset).
    A bad stored value reads back as {} — never crash on it.
    In a sidecar (``LEADHUNTER_AGENT_ACCOUNT`` set) the mapping is
    scoped to that one account only: every BitBrowser open in this
    process can then only ever be the sidecar's own profile, no
    matter which code path asks."""
    raw = _db().get_setting(_SETTING_PROFILES, "") or ""
    try:
        mapping = json.loads(raw) if raw.strip() else {}
    except Exception:  # noqa: BLE001 - bad JSON reads back empty
        return {}
    if not isinstance(mapping, dict):
        return {}
    out = {}
    for account, profile_id in mapping.items():
        account = str(account or "").strip()
        profile_id = str(profile_id or "").strip()
        if account and profile_id:
            out[account] = profile_id
    own = sidecar_account()
    if own:
        return {own: out[own]} if own in out else {}
    return out


def set_profiles(mapping: dict) -> None:
    """Replace the whole account -> profile id mapping. Keys and
    values must be non-empty strings; anything else raises."""
    if not isinstance(mapping, dict):
        raise ValueError("BitBrowser profiles must be an object mapping account names to profile ids.")
    clean = {}
    for account, profile_id in mapping.items():
        account = str(account or "").strip()
        profile_id = str(profile_id or "").strip()
        if not account or not profile_id:
            raise ValueError(
                "BitBrowser profiles needs a non-empty account name and "
                "profile id for every entry."
            )
        clean[account] = profile_id
    _db().set_setting(_SETTING_PROFILES, json.dumps(clean))


def profile_id_for(account: str) -> str:
    """The BitBrowser profile id linked to an account ("" when
    none is linked)."""
    return get_profiles().get((account or "").strip(), "")


def set_profile_id(account: str, profile_id: str) -> None:
    """Link one account to a BitBrowser profile id. An empty
    profile id unlinks the account."""
    account = (account or "").strip()
    if not account:
        raise ValueError("An account name is needed to link a BitBrowser profile.")
    mapping = get_profiles()
    profile_id = (profile_id or "").strip()
    if profile_id:
        mapping[account] = profile_id
    else:
        mapping.pop(account, None)
    _db().set_setting(_SETTING_PROFILES, json.dumps(mapping))


def clear_profile_id(account: str) -> None:
    """Unlink an account's BitBrowser profile."""
    set_profile_id(account, "")


def get_client(api_url: str | None = None) -> BitBrowserClient:
    """A client for the configured Local API address, carrying the
    stored Local API token when one is set."""
    return BitBrowserClient(api_url or get_api_url(),
                            api_key=get_api_key())


_PREFLIGHT_HEALTH_LOCK = threading.Lock()
_PREFLIGHT_HEALTH_CACHE: dict[str, tuple[float, bool]] = {}


def _preflight_health(client: BitBrowserClient) -> bool:
    """One shared health probe for simultaneous account starts.

    BT1/BT2/BT3 preflight in parallel; three health calls (each
    with its own retry) can make a busy BitBrowser look dead.
    Serialize the probe and reuse it for a few seconds."""
    key = hashlib.sha256(
        f"{client.api_url}\0{client.api_key}".encode()).hexdigest()
    with _PREFLIGHT_HEALTH_LOCK:
        cached = _PREFLIGHT_HEALTH_CACHE.get(key)
        if cached:
            at, ok = cached
            if time.monotonic() - at < (5.0 if ok else 2.0):
                return ok
        ok = client.health(attempts=1, timeout=2.0)
        _PREFLIGHT_HEALTH_CACHE[key] = (time.monotonic(), ok)
        return ok


def preflight(account: str, client: BitBrowserClient | None = None) -> dict:
    """Health gate before starting work for an account.

    Chromium backend: always ok (nothing to preflight; the agent's
    own profile launches locally). BitBrowser backend: the account
    must be linked to a profile (not retryable — the owner must
    link one) and the Local API must answer (retryable — BitBrowser
    may still be starting or busy opening another profile).
    Returns {"ok", "detail", "retryable"}."""
    if get_backend() != BACKEND_BITBROWSER:
        return {"ok": True, "detail": "", "retryable": False}
    account = (account or "").strip()
    if not profile_id_for(account):
        return {
            "ok": False,
            "detail": (
                "No BitBrowser profile is linked to this account. "
                "Link one in Agent Control → BitBrowser first."
            ),
            "retryable": False,
        }
    if client is None:
        healthy = _preflight_health(get_client())
    else:
        healthy = client.health(attempts=2)
    if not healthy:
        return {
            "ok": False,
            "detail": (
                "BitBrowser is not answering yet — waiting to retry. "
                "Is BitBrowser open and signed in on this PC?"
            ),
            "retryable": True,
        }
    return {"ok": True, "detail": "", "retryable": False,
            "agentElevated": agent_is_elevated()}
