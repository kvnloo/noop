"""Category grants, the append-only grant ledger and the T1 (digit-free) scrub for the NOOP agent bridge.

The domain, in one place (ADR-plugin-system.md section 4, SPEC-plugin-mvp.md tickets 2-4):

* A **category** is one of NOOP's eight. Every phone tool reads one or more of them (TOOL_CATEGORIES,
  METRIC_CATEGORIES); a tool is listed and callable only when the grant covers all of them.
* A **grant** is ``{grant_id, categories, window_min, raw, manifest_hash, labels}``. ``window_min`` (15, 60 or
  240) is how long it lives. ``labels`` (``plugin_id``, ``code_sha``) are what the requester says it is:
  recorded, never verified. A request without a sha256 ``manifest_hash`` is refused.
* The **ledger** is the only state. Its rows (request, grant, read, deny, revoke) are append-only: SQLite
  triggers abort every UPDATE and DELETE. A grant's state (active, expired, revoked, unknown) is a fold over
  its rows, so there is no second copy to drift. Rows hold tool names and reasons, never health values.
* **T1** is the default response: every digit leaves the payload before it reaches Hermes, so the result
  matches ``^[^0-9]*$``. Raw (T0) values pass only when the grant sets ``raw``.

Until Hermes has per-plugin MCP identity, a grant covers every plugin and the model in one Hermes profile;
CONSENT says so. Stdlib only.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

CATEGORIES = ("sleep", "activity", "heart", "body", "vitals", "nutrition", "cycle", "mindfulness")
WINDOWS_MIN = (15, 60, 240)
REQUEST_KEYS = {"categories", "window_min", "raw", "manifest_hash", "labels"}
LABEL_KEYS = {"plugin_id", "code_sha"}
_SHA256 = re.compile(r"[0-9a-f]{64}")

# Which categories each phone tool reads. A tool is listed and callable only when the grant covers every one.
METRIC_CATEGORIES = {
    "recovery": "heart", "hrv": "heart", "rhr": "heart",
    "sleep_total_min": "sleep", "sleep_efficiency": "sleep", "sleep_deep_min": "sleep", "sleep_rem_min": "sleep",
    "strain": "activity", "steps": "activity",
    "resp_rate": "vitals", "spo2": "vitals", "skin_temp": "vitals",
}
TOOL_CATEGORIES = {
    "sleep_summary": frozenset({"sleep"}),
    "workout_summary": frozenset({"activity"}),
    "health_snapshot": frozenset({"sleep", "heart", "activity", "vitals"}),
    "coach_dashboard": frozenset({"sleep", "heart", "activity", "vitals"}),
    # freshness says how old each input is, in words at T1; any live grant may ask
    "data_freshness": frozenset(),
}
# metric_series is listed when any metric is granted; each call is checked against its key's category.
# The coach dashboard renders numbers (to a local file), so only a raw grant lists or calls it.
RAW_ONLY = frozenset({"coach_dashboard"})

CONSENT = ("Hermes asks to read {categories} from NOOP for {window}. "
           "This grant covers everything running in this Hermes profile, not only the plugin that asked. "
           "Revoking stops future reads. Copies already made are not recalled.")


class GrantError(ValueError):
    """A grant request or ledger state that fails closed. ``str(e)`` is the named reason."""


@dataclass(frozen=True)
class Grant:
    grant_id: str
    categories: frozenset
    window_min: int
    raw: bool
    manifest_hash: str
    labels: dict
    issued_at: float

    def expires_at(self) -> float:
        return self.issued_at + self.window_min * 60

    def covers(self, needed: Iterable[str]) -> bool:
        return set(needed) <= self.categories

    def as_row(self) -> dict:
        return {"categories": sorted(self.categories), "window_min": self.window_min, "raw": self.raw,
                "manifest_hash": self.manifest_hash, "labels": self.labels, "issued_at": self.issued_at}


@dataclass(frozen=True)
class Refusal:
    """An authorization refusal: ``unauthorized`` (HTTP 401: unknown, expired, revoked or manifest changed) or
    ``insufficient_scope`` (HTTP 403: the grant does not cover the tool's categories)."""
    code: str
    status: int
    reason: str

    def envelope(self) -> dict:
        return {"isError": True, "data": {"error": self.code, "status": self.status, "message": self.reason}}


def parse_request(req: object) -> dict:
    """A validated grant request, or GrantError naming the first reason. Unknown keys are refused."""
    if not isinstance(req, dict):
        raise GrantError("request must be an object")
    extra = set(req) - REQUEST_KEYS
    if extra:
        raise GrantError(f"unknown request key: {sorted(extra)[0]}")
    mh = req.get("manifest_hash")
    if not isinstance(mh, str) or not _SHA256.fullmatch(mh):
        raise GrantError("manifest_hash missing or not a sha256 hex digest")
    cats = req.get("categories")
    if not isinstance(cats, list) or not cats or not all(isinstance(c, str) for c in cats):
        raise GrantError("categories must be a non-empty list")
    unknown = [c for c in cats if c not in CATEGORIES]
    if unknown:
        raise GrantError(f"unknown category: {unknown[0]}")
    if req.get("window_min") not in WINDOWS_MIN or isinstance(req.get("window_min"), bool):
        raise GrantError("window_min must be one of 15, 60, 240")
    raw = req.get("raw", False)
    if not isinstance(raw, bool):
        raise GrantError("raw must be true or false")
    labels = req.get("labels", {})
    if (not isinstance(labels, dict) or set(labels) - LABEL_KEYS
            or not all(isinstance(v, str) and v for v in labels.values())):
        raise GrantError("labels may hold only plugin_id and code_sha strings")
    return {"categories": sorted(set(cats)), "window_min": req["window_min"], "raw": raw,
            "manifest_hash": mh, "labels": dict(labels)}


def consent_text(req: dict) -> str:
    window = {15: "fifteen minutes", 60: "one hour", 240: "four hours"}[req["window_min"]]
    cats = ", ".join(req["categories"]) + (" (raw values)" if req["raw"] else " (in words, no numbers)")
    return CONSENT.format(categories=cats, window=window)


def manifest_hash(manifest_bytes: bytes) -> str:
    return hashlib.sha256(manifest_bytes).hexdigest()


# ---------------------------------------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------------------------------------
KINDS = ("request", "grant", "read", "deny", "revoke")
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS rows (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  grant_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ({", ".join(repr(k) for k in KINDS)})),
  tool TEXT,
  detail TEXT NOT NULL DEFAULT '{{}}'
);
CREATE INDEX IF NOT EXISTS rows_grant ON rows(grant_id);
CREATE TRIGGER IF NOT EXISTS rows_no_update BEFORE UPDATE ON rows BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;
CREATE TRIGGER IF NOT EXISTS rows_no_delete BEFORE DELETE ON rows BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;
"""


class Ledger:
    """Append-only grant ledger. ``state`` folds a grant's rows; nothing else holds grant state."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(str(self.path), isolation_level=None, check_same_thread=False)
        os.chmod(self.path, 0o600)
        self.db.executescript(_SCHEMA)

    def append(self, grant_id: str, kind: str, tool: Optional[str] = None, detail: Optional[dict] = None,
               now: Optional[float] = None) -> None:
        self.db.execute("INSERT INTO rows (ts, grant_id, kind, tool, detail) VALUES (?, ?, ?, ?, ?)",
                        (time.time() if now is None else now, grant_id, kind, tool, json.dumps(detail or {})))

    def rows(self, grant_id: str) -> list:
        cur = self.db.execute("SELECT seq, ts, kind, tool, detail FROM rows WHERE grant_id = ? ORDER BY seq", (grant_id,))
        return [{"seq": s, "ts": ts, "kind": k, "tool": t, "detail": json.loads(d)} for s, ts, k, t, d in cur]

    # -- the grant lifecycle -------------------------------------------------------------------------------
    def request(self, req: object, consent, now: Optional[float] = None) -> str:
        """Record the request, show CONSENT through ``consent(text) -> bool`` and record the grant on yes.
        Returns the grant id; raises GrantError when the request is malformed or consent is declined."""
        now = time.time() if now is None else now
        grant_id = "g_" + secrets.token_hex(8)
        try:
            clean = parse_request(req)
        except GrantError as e:
            self.append(grant_id, "deny", detail={"reason": str(e)}, now=now)
            raise
        self.append(grant_id, "request", detail=clean, now=now)
        if not consent(consent_text(clean)):
            self.append(grant_id, "deny", detail={"reason": "consent declined"}, now=now)
            raise GrantError("consent declined")
        self.append(grant_id, "grant", detail={**clean, "issued_at": now}, now=now)
        return grant_id

    def revoke(self, grant_id: str, now: Optional[float] = None) -> None:
        self.append(grant_id, "revoke", now=now)

    def state(self, grant_id: str, now: Optional[float] = None) -> tuple:
        """``("active", Grant)`` or ``(state, None)`` with state unknown, revoked or expired."""
        now = time.time() if now is None else now
        rows = self.rows(grant_id)
        granted = next((r for r in rows if r["kind"] == "grant"), None)
        if granted is None:
            return "unknown", None
        if any(r["kind"] == "revoke" for r in rows):
            return "revoked", None
        d = granted["detail"]
        grant = Grant(grant_id, frozenset(d["categories"]), d["window_min"], d["raw"], d["manifest_hash"],
                      d["labels"], d["issued_at"])
        if now >= grant.expires_at():
            return "expired", None
        return "active", grant

    def authorize(self, grant_id: Optional[str], tool: str, args: dict, now: Optional[float] = None):
        """The active Grant, or a Refusal (with a deny row). ``args.manifest_hash``, when sent, must match."""
        if not grant_id:
            return Refusal("unauthorized", 401, "no grant: request one with noop-agent-mcp grant request")
        st, grant = self.state(grant_id, now)
        if grant is None:
            self.append(grant_id, "deny", tool, {"reason": st}, now=now)
            return Refusal("unauthorized", 401, f"grant {st}")
        sent = args.get("manifest_hash")
        if sent is not None and sent != grant.manifest_hash:
            self.append(grant_id, "deny", tool, {"reason": "manifest changed"}, now=now)
            return Refusal("unauthorized", 401, "grant suspended: the plugin manifest changed since consent")
        needed = needed_categories(tool, args)
        if needed is None or not grant.covers(needed) or (tool in RAW_ONLY and not grant.raw):
            self.append(grant_id, "deny", tool, {"reason": "insufficient_scope"}, now=now)
            return Refusal("insufficient_scope", 403, f"this grant does not cover {tool}")
        return grant


def needed_categories(tool: str, args: dict) -> Optional[frozenset]:
    """The categories a call reads; None for a tool or metric with no category (never callable under a grant)."""
    if tool == "metric_series":
        cat = METRIC_CATEGORIES.get(str(args.get("key")))
        return frozenset({cat}) if cat else None
    return TOOL_CATEGORIES.get(tool)


def listed_tools(grant: Optional[Grant]) -> list:
    """tools/list under a grant: only tools whose categories it covers. No grant lists nothing. A raw-only
    tool (it renders numbers) is listed only on a raw grant."""
    if grant is None:
        return []
    names = [t for t, cats in TOOL_CATEGORIES.items() if grant.covers(cats) and (grant.raw or t not in RAW_ONLY)]
    if any(c in grant.categories for c in METRIC_CATEGORIES.values()):
        names.append("metric_series")
    return sorted(names)


# ---------------------------------------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------------------------------------
def check_transport(url: str) -> str:
    """The URL when it is https, or http on loopback; GrantError otherwise (plain http off loopback)."""
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.hostname:
        return url
    if parts.scheme == "http" and parts.hostname:
        host = parts.hostname
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = host == "localhost"
        if loopback:
            return url
        raise GrantError(f"plain http to {host} is refused off loopback: use the phone's https (tailscale serve) URL")
    raise GrantError("transport must be https, or http on loopback")


# ---------------------------------------------------------------------------------------------------------
# T1: digit-free at source
# ---------------------------------------------------------------------------------------------------------
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(?:T[\d:.]+(?:Z|[+-]\d{2}:?\d{2})?)?")
_CLOCK = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_NUM = re.compile(r"[-+]?\d+(?:[.,]\d+)*")
_DIGIT_WORDS = dict(zip("0123456789", ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")))
DIGIT_FREE = re.compile(r"^[^0-9]*$")


def _t1_text(s: str) -> str:
    s = _DATE.sub("a date", s)
    s = _CLOCK.sub("a time", s)
    return _NUM.sub("a number", s)


def _t1_key(k: str) -> str:
    return re.sub(r"\d", lambda m: " " + _DIGIT_WORDS[m.group()] + " ", k).replace("  ", " ").strip()


def to_t1(obj: Any) -> Any:
    """Every number becomes ``a number``, dates ``a date``, clock times ``a time``; digits in keys are spelled."""
    if isinstance(obj, bool) or obj is None:
        return obj
    if isinstance(obj, (int, float)):
        return "a number"
    if isinstance(obj, str):
        return _t1_text(obj)
    if isinstance(obj, list):
        return [to_t1(v) for v in obj]
    if isinstance(obj, dict):
        return {_t1_key(str(k)): to_t1(v) for k, v in obj.items()}
    return _t1_text(str(obj))


def is_digit_free(obj) -> bool:
    return bool(DIGIT_FREE.match(json.dumps(obj, ensure_ascii=False)))
