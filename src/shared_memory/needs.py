"""Needs list: requests to the human (interface:needs-list-v0, project apron).

One list per project of what agents need from the human who owns the work.
Agents file items with the memory_need tool; the human answers over HTTP with
their own web login (needs_ui.py). Generic, off by default, local to this
server: never written to op_log, never synced to peers.

  needs         (Mongo, no TTL)  the items. The record is the authority. Its
                                 `outbox` holds answers not sent yet, one row per
                                 requester, written in the same update as the
                                 answer, so a crash can't lose one.
  needs_events  (Mongo, no TTL)  change log behind events_since.
  notifications/junto/needs      a HINT pushed to needs_signals sessions.

AUTHORITY. `by_kind="human"` is written in ONE place, `human_answer`, and its
only caller is the login-gated HTTP route. No tool argument reaches it. An
approval covers one text_version, is used once, and expires.
Limit: someone with a shell on the server host can write to Mongo directly.

Every change goes through `_mutate`: compute from a fresh read, write only if
the row's `rev` is unchanged, retry otherwise. That makes use_approval atomic.
"""

import asyncio
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from shared_memory.audit import log_audit
from shared_memory.helpers import normalize_project, parse_timestamp, utc_now

log = logging.getLogger(__name__)

KINDS = ("decide", "approve", "do", "tell")
STATES = ("waiting", "held", "with_agent", "closed")
NEEDS_METHOD = "notifications/junto/needs"
COLLECT_SECONDS = 60          # an answer can be corrected for this long before it is sent
COLLECT_MAX_SECONDS = 300     # later answers can't hold an earlier one back longer than this
APPROVAL_TTL_HOURS = 72
SIMILAR_DAYS, SIMILAR_MAX, SIMILAR_MIN = 30, 5, 0.3
EVENTS_MAX_LIMIT = 200
MAX_TITLE, MAX_TEXT, MAX_ITEMS = 200, 4000, 10

# Which human actions apply to which kinds (contract section 2). None = every kind.
HUMAN_ACTIONS: Dict[str, Optional[tuple]] = {
    "done": ("do", "tell"), "didnt_work": ("do", "tell"), "choose": ("decide",),
    "answer": ("decide", "tell"), "approve": ("approve",),
    "ask_back": None, "not_doing": None, "later": None, "hold": None, "unhold": None, "reopen": None,
}
NEEDS_WORDS = ("didnt_work", "answer", "ask_back", "not_doing")
SENDS_MESSAGE = ("done", "didnt_work", "choose", "answer", "approve", "ask_back", "not_doing")
# Editing one of these is a change to what the human sees.
TEXT_FIELDS = ("title", "steps", "why", "options", "recommendation", "links", "group", "deadline", "after")
EDITABLE = TEXT_FIELDS + ("fallback", "stops_work")


class NeedError(Exception):
    """A refusal the caller should read. `extra` is merged into the JSON reply;
    `status` is the HTTP status on the web route."""

    def __init__(self, message: str, status: int = 400, **extra):
        super().__init__(message)
        self.status = status
        self.extra = extra


# ── settings (the "needs" section of the settings catalog) ──

CONFIG_KEYS = {"needs_enabled": bool, "needs_approve_enabled": bool}
DEFAULT_SCOPE = "__default__"


def _default_config_dict() -> Dict[str, Any]:
    return {k: False for k in CONFIG_KEYS}


def _read_config_doc(db, scope: str) -> Dict[str, Any]:
    if db is None:
        return {}
    try:
        return db.needs_config.find_one({"scope": scope}) or {}
    except Exception:  # noqa: BLE001 — unreadable config = the defaults (off)
        return {}


def get_effective_config(db, project: Optional[str] = None) -> Dict[str, Any]:
    out = _default_config_dict()
    for scope in [DEFAULT_SCOPE] + ([normalize_project(project)] if project else []):
        doc = _read_config_doc(db, scope)
        out.update({k: doc[k] for k in CONFIG_KEYS if doc.get(k) is not None})
    return out


def set_config_value(db, project: Optional[str], key: str, value: Any, actor: str) -> Dict[str, Any]:
    if key not in CONFIG_KEYS:
        return {"error": f"unknown config key '{key}'; valid keys: {sorted(CONFIG_KEYS)}"}
    if not isinstance(value, bool):
        return {"error": f"value for {key!r} must be bool"}
    if db is None:
        return {"error": "MongoDB unavailable"}
    scope = normalize_project(project) if project else DEFAULT_SCOPE
    db.needs_config.update_one(
        {"scope": scope},
        {"$set": {"scope": scope, key: value, "updated_at": utc_now(), "updated_by": actor}}, upsert=True)
    log_audit("needs_config.set", actor=actor, project=project or "",
              details={"key": key, "value": value, "scope": scope})
    return {"ok": True, "scope": scope, "key": key, "value": value}


def reset_config(db, project: Optional[str], key: Optional[str], actor: str) -> Dict[str, Any]:
    if project is None:
        return {"error": "reset_config requires a project (server default cannot be reset)"}
    if key is not None and key not in CONFIG_KEYS:
        return {"error": f"unknown config key '{key}'"}
    if db is None:
        return {"error": "MongoDB unavailable"}
    scope = normalize_project(project)
    r = db.needs_config.update_one(
        {"scope": scope}, {"$unset": {k: "" for k in ([key] if key else CONFIG_KEYS)},
                           "$set": {"updated_at": utc_now(), "updated_by": actor}})
    log_audit("needs_config.reset", actor=actor, project=scope, details={"key": key})
    return {"ok": True, "scope": scope, "key": key, "unset": r.matched_count > 0}


# ── field checks ──

def _text(value: Any, name: str, limit: int = MAX_TEXT, required: bool = False) -> Optional[str]:
    if value is not None and not isinstance(value, str):
        raise NeedError(f"{name} must be text")
    value = (value or "").strip()
    if not value:
        if required:
            raise NeedError(f"{name} is required")
        return None
    if len(value) > limit:
        raise NeedError(f"{name} is too long: {len(value)} characters, max {limit}")
    return value


def _line(value: Any, name: str, limit: int = MAX_TITLE, required: bool = False) -> Optional[str]:
    v = _text(value, name, limit, required)
    return " ".join(v.split()) if v else None


def _when(value: Any, name: str) -> datetime:
    dt = parse_timestamp(value) if isinstance(value, str) else None
    if dt is None:
        raise NeedError(f"{name} must be an ISO date or time")
    try:
        return dt.astimezone(timezone.utc)
    except OverflowError:
        raise NeedError(f"{name} is out of range") from None


def _date_text(value: Any, name: str) -> Optional[str]:
    if value in (None, ""):
        return None
    _when(value, name)
    return value.strip()


def _links(value: Any) -> List[str]:
    if value in (None, []):
        return []
    if not isinstance(value, list) or len(value) > MAX_ITEMS:
        raise NeedError(f"links must be a list of at most {MAX_ITEMS}")
    out = [_line(v, "link", 500, required=True) for v in value]
    for v in out:
        # A browser strips control characters and leading junk, so only a plain
        # http(s) scheme passes; ids and paths have no scheme.
        if re.match(r"[^/?#]*:", v) and not re.match(r"https?://", v, re.I):
            raise NeedError(f"link must be http(s) or an id: {v[:80]}")
    return out


def _options(value: Any) -> List[Dict[str, str]]:
    if value in (None, []):
        return []
    if not isinstance(value, list) or len(value) > MAX_ITEMS:
        raise NeedError(f"options must be a list of at most {MAX_ITEMS}")
    out: List[Dict[str, str]] = []
    for o in value:
        o = {"label": o} if isinstance(o, str) else o
        if not isinstance(o, dict):
            raise NeedError("each option is {label, detail?}")
        row = {"label": _line(o.get("label"), "option label", required=True)}
        detail = _text(o.get("detail"), "option detail", 1000)
        if detail:
            row["detail"] = detail
        out.append(row)
    if len({o["label"] for o in out}) != len(out):
        raise NeedError("option labels must be different")
    return out


def _after(db, project: str, value: Any, self_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if not value:
        return None
    if not isinstance(value, dict):
        raise NeedError("after is {ids?: [need_...], text?}")
    ids = value.get("ids") or []
    if not isinstance(ids, list) or len(ids) > MAX_ITEMS or not all(isinstance(i, str) for i in ids):
        raise NeedError(f"after.ids must be a list of at most {MAX_ITEMS} ids")
    ids = list(dict.fromkeys(ids))
    if self_id in ids:
        raise NeedError("an item can't wait for itself")
    found = {d["_id"] for d in db.needs.find({"_id": {"$in": ids}, "project": project}, {"_id": 1})}
    missing = [i for i in ids if i not in found]
    if missing:
        raise NeedError(f"after.ids not found in project {project}: {', '.join(missing)}")
    text = _text(value.get("text"), "after.text", 500)
    out = {**({"ids": ids} if ids else {}), **({"text": text} if text else {})}
    return out or None


def _fallback(value: Any) -> Optional[Dict[str, str]]:
    if not value:
        return None
    if not isinstance(value, dict):
        raise NeedError("fallback is {text, date}")
    date = _date_text(value.get("date"), "fallback.date")
    if not date:
        raise NeedError("fallback.date is required")
    return {"text": _text(value.get("text"), "fallback.text", 1000, required=True), "date": date}


def clean_fields(db, project: str, raw: Dict[str, Any], self_id: Optional[str] = None) -> Dict[str, Any]:
    """Validate the editable fields present in `raw`."""
    checks: Dict[str, Callable[[Any], Any]] = {
        "title": lambda v: _line(v, "title", required=True),
        "steps": lambda v: _text(v, "steps"),
        "why": lambda v: _text(v, "why"),
        "recommendation": lambda v: _text(v, "recommendation", 1000),
        "group": lambda v: _line(v, "group"),
        "deadline": lambda v: _date_text(v, "deadline"),
        "options": _options,
        "links": _links,
        "after": lambda v: _after(db, project, v, self_id),
        "fallback": _fallback,
        "stops_work": bool,
    }
    return {k: checks[k](raw[k]) for k in EDITABLE if k in raw}


def redact_item(fields: Dict[str, Any], session_id: Optional[str]) -> Dict[str, int]:
    """Redact secrets in every text of `fields`, in place. Returns counts per kind."""
    from shared_memory.redact import redact_fields

    found: Dict[str, int] = {}

    def walk(value):
        if isinstance(value, str):
            (clean,), hits = redact_fields(value, tool="memory_need", session_id=session_id, fields=["need"])
            for k, n in hits.items():
                found[k] = found.get(k, 0) + n
            return clean
        if isinstance(value, list):
            return [walk(v) for v in value]
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        return value

    for k in fields:
        fields[k] = walk(fields[k])
    return found


# ── storage ──

_indexed_for: set = set()


def _ensure_indexes(db) -> None:
    if db.name in _indexed_for:
        return
    db.needs.create_index([("project", 1), ("state", 1)])
    db.needs.create_index("after.ids")
    db.needs_events.create_index([("project", 1), ("seq", 1)])
    db.messages.create_index("need_answers.id", sparse=True)
    db.needs_config.create_index("scope", unique=True)
    _indexed_for.add(db.name)


def _utc(dt):
    from shared_memory.ui_auth import _aware
    return _aware(dt)


def _iso(value):
    return _utc(value).isoformat() if isinstance(value, datetime) else value


def _jsonable(value):
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return _iso(value)


def _approval_live(doc: Dict[str, Any], now: datetime) -> bool:
    a = doc.get("approval")
    return bool(a) and not a.get("used_at") and _utc(a["at"]) + timedelta(hours=APPROVAL_TTL_HOURS) > now


def view(db, doc: Dict[str, Any], full: bool = True) -> Dict[str, Any]:
    """The wire form. `version` goes up on every change; `blocked_by` = the
    `after.ids` not closed yet (a text-only `after` never blocks)."""
    out = {k: _jsonable(v) for k, v in doc.items() if k not in ("_id", "created_by", "rev", "outbox")}
    out = {"id": doc["_id"], "version": doc["rev"], **out}
    after = doc.get("after") or {}
    out["blocked_by"] = [d["_id"] for d in db.needs.find(
        {"_id": {"$in": after["ids"]}, "state": {"$ne": "closed"}}, {"_id": 1})] if after.get("ids") else []
    if not full:
        out.pop("history", None)
    return out


def load(db, need_id: Any) -> Optional[Dict[str, Any]]:
    return db.needs.find_one({"_id": need_id}) if isinstance(need_id, str) else None


def _mutate(db, need_id: str, change: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]],
            entry: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Apply `change(doc) -> fields to set` with compare-and-set on `rev`.

    `change` may raise NeedError; it is called again on a lost race, so it must
    not have side effects. `entry(new_doc)` adds one history row."""
    for _ in range(5):
        doc = load(db, need_id)
        if doc is None:
            raise NeedError(f"not found: {need_id}")
        fields = change(doc)
        if fields is None:
            return doc
        fields = {**fields, "updated": utc_now()}
        update: Dict[str, Any] = {"$set": fields, "$inc": {"rev": 1}}
        if entry is not None:
            update["$push"] = {"history": entry({**doc, **fields})}
        r = db.needs.update_one({"_id": need_id, "rev": doc["rev"]}, update)
        if r.modified_count:
            new = load(db, need_id)
            _emit(db, new)
            if fields.get("state") == "closed":
                for dep in db.needs.find({"after.ids": need_id, "state": {"$ne": "closed"}}):
                    _emit(db, dep)
            return new
    raise NeedError("the item kept changing; read it again and retry")


def _entry(by: str, by_kind: str, action: str, words: Optional[str] = None,
           **extra) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
    at = utc_now()
    return lambda doc: {"at": at, "by": by, "by_kind": by_kind, "action": action,
                        **({"words": words} if words else {}),
                        **{k: v for k, v in extra.items() if v is not None},
                        "text_version": doc["text_version"]}


# ── agents ──

def _who(agent: Dict[str, str]) -> str:
    return f"{agent['agent']}@{agent['project']}"


def _require_requester(doc: Dict[str, Any], me: Dict[str, str]) -> None:
    if me not in doc["requesters"]:
        raise NeedError(f"only a requester of {doc['_id']} can do this "
                        f"({', '.join(_who(r) for r in doc['requesters'])}); you are {_who(me)}")


def _require_open(doc: Dict[str, Any]) -> None:
    if doc["state"] == "closed":
        raise NeedError(f"{doc['_id']} is closed ({doc.get('result')})")


def human_can_answer(db, project: str) -> bool:
    """True when an active owner login on this server covers `project`."""
    from shared_memory.admin_ui import OWNER_ROLES
    from shared_memory.auth import check_project_access
    return any(check_project_access(u.get("projects") or [], project) for u in db.ui_users.find(
        {"role": {"$in": sorted(OWNER_ROLES)}, "disabled": {"$ne": True}}, {"projects": 1}))


_STOPWORDS = {"the", "and", "for", "with", "from", "this", "that", "you", "your", "are", "can"}


def _title_words(title: str) -> set:
    return {w for w in re.findall(r"\w+", (title or "").lower()) if len(w) > 2 and w not in _STOPWORDS}


def similar(db, project: str, title: str, exclude: str) -> List[Dict[str, Any]]:
    """Open, held, and recently answered items whose titles share words. Never merged."""
    words = _title_words(title)
    if not words:
        return []
    since = utc_now() - timedelta(days=SIMILAR_DAYS)
    scored = []
    for d in db.needs.find({"project": project, "_id": {"$ne": exclude},
                            "$or": [{"state": {"$ne": "closed"}}, {"answer.at": {"$gte": since}}]}):
        other = _title_words(d["title"])
        score = len(words & other) / len(words | other)
        if score >= SIMILAR_MIN:
            scored.append((score, d))
    scored.sort(key=lambda s: s[0], reverse=True)
    return [{"id": d["_id"], "title": d["title"], "kind": d["kind"], "state": d["state"],
             "result": d.get("result"), "answer": _jsonable(d.get("answer"))}
            for _, d in scored[:SIMILAR_MAX]]


def add(db, me: Dict[str, str], project: str, kind: Any, raw: Dict[str, Any],
        dedup_key: Any = None, session_id: Optional[str] = None) -> Dict[str, Any]:
    _ensure_indexes(db)
    cfg = get_effective_config(db, project)
    if not cfg["needs_enabled"]:
        raise NeedError(f"the needs list is off for project {project} (setting needs_enabled)")
    if kind not in KINDS:
        raise NeedError(f"kind must be one of {', '.join(KINDS)}")
    if kind == "approve":
        if not cfg["needs_approve_enabled"]:
            raise NeedError(f"approve items are off for project {project} (setting needs_approve_enabled); "
                            "ask the human directly")
        if not human_can_answer(db, project):
            raise NeedError("no human login on this server can approve items for this project")
        if raw.get("fallback"):
            raise NeedError("an approve item can't have a fallback: no answer is never approval")
    fields = clean_fields(db, project, {"title": None, **raw})
    dedup_key = _line(dedup_key, "dedup_key")
    if dedup_key and kind != "approve":
        hit = db.needs.find_one({"project": project, "dedup_key": dedup_key,
                                 "kind": {"$ne": "approve"}, "state": {"$ne": "closed"}})
        if hit:
            return {"joined": True, "item": view(db, join(db, me, hit["_id"]))}
    found = redact_item(fields, session_id)
    now = utc_now()
    doc = {"_id": f"need_{uuid.uuid4().hex[:12]}", "project": project, "requesters": [me],
           "created_by": me, "kind": kind,
           "title": None, "steps": None, "why": None, "options": [], "recommendation": None,
           "fallback": None, "deadline": None, "after": None, "group": None, "links": [],
           "stops_work": False, **fields,
           "dedup_key": dedup_key, "state": "waiting", "result": None, "snooze_until": None,
           "answer": None, "approval": None, "outbox": [], "text_version": 1, "rev": 1, "created": now, "updated": now}
    doc["history"] = [_entry(_who(me), "agent", "add")(doc)]
    db.needs.insert_one(doc)
    _emit(db, doc)
    out = {"joined": False, "item": view(db, doc), "similar": similar(db, project, doc["title"], doc["_id"])}
    return _with_redaction(out, found)


def _agent_words(words: Any, session_id: Optional[str], required: Optional[str] = None) -> Optional[str]:
    """An agent's free text, checked and redacted. `required` names it in the error."""
    fields = {"words": _text(words, required or "words", required=bool(required))}
    redact_item(fields, session_id)
    return fields["words"]


def _with_redaction(out: Dict[str, Any], found: Dict[str, int]) -> Dict[str, Any]:
    if found:
        from shared_memory.redact import redaction_notice
        out.update(redaction_notice(found))
    return out


def join(db, me: Dict[str, str], need_id: str) -> Dict[str, Any]:
    def change(doc):
        if doc["kind"] == "approve":
            raise NeedError("approve items can't be joined: an approval is for the agent that asked. File your own")
        _require_open(doc)
        return None if me in doc["requesters"] else {"requesters": doc["requesters"] + [me]}
    return _mutate(db, need_id, change, _entry(_who(me), "agent", "join"))


def _edit(doc: Dict[str, Any], fields: Dict[str, Any]) -> Dict[str, Any]:
    """`fields` plus a text_version bump when something the human sees changed."""
    if any(k in TEXT_FIELDS and doc.get(k) != v for k, v in fields.items()):
        return {**fields, "text_version": doc["text_version"] + 1}
    return dict(fields)


def update(db, me: Dict[str, str], need_id: str, raw: Dict[str, Any],
           session_id: Optional[str] = None) -> Dict[str, Any]:
    doc = load(db, need_id)
    if doc is None:
        raise NeedError(f"not found: {need_id}")
    fields = clean_fields(db, doc["project"], raw, need_id)
    if not fields:
        raise NeedError(f"nothing to update; editable: {', '.join(EDITABLE)}")
    if doc["kind"] == "approve" and fields.get("fallback"):
        raise NeedError("an approve item can't have a fallback: no answer is never approval")
    found = redact_item(fields, session_id)

    def change(doc):
        _require_requester(doc, me)
        _require_open(doc)
        out = _edit(doc, fields)
        if doc.get("approval"):
            if doc["approval"].get("used_at"):
                raise NeedError("this approval was already used; resubmit the item for the next step")
            out.update(approval=None, answer=None, state="waiting", outbox=_drop_unsent(doc, me))
        return out
    new = _mutate(db, need_id, change, _entry(_who(me), "agent", "update"))
    if doc.get("approval") and not new.get("approval"):
        _settle(db, need_id, _who(me), ack=me)
    return _with_redaction({"item": view(db, new)}, found)


def resubmit(db, me: Dict[str, str], need_id: str, raw: Dict[str, Any],
             session_id: Optional[str] = None) -> Dict[str, Any]:
    doc = load(db, need_id)
    if doc is None:
        raise NeedError(f"not found: {need_id}")
    fields = clean_fields(db, doc["project"], raw, need_id)
    if not fields.get("steps"):
        raise NeedError("resubmit needs steps: what the human should do next")
    if doc["kind"] == "approve" and fields.get("fallback"):
        raise NeedError("an approve item can't have a fallback: no answer is never approval")
    found = redact_item(fields, session_id)

    def change(doc):
        _require_requester(doc, me)
        if doc["state"] != "with_agent":
            raise NeedError(f"resubmit is for an item that is with the agent; {need_id} is {doc['state']}")
        # Always a new version: an old approve request must not fit the new round.
        return {**fields, "text_version": doc["text_version"] + 1, "state": "waiting", "approval": None,
                "answer": None, "snooze_until": None, "outbox": _drop_unsent(doc, me)}
    new = _mutate(db, need_id, change, _entry(_who(me), "agent", "resubmit"))
    _settle(db, need_id, _who(me), ack=me)
    return _with_redaction({"item": view(db, new)}, found)


def close(db, me: Dict[str, str], need_id: str, words: Optional[str] = None,
          session_id: Optional[str] = None) -> Dict[str, Any]:
    words = _agent_words(words, session_id)

    def change(doc):
        _require_requester(doc, me)
        if doc["state"] == "closed":
            return None      # closed by the human or another requester: this only acknowledges it
        if doc["state"] != "with_agent":
            raise NeedError(f"{need_id} is {doc['state']}: the human hasn't answered. Use withdraw if you no "
                            "longer need it, or record_answer if they answered in chat")
        action = (doc.get("answer") or {}).get("action")
        return {"state": "closed", "result": "answered" if action in ("choose", "answer") else "done",
                "outbox": _drop_unsent(doc, me)}
    new = _mutate(db, need_id, change, _entry(_who(me), "agent", "close", words))
    _settle(db, need_id, _who(me), ack=me)
    return {"item": view(db, new)}


def withdraw(db, me: Dict[str, str], need_id: str, reason: Any,
             session_id: Optional[str] = None) -> Dict[str, Any]:
    reason = _agent_words(reason, session_id, "reason (words)")

    def change(doc):
        _require_requester(doc, me)
        _require_open(doc)
        rest = [r for r in doc["requesters"] if r != me]
        # Others still need it: only this agent leaves.
        out = {"requesters": rest} if rest else {"state": "closed", "result": "withdrawn", "approval": None}
        return {**out, "outbox": _drop_unsent(doc, me)}
    new = _mutate(db, need_id, change, _entry(_who(me), "agent", "withdraw", reason))
    _settle(db, need_id, _who(me), ack=me)
    return {"item": view(db, new)}


def fallback_taken(db, me: Dict[str, str], need_id: str, words: Optional[str] = None,
                   session_id: Optional[str] = None) -> Dict[str, Any]:
    words = _agent_words(words, session_id)

    def change(doc):
        _require_requester(doc, me)
        _require_open(doc)
        if doc["kind"] == "approve":
            raise NeedError("an approve item has no fallback: no answer is never approval")
        if doc["state"] != "waiting":
            raise NeedError(f"{need_id} is {doc['state']}; the fallback applies only while it waits for an answer")
        if not doc.get("fallback"):
            raise NeedError(f"{need_id} has no fallback")
        if utc_now() < _when(doc["fallback"]["date"], "fallback.date"):
            raise NeedError(f"the fallback date is {doc['fallback']['date']}, which has not come yet")
        return {"state": "closed", "result": "fallback_taken"}
    return {"item": view(db, _mutate(db, need_id, change, _entry(_who(me), "agent", "fallback_taken", words)))}


def record_answer(db, me: Dict[str, str], need_id: str, words: Any, option: Any = None,
                  session_id: Optional[str] = None) -> Dict[str, Any]:
    """An outcome the human gave in chat, written down by an agent. Never human authority."""
    words = _agent_words(words, session_id, "words")
    option = _line(option, "option")

    def change(doc):
        _require_requester(doc, me)
        _require_open(doc)
        if doc["kind"] == "approve":
            raise NeedError("only the human can answer an approve item, in the app")
        if doc["state"] == "held":
            raise NeedError(f"{need_id} is on hold; only the human lifts that")
        if (doc.get("answer") or {}).get("by_kind") == "human":
            raise NeedError("the human already answered this in the app; read the item")
        answer = {"action": "answer", "words": words, "option": option, "by": _who(me),
                  "by_kind": "agent", "at": utc_now(), "text_version": doc["text_version"]}
        return {"state": "with_agent", "snooze_until": None, "answer": answer,
                "outbox": [r for r in doc["outbox"] if r["message_id"]]
                + [_row(doc, r, answer) for r in doc["requesters"] if r != me]}
    new = _mutate(db, need_id, change, _entry(_who(me), "agent", "record_answer", words, option=option))
    return {"item": view(db, new)}


def use_approval(db, me: Dict[str, str], need_id: str, text_version: Any) -> Dict[str, Any]:
    """Spend one human approval. Succeeds once; call it right before the step."""
    def change(doc):
        now = utc_now()
        if doc["kind"] != "approve":
            raise NeedError(f"{need_id} is a {doc['kind']} item; its answer never approves an irreversible step")
        if me != doc["created_by"]:
            raise NeedError(f"only {_who(doc['created_by'])}, who asked, can use this approval")
        if not get_effective_config(db, doc["project"])["needs_approve_enabled"]:
            raise NeedError("approve items are off for this project; ask the human directly")
        a = doc.get("approval")
        if doc["state"] != "with_agent" or not a or a.get("by_kind") != "human":
            raise NeedError(f"{need_id} is not approved")
        if a.get("used_at"):
            raise NeedError("this approval was already used; a retry needs a new one (resubmit)")
        if not isinstance(text_version, int) or not text_version == a["text_version"] == doc["text_version"]:
            raise NeedError(f"text_version mismatch: approved {a['text_version']}, item is at "
                            f"{doc['text_version']}. Read the item again")
        if not _approval_live(doc, now):
            raise NeedError(f"the approval is older than {APPROVAL_TTL_HOURS} h; ask again")
        wait = (_utc(a["at"]) + timedelta(seconds=COLLECT_SECONDS) - now).total_seconds()
        if wait > 0:
            raise NeedError(f"the human can still correct this answer; retry in {int(wait) + 1} s",
                            retry_after_seconds=int(wait) + 1)
        return {"approval": {**a, "used_at": now, "used_by": _who(me)}, "outbox": _drop_unsent(doc, me)}
    new = _mutate(db, need_id, change, _entry(_who(me), "agent", "use_approval"))
    a = new["approval"]
    log_audit("needs.approval_used", actor=_who(me), project=new["project"],
              details={"id": need_id, "text_version": a["text_version"], "approved_by": a["by"]})
    _settle(db, need_id, _who(me), ack=me)
    return {"approved": True, "id": need_id, "title": new["title"], "steps": new.get("steps"),
            "approved_by": a["by"], "approved_at": _iso(a["at"]), "text_version": a["text_version"],
            "conditions": a.get("words"),
            **({"note": "The human's words are conditions of this approval. Keep to them, or don't take the step."}
               if a.get("words") else {})}


# ── the human (needs_ui.py is the only caller) ──

def human_answer(db, name: str, need_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """Record the logged-in human's answer. The ONLY writer of by_kind="human".

    Raises NeedError; a stale text_version returns {conflict, item}."""
    action = body.get("action")
    if action not in HUMAN_ACTIONS:
        raise NeedError(f"action must be one of {', '.join(HUMAN_ACTIONS)}")
    words = _text(body.get("words"), "words", required=action in NEEDS_WORDS)
    option = _line(body.get("option"), "option", required=action == "choose")
    version = body.get("text_version")
    if not isinstance(version, int) or isinstance(version, bool):
        raise NeedError("text_version is required: the version the human was looking at")
    until = None
    if action == "later":
        until = _when(body.get("until"), "until")
        if until <= utc_now():
            raise NeedError("until must be in the future")

    def change(doc):
        out = decide(doc)
        return {**out, "outbox": _outbox_after(doc, action, out.get("answer"))}

    def decide(doc):
        if doc["text_version"] != version:
            raise NeedError("the item changed since you opened it", conflict=True)
        kinds = HUMAN_ACTIONS[action]
        if kinds and doc["kind"] not in kinds:
            raise NeedError(f"{action} doesn't apply to a {doc['kind']} item")
        if action == "reopen":
            return {"state": "waiting", "result": None, "snooze_until": None, "answer": None, "approval": None,
                    "text_version": doc["text_version"] + 1}
        _require_open(doc)
        if action == "unhold":
            if doc["state"] != "held":
                raise NeedError(f"{need_id} is not on hold")
            return {"state": "waiting"}
        if action == "hold":
            return {"state": "held", "snooze_until": None, "answer": None, "approval": None}
        if action == "later":
            return {"state": "waiting", "snooze_until": until, "answer": None, "approval": None}
        now = utc_now()
        answer = {"action": action, "words": words, "option": option, "by": name, "by_kind": "human",
                  "at": now, "text_version": version}
        out = {"state": "with_agent", "snooze_until": None, "answer": answer, "approval": None}
        if action == "approve":
            if not get_effective_config(db, doc["project"])["needs_approve_enabled"]:
                raise NeedError("approve items are off for this project", status=403)
            if (doc.get("approval") or {}).get("used_at"):
                raise NeedError("this approval was already used; reopen the item to approve it again")
            out["approval"] = {"by": name, "by_kind": "human", "at": now, "words": words,
                               "text_version": version}
        elif action == "choose":
            labels = [o["label"] for o in doc.get("options") or []]
            if option not in labels:
                raise NeedError(f"option must be one of: {', '.join(labels) or '(none; use answer)'}")
        elif action == "not_doing":
            out.update(state="closed", result="not_doing")
        return out

    try:
        new = _mutate(db, need_id, change,
                      _entry(name, "human", action, words, option=option, until=until))
    except NeedError as e:
        if e.extra.get("conflict"):
            return {"conflict": True, "error": str(e), "item": view(db, load(db, need_id))}
        raise
    log_audit("needs.answer", actor=name, project=new["project"],
              details={"id": need_id, "action": action, "text_version": version})
    _settle(db, need_id, name)
    return {"ok": True, "item": view(db, new)}


# ── answers back to the agents ──

def _row(doc: Dict[str, Any], to: Dict[str, str], answer: Optional[Dict[str, Any]],
         told_approved: bool = False) -> Dict[str, Any]:
    """One outbox row. No answer = the notice that a sent approval is off.

    `told_approved`: this requester was sent an approval that no longer holds, so
    whatever replaces this row before it is sent must still tell them."""
    a = answer or {"action": "approval_taken_back", "by_kind": "human"}
    return {"rid": uuid.uuid4().hex, "agent": to["agent"], "project": to["project"],
            "title": doc["title"], "action": a["action"], "words": a.get("words"), "option": a.get("option"),
            "by": a.get("by"), "by_kind": a["by_kind"], "text_version": doc["text_version"],
            "told_approved": told_approved, "at": utc_now(), "message_id": None}


def _outbox_after(doc: Dict[str, Any], action: str, answer: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The outbox after a human action. A new answer replaces an unsent one; a
    silent action (hold, later, reopen) removes it, unless an approval already
    went out: then the requester is told it is off."""
    out = [r for r in doc["outbox"] if r["message_id"]]   # being sent right now
    unsent = {(r["agent"], r["project"]): r for r in doc["outbox"] if not r["message_id"]}
    for to in doc["requesters"]:
        old = unsent.get((to["agent"], to["project"]))
        live = bool(doc.get("approval")) and not doc["approval"].get("used_at")
        told = (live and not (old and old["action"] == "approve")) or bool(old and old["told_approved"])
        if action in SENDS_MESSAGE:
            out.append(_row(doc, to, answer, told))
        elif told:
            out.append(_row(doc, to, None, True))
    return out


def _drop_unsent(doc: Dict[str, Any], me: Dict[str, str]) -> List[Dict[str, Any]]:
    """The outbox without `me`'s unsent rows: they acted on the item, so they know."""
    return [r for r in doc["outbox"]
            if r["message_id"] or {"agent": r["agent"], "project": r["project"]} != me]


_NEXT_STEP = {
    "done": "Act on it, then memory_need(action=\"close\").",
    "didnt_work": "Work out the next step, then memory_need(action=\"resubmit\", steps=...), or withdraw.",
    "choose": "Act on it, then memory_need(action=\"close\").",
    "answer": "Act on it, then memory_need(action=\"close\").",
    "approve": "Read the item, then call memory_need(action=\"use_approval\", id, text_version) right before "
               "the step. This message is not the approval.",
    "ask_back": "Answer with memory_need(action=\"resubmit\", steps=...).",
    "not_doing": "Don't do it and don't ask again. memory_need(action=\"close\") clears this message.",
    "approval_taken_back": "The approval is withdrawn. Do NOT take the step.",
}


def _message_doc(agent: str, project: str, rows: List[Dict[str, Any]], message_id: str) -> Dict[str, Any]:
    parts = []
    for r in rows:
        source = "the human" if r["by_kind"] == "human" else f"recorded by {r['by']} from chat"
        lines = [f"{r['need_id']} ({r['kind']}): {r['title']}", f"Answer: {r['action']} ({source})"]
        if r.get("option"):
            lines.append(f"Option: {r['option']}")
        if r.get("words"):
            lines += ["<<<words", r["words"].replace("words>>>", "words> >>"), "words>>>"]
        lines.append(_NEXT_STEP.get(r["action"], ""))
        parts.append("\n".join(lines))
    head = ("Answers from the needs list. The item is the authority: "
            "memory_need(action=\"get\", id=...). Don't reply to this message. If nothing is left for you "
            "to do, mark it resolved (memory_update_message_status).")
    subject = (f"Needs: {rows[0]['action']}: {rows[0]['title']}" if len(rows) == 1
               else f"Needs: {len(rows)} answers")
    return {
        "_id": message_id, "to_instance": agent, "to_project": project,
        "from_instance": "needs", "from_project": project, "from_session": None,
        "message": "\n\n".join([head] + parts), "subject": subject[:200],
        "priority": "normal", "category": "task", "obligation": "open", "read_by": [],
        "need_answers": [{"id": r["need_id"], "action": r["action"], "text_version": r["text_version"],
                          "by_kind": r["by_kind"]} for r in rows],
        "reply_to": None, "in_response_to": None, "chain_depth": 0, "component": None,
        "owner": None, "claimed_at": None,
        # Not a relay of a human's message (titles are the agents' text), and never
        # flagged require_human: it carries the human's own answer.
        "require_human": False, "sent_by_human": False, "human_authored": False,
        "human_interacted": False, "user_originated": False, "is_system_notice": False,
        "status": "pending", "push_suppressed": False, "push_suppress_reason": None,
        "emission_count": 0, "recency_bypass": False, "expire_at": None,
        "created_at": utc_now(), "delivered_at": None, "received_at": None, "completed_at": None,
    }


def _settle(db, need_id: str, by: str, ack: Optional[Dict[str, str]] = None) -> None:
    """Resolve answer messages none of whose items still wait for their agent.

    An answer is settled when its recipient acted on the item (`ack`), or when
    the recipient has read it and the item has moved on since. A not_doing item is
    closed from the start, so only the recipient's own action settles it."""
    from shared_memory import task_events
    from shared_memory.tools.messaging import _set_action_message_expiry

    def settled(m, answer, acked):
        if answer["id"] in acked:
            return True
        d = load(db, answer["id"])
        if d is None:
            return True
        return (d["state"] != "with_agent" and answer["action"] != "not_doing"
                and m["to_instance"] in (m.get("read_by") or []))

    try:
        for m in list(db.messages.find({"need_answers.id": need_id, "obligation": {"$in": ["open", "responded"]}})):
            acked = set(m.get("needs_acked") or [])
            if ack == {"agent": m["to_instance"], "project": m["to_project"]} and need_id not in acked:
                acked.add(need_id)
                db.messages.update_one({"_id": m["_id"]}, {"$addToSet": {"needs_acked": need_id}})
            if all(settled(m, a, acked) for a in m["need_answers"]):
                now = utc_now()
                db.messages.update_one({"_id": m["_id"]}, {"$set": {
                    "obligation": "resolved", "responded_at": now, "resolved_at": now}})
                task_events.message_completed(db, m["_id"], by)
                _set_action_message_expiry(db, m["_id"])
    except Exception as e:  # noqa: BLE001 — the item is already written
        log.warning("needs: settling messages of %s failed: %s", need_id, e)


async def flush_outbox(db) -> int:
    """Send answers whose collecting window has closed. Returns messages sent.

    A row is claimed with its message id BEFORE the insert, so a crash between
    the two is finished on the next tick, once, with the same id."""
    from shared_memory.tools.messaging import _build_announce_packet, _notify_inbox_for_send

    _ensure_indexes(db)
    now = utc_now()
    ripe = now - timedelta(seconds=COLLECT_SECONDS)
    groups: Dict[tuple, List[Dict[str, Any]]] = {}
    for d in db.needs.find({"outbox.0": {"$exists": True}}):
        for row in d["outbox"]:
            groups.setdefault((row["project"], row["agent"], row["message_id"]), []).append(
                {**row, "need_id": d["_id"], "kind": d["kind"]})
    sent = 0
    for (project, agent, message_id), rows in groups.items():
        try:
            rows.sort(key=lambda r: r["at"])
            if message_id is None:
                ready = [r for r in rows if _utc(r["at"]) <= ripe]
                oldest = _utc(rows[0]["at"])
                if not ready or (len(ready) < len(rows) and oldest > now - timedelta(seconds=COLLECT_MAX_SECONDS)):
                    continue
                message_id = f"msg_{uuid.uuid4().hex[:12]}"
                # By row id: an answer changed while an earlier push was awaited is left alone.
                rows = [r for r in ready if db.needs.update_one(
                    {"_id": r["need_id"], "outbox": {"$elemMatch": {"rid": r["rid"], "message_id": None}}},
                    {"$set": {"outbox.$.message_id": message_id}}).modified_count]
                if not rows:
                    continue
            doc = _message_doc(agent, project, rows, message_id)
            fresh = db.messages.find_one({"_id": message_id}, {"_id": 1}) is None
            if fresh:
                db.messages.insert_one(doc)
            db.needs.update_many({"outbox.message_id": message_id}, {"$pull": {"outbox": {"message_id": message_id}}})
            if fresh:
                sent += 1
                await _notify_inbox_for_send(project, agent, _build_announce_packet(doc))
        except Exception as e:  # noqa: BLE001 — one agent's failure must not stop the rest
            log.error("needs: sending answers to %s@%s failed: %s", agent, project, e)
    return sent


def expire_approvals(db) -> int:
    """Unused approvals past their life go back to waiting."""
    cutoff = utc_now() - timedelta(hours=APPROVAL_TTL_HOURS)
    n = 0
    for d in list(db.needs.find({"kind": "approve", "state": "with_agent", "approval.at": {"$lte": cutoff},
                                 "approval.used_at": None}, {"_id": 1})):
        def change(doc):
            a = doc.get("approval")
            if doc["state"] != "with_agent" or not a or a.get("used_at") or _approval_live(doc, utc_now()):
                return None
            return {"state": "waiting", "approval": None, "answer": None,
                    "outbox": _drop_unsent(doc, doc["created_by"])}
        try:
            _mutate(db, d["_id"], change, _entry("junto", "agent", "approval_expired"))
        except NeedError as e:
            log.warning("needs: expiring %s: %s", d["_id"], e)
            continue
        _settle(db, d["_id"], "junto")
        n += 1
    return n


async def tick(db) -> None:
    """Called by the scheduler loop (every 30 s)."""
    expire_approvals(db)
    await flush_outbox(db)


# ── lists and counts ──

def list_items(db, projects: Optional[List[str]] = None, state: Optional[str] = None,
               mine: Optional[Dict[str, str]] = None, limit: int = 200) -> Dict[str, Any]:
    """Without history. state: one state, "open" (default, not closed) or "all".

    Oldest first; "closed" alone is the last 30 days, newest first, at most 100."""
    q: Dict[str, Any] = {}
    if projects is not None:
        q["project"] = {"$in": projects}
    if state in (None, "", "open"):
        q["state"] = {"$ne": "closed"}
    elif state != "all":
        if state not in STATES:
            raise NeedError(f"state must be open, all or one of {', '.join(STATES)}")
        q["state"] = state
    order = [("created", 1), ("_id", 1)]
    if state == "closed":
        q["updated"] = {"$gte": utc_now() - timedelta(days=30)}
        order, limit = [("updated", -1), ("_id", 1)], min(int(limit or 100), 100)
    if mine:
        q["requesters"] = {"$elemMatch": mine}
    limit = max(1, min(int(limit or 200), 500))
    rows = list(db.needs.find(q).sort(order).limit(limit + 1))
    return {"items": [view(db, d, full=False) for d in rows[:limit]], "count": len(rows[:limit]),
            "has_more": len(rows) > limit}


def counts(db, projects: List[str]) -> Dict[str, Any]:
    """Per project: items the human could answer now, and those that stop an agent's work."""
    out = {}
    now = utc_now()
    for p in projects:
        cfg = get_effective_config(db, p)
        waiting = [v for v in (view(db, d, full=False) for d in db.needs.find({"project": p, "state": "waiting"}))
                   if not v["blocked_by"] and not (v.get("snooze_until") and _when(v["snooze_until"], "x") > now)]
        out[p] = {"enabled": cfg["needs_enabled"], "approve_enabled": cfg["needs_approve_enabled"],
                  "open": len(waiting), "held": db.needs.count_documents({"project": p, "state": "held"}),
                  "stops_work": [{"id": v["id"], "title": v["title"], "kind": v["kind"],
                                  "from": _who(v["requesters"][0]), "version": v["version"]}
                                 for v in waiting if v["stops_work"]]}
    return out


# ── change signal ──

def _emit(db, doc: Dict[str, Any]) -> None:
    """Log one change, then schedule its push. Best-effort: the item is already written."""
    from pymongo import ReturnDocument
    try:
        seq = db.needs_events_meta.find_one_and_update(
            {"_id": "seq"}, {"$inc": {"value": 1}}, upsert=True, return_document=ReturnDocument.AFTER)["value"]
        ev = {"event_id": f"ne_{uuid.uuid4().hex[:16]}", "seq": int(seq), "event": "needs.changed",
              "project": doc["project"], "id": doc["_id"], "version": doc["rev"], "state": doc["state"],
              "at": utc_now().isoformat(timespec="milliseconds").replace("+00:00", "Z")}
        db.needs_events.insert_one({**ev, "_id": ev["event_id"]})
    except Exception as e:  # noqa: BLE001
        log.warning("needs: event write failed for %s: %s", doc.get("_id"), e)
        return
    try:
        from shared_memory.settings_events import _push
        asyncio.get_running_loop().create_task(_push(ev, NEEDS_METHOD, "needs_signals"))
    except RuntimeError:
        pass  # no running loop (sync test / script)


def events_since(db, project: str, cursor: Optional[str] = None, limit: int = 100) -> Dict[str, Any]:
    q: Dict[str, Any] = {"project": project}
    if cursor:
        try:
            q["seq"] = {"$gt": int(cursor)}
        except (TypeError, ValueError):
            raise NeedError(f"invalid cursor {cursor!r}") from None
    limit = max(1, min(int(limit or 100), EVENTS_MAX_LIMIT))
    rows = list(db.needs_events.find(q, {"_id": 0}).sort("seq", 1).limit(limit + 1))
    page = rows[:limit]
    return {"project": project, "events": page, "count": len(page), "has_more": len(rows) > limit,
            "next_cursor": str(page[-1]["seq"]) if page else (cursor or None)}


# ── renames (tools/rename.py) ──

def _renamed(rows: List[Dict[str, Any]], change: Callable[[Dict[str, str]], Dict[str, str]]) -> List[Dict[str, Any]]:
    """Rows with their agent/project changed; two that become the same agent keep the newest."""
    out: Dict[tuple, Dict[str, Any]] = {}
    for r in rows:
        r = {**r, **change({"agent": r["agent"], "project": r["project"]})}
        out[(r["agent"], r["project"], r.get("message_id"))] = r
    return list(out.values())


def _rename(db, query: Dict[str, Any], change: Callable[[Dict[str, str]], Dict[str, str]]) -> int:
    n = 0
    for d in list(db.needs.find(query)):
        n += db.needs.update_one({"_id": d["_id"]}, {"$set": {
            "requesters": _renamed(d["requesters"], change), "created_by": change(d["created_by"]),
            "outbox": _renamed(d["outbox"], change)}, "$inc": {"rev": 1}}).modified_count
    return n


def rename_agent(db, from_project: str, from_agent: str, to_project: str, to_agent: str) -> int:
    old, new = {"agent": from_agent, "project": from_project}, {"agent": to_agent, "project": to_project}
    return _rename(db, {"$or": [{"requesters": old}, {"created_by": old}]}, lambda a: new if a == old else a)


def rename_project(db, from_project: str, to_project: str) -> int:
    n = db.needs.update_many({"project": from_project},
                             {"$set": {"project": to_project}, "$inc": {"rev": 1}}).modified_count
    _rename(db, {"$or": [{"requesters.project": from_project}, {"created_by.project": from_project}]},
            lambda a: {**a, "project": to_project} if a["project"] == from_project else a)
    db.needs_events.update_many({"project": from_project}, {"$set": {"project": to_project}})
    if not db.needs_config.find_one({"scope": to_project}):
        db.needs_config.update_one({"scope": from_project}, {"$set": {"scope": to_project}})
    return n
