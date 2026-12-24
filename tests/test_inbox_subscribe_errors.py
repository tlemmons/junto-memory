"""A refused inbox subscribe must tell the client why.

MCP SDK 1.x releases after 1.30.0 turn any non-McpError exception from a
lowlevel handler into "Internal server error" (python-sdk #4187), so the
handler has to raise McpError. The wire test pins what a client receives.
"""

import asyncio

import pytest
from mcp.shared.exceptions import McpError
from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import AnyUrl

import shared_memory.tools.messaging as m


@pytest.fixture
def denied(monkeypatch):
    audits = []
    monkeypatch.setattr(m, "_check_inbox_authz", lambda p, a: (False, "not your inbox"))
    monkeypatch.setattr(m, "_resolve_caller_identity", lambda: None)
    monkeypatch.setattr(m, "log_audit", lambda action, **k: audits.append(action))
    monkeypatch.setattr(m, "inbox_subscriptions", {})
    return audits


CASES = [
    ("inbox://junto/other", "subscribe denied: not your inbox"),
    ("inbox://junto", "malformed inbox URI: inbox://junto"),
]


@pytest.mark.parametrize("uri,text", CASES)
def test_handler_raises_mcp_error(denied, uri, text):
    with pytest.raises(McpError) as e:
        asyncio.run(m._on_subscribe(uri))
    assert (e.value.error.code, e.value.error.message) == (0, text)
    assert m.inbox_subscriptions == {}


@pytest.mark.parametrize("uri,text", CASES)
def test_client_receives_reason(denied, uri, text):
    async def go():
        async with create_connected_server_and_client_session(m.mcp._mcp_server) as client:
            await client.subscribe_resource(AnyUrl(uri))

    with pytest.raises(BaseException) as e:
        asyncio.run(go())
    err = e.value
    while isinstance(err, BaseExceptionGroup):
        err = err.exceptions[0]
    assert isinstance(err, McpError)
    assert (err.error.code, err.error.message) == (0, text)


def test_denial_is_audited(denied):
    with pytest.raises(McpError):
        asyncio.run(m._on_subscribe("inbox://junto/other"))
    assert denied == ["inbox.subscribe.denied"]
