"""Session ids: opaque refs for listings, and a log of cross-connection use.

interface:session-auth-hardening-v0.

- `session_ref(sid)`: the label shown wherever a row describes a session. It is
  stable for one process and cannot be used, or reversed, as a session_id.
- `note_binding` / `observe`: remember which connection started (or rebound) a
  session, and write one `auth.session_mismatch` audit row per connection +
  session when a call uses a session from elsewhere without its key.

LOG ONLY: `observe` never refuses a call. Sharing a session across connections
is legitimate today (the inbox plugin and its agent; any reconnect after a
server restart). JUNTO_SESSION_BINDING=off disables the log.
"""

import asyncio
import hashlib
import hmac
import os
import secrets
from typing import Any, Dict, Optional, Set
from weakref import WeakKeyDictionary

from shared_memory.helpers import parse_timestamp, utc_now
from shared_memory.state import active_sessions

_REF_KEY = secrets.token_bytes(32)
_PROCESS_START = utc_now()

# MCP ServerSession -> session ids it started / already logged. Weak keys: a
# closed connection drops out by itself.
_started_here: "WeakKeyDictionary[Any, Set[str]]" = WeakKeyDictionary()
_logged: "WeakKeyDictionary[Any, Set[str]]" = WeakKeyDictionary()


def session_ref(session_id: Optional[str]) -> Optional[str]:
    """Opaque label for a session id (None stays None)."""
    if not session_id:
        return None
    return "ref_" + hmac.new(_REF_KEY, session_id.encode(), hashlib.sha256).hexdigest()[:12]


def work_doc_id(session_id: str) -> str:
    """Id of this session's work row. Random, so the row's id says nothing about the session id."""
    info = active_sessions[session_id]
    if not info.get("work_id"):
        info["work_id"] = f"work_{secrets.token_hex(8)}"
    return info["work_id"]


def names_live_session(doc_id: str) -> bool:
    """True for a doc id that embeds a live session id (work_<sid> rows written before work_doc_id)."""
    return doc_id.partition("_")[2] in active_sessions


def key_fingerprint(api_key: Optional[str]) -> Optional[str]:
    """Short hash kept on the session, to recognise the same key on a later call."""
    return hashlib.sha256(api_key.encode()).hexdigest()[:16] if api_key else None


def binding_log_enabled() -> bool:
    return os.getenv("JUNTO_SESSION_BINDING", "log").strip().lower() != "off"


def note_binding(transport: Any, session_id: str) -> None:
    """Record that this connection started or rebound session_id."""
    if transport is not None:
        _started_here.setdefault(transport, set()).add(session_id)


def classify(session_id: str, transport: Any, header_key: Optional[str]) -> str:
    """How this call relates to the session it names.

    own            this connection started it
    key            another connection, but it carries the session's own key
    other_session  a connection that started some other session
    unbound        a connection that started none
    """
    mine = _started_here.get(transport) or set()
    if session_id in mine:
        return "own"
    held = (active_sessions.get(session_id) or {}).get("key_fp")
    if held and header_key and hmac.compare_digest(held, key_fingerprint(header_key)):
        return "key"
    return "other_session" if mine else "unbound"


def _client_name(transport: Any) -> str:
    info = getattr(getattr(transport, "client_params", None), "clientInfo", None)
    return str(getattr(info, "name", "") or "")[:80]


def mismatch_details(session_id: str, transport: Any, tool: Optional[str], verdict: str) -> Dict[str, Any]:
    from shared_memory.auth import get_via_tunnel
    info = active_sessions.get(session_id) or {}
    started = parse_timestamp(info.get("started", ""))
    callers = [active_sessions[s] for s in (_started_here.get(transport) or ()) if s in active_sessions]
    return {
        "verdict": verdict,
        "tool": tool,
        "session_ref": session_ref(session_id),
        "session_role": info.get("role", "agent"),
        "keyed_session": bool(info.get("key_fp")),
        # Restored sessions lose their connection at a restart: expected noise.
        "started_before_restart": bool(started and started < _PROCESS_START),
        "client": _client_name(transport),
        "caller": sorted({f"{c.get('claude_instance')}@{c.get('project')}" for c in callers}),
        "via_tunnel": get_via_tunnel(),
    }


def _write(seen: Set[str], session_id: str, args: tuple) -> None:
    from shared_memory import audit
    try:
        audit.log_audit(*args)
    except Exception as e:  # noqa: BLE001 - telemetry
        seen.discard(session_id)  # try again on the next call
        print(f"[MCP] session-binding audit write failed (non-fatal): {e}")


def observe(session_id: Any, transport: Any, tool: Optional[str],
            api_key: Optional[str] = None) -> Optional[str]:
    """Log a cross-connection use once. Returns the verdict (None = nothing to judge).

    The insert runs in a worker thread: pymongo blocks for its whole selection
    timeout when Mongo is down, which would stall every agent.
    """
    if transport is None or not isinstance(session_id, str) or session_id not in active_sessions:
        return None
    from shared_memory.auth import get_header_api_key
    verdict = classify(session_id, transport, api_key or get_header_api_key())
    if verdict in ("own", "key"):
        return verdict
    seen = _logged.setdefault(transport, set())
    if session_id not in seen:
        seen.add(session_id)
        info = active_sessions[session_id]
        args = ("auth.session_mismatch", info.get("claude_instance", "unknown"),
                info.get("project", ""), mismatch_details(session_id, transport, tool, verdict))
        try:
            asyncio.get_running_loop().run_in_executor(None, _write, seen, session_id, args)
        except RuntimeError:  # no loop (sync caller)
            _write(seen, session_id, args)
    return verdict


def _current_transport() -> Any:
    from mcp.server.lowlevel.server import request_ctx
    try:
        return request_ctx.get().session
    except LookupError:
        return None


def build_call_tool_handler_with_session_binding(orig_handler):
    """Wrap an MCP CallToolRequest handler with the log-only observer."""

    async def wrapped(req):
        if binding_log_enabled():
            try:
                params = getattr(req, "params", None)
                args = getattr(params, "arguments", None)
                if isinstance(args, dict):
                    observe(args.get("session_id"), _current_transport(), getattr(params, "name", None))
            except Exception as e:  # noqa: BLE001 - telemetry must never fail a call
                print(f"[MCP] session-binding observe failed (non-fatal): {e}")
        return await orig_handler(req)

    return wrapped
