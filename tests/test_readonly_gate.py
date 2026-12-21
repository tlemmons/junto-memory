"""Readonly role write gate (backlog_78166863fb4f).

A readonly key may call only READONLY_ALLOWED_TOOLS; every other tool,
including a tool added later, is rejected. Other roles, keyless sessions and
auth-disabled servers are unchanged. A sessionless call falls back to the
request's Bearer key.
"""

import ast
import glob
from types import SimpleNamespace

import pytest
from mcp import types

import shared_memory.auth as auth
import shared_memory.readonly_gate as gate
from shared_memory.state import active_sessions

RO = {"claude_instance": "brain", "project": "sage", "role": "readonly",
      "allowed_projects": [], "last_activity": "2099-01-01T00:00:00+00:00",
      "task": "", "started": "2099-01-01T00:00:00+00:00"}

WRITE_TOOLS = [
    "memory_send_message", "memory_add_backlog_item", "memory_update_backlog_item",
    "memory_complete_backlog_item", "memory_define_spec", "memory_change_status",
    "memory_verify", "memory_lock_files", "memory_unlock_files", "memory_update_work",
    "memory_store", "memory_record_learning", "memory_register_function",
    "memory_acknowledge_message", "memory_set_reminder", "memory_guidelines",
    "memory_project", "memory_admin", "memory_db", "memory_update_tags",
    "memory_archive_by_tag", "memory_brand_new_tool",
]
READ_TOOLS = ["memory_query", "memory_get_by_id", "memory_get_spec", "memory_list_specs",
              "memory_list_backlog", "memory_search_global", "memory_end_session",
              "memory_get_messages", "memory_heartbeat"]


@pytest.fixture
def sessions(monkeypatch):
    monkeypatch.setattr(auth, "AUTH_ENABLED", True)
    active_sessions["s_ro"] = dict(RO)
    active_sessions["s_agent"] = dict(RO, role="agent", claude_instance="amy")
    yield
    for k in ("s_ro", "s_agent"):
        active_sessions.pop(k, None)


def _req(name, args):
    return SimpleNamespace(params=SimpleNamespace(name=name, arguments=args))


async def _call(name, args):
    seen = {}

    async def inner(req):
        seen["called"] = True
        return "ok"
    out = await gate.build_call_tool_handler_with_readonly_gate(inner)(_req(name, args))
    return out, seen.get("called", False)


def _rejected(out):
    root = getattr(out, "root", None)
    return (isinstance(root, types.CallToolResult) and root.isError
            and root.content[0].text.startswith("ERROR: Permission denied: role 'readonly'"))


@pytest.mark.parametrize("tool", WRITE_TOOLS)
async def test_readonly_rejected_on_write_tools(sessions, tool):
    out, called = await _call(tool, {"session_id": "s_ro"})
    assert _rejected(out) and not called


@pytest.mark.parametrize("tool", READ_TOOLS)
async def test_readonly_allowed_on_read_tools(sessions, tool):
    out, called = await _call(tool, {"session_id": "s_ro"})
    assert called and out == "ok"


async def test_other_roles_untouched(sessions):
    out, called = await _call("memory_send_message", {"session_id": "s_agent"})
    assert called and out == "ok"


async def test_auth_disabled_untouched(sessions, monkeypatch):
    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    out, called = await _call("memory_define_spec", {"session_id": "s_ro"})
    assert called and out == "ok"


async def test_unknown_session_without_key_passes_through(sessions, monkeypatch):
    monkeypatch.setattr(auth, "get_header_api_key", lambda: None)
    out, called = await _call("memory_define_spec", {"session_id": "nope"})
    assert called and out == "ok"


async def test_sessionless_call_uses_bearer_key(sessions, monkeypatch):
    monkeypatch.setattr(auth, "get_header_api_key", lambda: "smk_x")
    monkeypatch.setattr(auth, "validate_api_key", lambda k: {"role": "readonly"})
    out, called = await _call("memory_guidelines", {})
    assert _rejected(out) and not called
    out, called = await _call("memory_guidelines", None)
    assert _rejected(out) and not called
    monkeypatch.setattr(auth, "validate_api_key", lambda k: {"role": "agent"})
    out, called = await _call("memory_guidelines", {})
    assert called


def test_allow_list_names_are_real_tools():
    """A renamed tool would silently drop out of the allow-list; catch that."""
    names = set()
    for f in glob.glob("src/shared_memory/tools/*.py"):
        for n in ast.walk(ast.parse(open(f).read())):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("memory_"):
                names.add(n.name)
    assert gate.READONLY_ALLOWED_TOOLS <= names, gate.READONLY_ALLOWED_TOOLS - names
