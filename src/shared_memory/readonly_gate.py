"""MCP-layer write gate for the readonly role (backlog_78166863fb4f).

auth.PERMISSIONS says readonly = query only, but the check was opt-in per
tool: only store / record_learning / skills / admin / sync / db called
require_auth. A readonly key could send messages, write backlog, define
specs, change status, verify, lock files and update work.

This wrapper is deny-by-default: a readonly session may call only the tools
in READONLY_ALLOWED_TOOLS. Any other tool, including one added later and not
listed here, is rejected. Other roles, keyless soft-auth sessions and
auth-disabled servers pass through untouched.

What READONLY_ALLOWED_TOOLS holds: tools that only read shared state, plus the
session's own lifecycle and self-telemetry (start/end session, heartbeat,
report_context, get_messages' read watermark). Multi-action tools that mix
reads and writes (memory_project, memory_guidelines, memory_checklist,
memory_job, ...) are denied whole: no readonly consumer needs them today.

Same layer as project_scope: inside session_alias (reads session_id after the
junto_session rename) and outside idle_park, so a rejected call never resets
an idle timer.
"""

from __future__ import annotations

from mcp import types as _mcp_types

READONLY_ALLOWED_TOOLS = frozenset({
    # session lifecycle + own telemetry
    "memory_start_session",
    "memory_end_session",
    "memory_heartbeat",
    "memory_report_context",
    "memory_get_messages",
    # reads
    "memory_query",
    "memory_search_global",
    "memory_get_by_id",
    "memory_get_spec",
    "memory_list_specs",
    "memory_list_backlog",
    "memory_find_function",
    "memory_get_enrichment_queue",
    "memory_get_skill",
    "memory_list_skills",
    "memory_export_skills",
    "memory_list_agents",
    "memory_get_agent_status",
    "memory_get_active_work",
    "memory_get_locks",
    "memory_list_projects",
    "memory_list_alerts",
    "memory_list_reminders",
    "memory_get_emission_stats",
    "memory_task_events",
    "memory_standup",
    "memory_health",
})


def readonly_denied(session_info, tool_name: str | None) -> bool:
    """True when this session is a readonly key calling a tool outside the allow-list."""
    from shared_memory.auth import AUTH_ENABLED

    if not AUTH_ENABLED or not session_info:
        return False
    if session_info.get("role") != "readonly":
        return False
    return tool_name not in READONLY_ALLOWED_TOOLS


def readonly_error(tool_name: str | None) -> str:
    """Rejection text (bare "ERROR:" so error_flag sets isError=True)."""
    return (
        f"ERROR: Permission denied: role 'readonly' cannot call '{tool_name}'. "
        "Readonly keys may only read (query, get_by_id, get_spec, list_* ...)."
    )


def _header_key_session():
    """{"role": ...} for this request's Bearer key, or None (no key / auth off / invalid)."""
    from shared_memory.auth import AUTH_ENABLED, get_header_api_key, validate_api_key

    if not AUTH_ENABLED:
        return None
    key = get_header_api_key()
    if not key:
        return None
    record = validate_api_key(key)
    return {"role": record["role"]} if record else None


def build_call_tool_handler_with_readonly_gate(orig_handler):
    """Wrap an MCP CallToolRequest handler so readonly keys cannot call write tools."""

    async def wrapped(req):
        params = getattr(req, "params", None)
        name = getattr(params, "name", None)
        args = getattr(params, "arguments", None)
        if args is None:
            args = {}
        if isinstance(args, dict):
            from shared_memory.state import active_sessions

            session_info = active_sessions.get(args.get("session_id") or "")
            if session_info is None and name not in READONLY_ALLOWED_TOOLS:
                # Sessionless call (memory_guidelines reads need no session_id,
                # or a bad id): fall back to the request's Bearer key, so a readonly
                # key can't reach a write tool just by omitting session_id.
                session_info = _header_key_session()
            if readonly_denied(session_info, name):
                return _mcp_types.ServerResult(_mcp_types.CallToolResult(
                    content=[_mcp_types.TextContent(type="text", text=readonly_error(name))],
                    isError=True,
                ))
        return await orig_handler(req)

    return wrapped
