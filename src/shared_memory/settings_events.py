"""Shared-settings versioning + change signal (interface:apron-junto-settings-v0 §2-3, project apron).

A host like Apron mirrors some Junto settings (a project's working_mode, an
agent's role_description and profile, incl. profile.lifecycle). Junto is the
record; this module keeps hosts in step. Generic and off by default: nothing is
pushed unless a session opts in with start_session(settings_signals=true).

  settings_version (int on projects / registered_agents rows)
      monotonic, bumped by every write through bump_project / bump_agent.
      A missing field reads as 0.
  settings_events (Mongo, no TTL)  — the SOURCE OF TRUTH for changes.
  notifications/junto/settings     — a HINT pushed after the write to every
      settings_signals session whose project matches the event.
  memory_project(action="settings_since", cursor) — catch-up read.

Compare-and-set: pass expected_version and the write lands only if the row is
still at that version (one atomic Mongo update filtered on the version).

Never an inbox message: settings never enter an agent's context. The event
write and the push are best-effort and never raise into the calling tool; the
row update itself is not best-effort (its result is returned).

Deviation from the 0.3.0 text (told to coordinator@apron): events live in their
own collection, not op_log. op_log is a closed, replicated catalog keyed per
origin; settings are per server. The cursor is opaque (a server-wide seq).
"""

import asyncio
import logging
import uuid
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

SETTINGS_METHOD = "notifications/junto/settings"
SETTINGS_EVENTS_MAX_LIMIT = 200

_indexed = False


def _ensure_indexes(db) -> None:
    global _indexed
    if _indexed:
        return
    db.settings_events.create_index([("project", 1), ("seq", 1)])
    _indexed = True


def _next_seq(db) -> int:
    """Server-wide monotonic event number (events in one millisecond keep order)."""
    from pymongo import ReturnDocument

    doc = db.settings_events_meta.find_one_and_update(
        {"_id": "seq"}, {"$inc": {"value": 1}}, upsert=True,
        return_document=ReturnDocument.AFTER)
    return int(doc["value"])


def _iso_z(dt) -> str:
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _version_filter(expected_version: Optional[int]) -> Dict[str, Any]:
    if expected_version is None:
        return {}
    v = int(expected_version)
    if v == 0:
        return {"$or": [{"settings_version": 0}, {"settings_version": {"$exists": False}}]}
    return {"settings_version": v}


def _bump(collection, base_filter: Dict[str, Any], set_fields: Dict[str, Any],
          expected_version: Optional[int]) -> Tuple[Optional[int], Optional[Dict[str, Any]]]:
    """Atomic $set + $inc settings_version. Returns (new_version, error_dict)."""
    from pymongo import ReturnDocument

    flt = {**base_filter, **_version_filter(expected_version)}
    doc = collection.find_one_and_update(
        flt, {"$set": set_fields, "$inc": {"settings_version": 1}},
        projection={"settings_version": 1}, return_document=ReturnDocument.AFTER)
    if doc is not None:
        return int(doc.get("settings_version") or 0), None
    current = collection.find_one(base_filter, {"settings_version": 1})
    if current is None:
        return None, {"error": "not found"}
    cur = int(current.get("settings_version") or 0)
    return None, {"error": (f"settings_version conflict: expected {expected_version}, "
                            f"current {cur}. Re-read and retry."),
                  "conflict": True, "current_version": cur}


def bump_project(db, project: str, set_fields: Dict[str, Any], fields: List[str],
                 by: Optional[str], expected_version: Optional[int] = None
                 ) -> Tuple[Optional[int], Optional[Dict[str, Any]]]:
    """Write project fields + bump its version; emit settings.changed on success."""
    version, err = _bump(db.projects, {"name": project}, set_fields, expected_version)
    if err is None:
        emit_settings_event(db, scope="project", project=project, agent=None,
                            fields=fields, version=version, by=by)
    return version, err


def bump_agent(db, project: str, agent: str, set_fields: Dict[str, Any], fields: List[str],
               by: Optional[str], expected_version: Optional[int] = None
               ) -> Tuple[Optional[int], Optional[Dict[str, Any]]]:
    """Write agent-row fields + bump its version; emit settings.changed on success."""
    version, err = _bump(db.registered_agents, {"project": project, "name": agent},
                         set_fields, expected_version)
    if err is None:
        emit_settings_event(db, scope="agent", project=project, agent=agent,
                            fields=fields, version=version, by=by)
    return version, err


def emit_settings_event(db, *, scope: str, project: str, agent: Optional[str],
                        fields: List[str], version: int, by: Optional[str]
                        ) -> Optional[Dict[str, Any]]:
    """Write one settings event, then schedule its push. Best-effort."""
    if db is None or not project or not fields:
        return None
    try:
        from shared_memory.helpers import utc_now

        _ensure_indexes(db)
        now = utc_now()
        ev = {
            "event_id": f"se_{uuid.uuid4().hex[:16]}",
            "seq": _next_seq(db),
            "event": "settings.changed",
            "scope": scope,
            "project": project,
            "agent": agent,
            "fields": sorted(set(fields)),
            "version": version,
            "by": by or None,
            "at": _iso_z(now),
        }
        db.settings_events.insert_one({**ev, "_id": ev["event_id"], "at_dt": now})
    except Exception as e:  # noqa: BLE001
        log.warning("settings_events: write failed (%s %s %s): %s", scope, project, agent, e)
        return None
    try:
        asyncio.get_running_loop().create_task(_push(ev))
    except RuntimeError:
        pass  # no running loop (sync test / script): the row is still the truth
    return ev


def _signal_sessions(project: str, flag: str = "settings_signals") -> list:
    """MCP sessions that opted in with `flag` at start_session and belong to `project`."""
    from shared_memory.helpers import normalize_project
    from shared_memory.state import active_sessions, mcp_session_to_app
    from shared_memory.tools.messaging import inbox_subscriptions

    seen, out = set(), []
    for subs in list(inbox_subscriptions.values()):
        for s in list(subs):
            if id(s) in seen:
                continue
            seen.add(id(s))
            info = active_sessions.get(mcp_session_to_app.get(s) or "", {})
            if info.get(flag) and normalize_project(info.get("project") or "") == project:
                out.append(s)
    return out


async def _push(ev: Dict[str, Any], method: str = SETTINGS_METHOD, flag: str = "settings_signals") -> None:
    """Push the hint to opted-in sessions of the event's project. Best-effort."""
    try:
        from mcp.shared.message import SessionMessage
        from mcp.types import JSONRPCMessage, JSONRPCNotification

        from shared_memory.config import NOTIFY_SEND_TIMEOUT

        for s in _signal_sessions(ev["project"], flag):
            notif = JSONRPCNotification(jsonrpc="2.0", method=method, params=ev)
            try:
                await asyncio.wait_for(
                    s.send_message(SessionMessage(message=JSONRPCMessage(notif))),
                    timeout=NOTIFY_SEND_TIMEOUT)
            except Exception as e:  # noqa: BLE001 — dead stream; inbox path prunes it
                log.debug("settings_events: push failed for %s: %s", ev["event_id"], e)
    except Exception as e:  # noqa: BLE001
        log.warning("settings_events: push setup failed: %s", e)


def list_settings_events(db, project: str, cursor: Optional[str] = None,
                         limit: int = 100) -> Dict[str, Any]:
    """Catch-up read for one project, ascending by seq (write order).

    `cursor` is the opaque next_cursor of a previous call (today the last
    event's seq as a string; treat it as opaque). No cursor = from the
    beginning. The reply always carries next_cursor (the last row's, or the
    input cursor when empty) so a host can store it and poll from there.
    """
    limit = max(1, min(int(limit or 100), SETTINGS_EVENTS_MAX_LIMIT))
    q: Dict[str, Any] = {"project": project}
    if cursor:
        try:
            q["seq"] = {"$gt": int(cursor)}
        except (TypeError, ValueError):
            return {"error": f"invalid cursor {cursor!r}"}
    rows = list(db.settings_events.find(q, {"_id": 0, "at_dt": 0})
                .sort([("seq", 1)]).limit(limit + 1))
    has_more = len(rows) > limit
    rows = rows[:limit]
    return {
        "project": project,
        "events": rows,
        "count": len(rows),
        "has_more": has_more,
        "next_cursor": str(rows[-1]["seq"]) if rows else (cursor or None),
    }


__all__ = [
    "SETTINGS_METHOD", "bump_project", "bump_agent", "emit_settings_event",
    "list_settings_events",
]
