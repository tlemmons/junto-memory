"""memory_db project scoping (interface:memory-db-project-scope-v0, Tom 2026-12-10).

Pins: with auth on, a database is usable only by owner/admin or by a session
whose OWN project is one of the database's PROJECTS; a database with no
projects is owner/admin only; list is filtered; a denied name gets the same
error as a missing one (no name leak); auth off stays open.
"""

import json

import pytest

import shared_memory.auth as auth_mod
from shared_memory.state import active_sessions
from shared_memory.tools import database as db_mod


def _cfg(projects):
    return {"type": "mysql", "host": "192.0.2.1", "port": 3306, "database": "d",
            "user": "u", "password": "x", "read_only": True,
            "query_timeout": 30, "max_rows": 100, "projects": projects}


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setattr(db_mod, "DB_REGISTRY", {
        "nimbus_db": _cfg(["nimbus"]),
        "acct_db": _cfg(["accounting"]),
        "shared_db": _cfg(["nimbus", "accounting"]),
        "global_db": _cfg([]),
    })
    monkeypatch.setattr(db_mod, "_get_db_connection",
                        lambda name: (None, "connection stubbed"))


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setattr(auth_mod, "AUTH_ENABLED", True)


@pytest.fixture
def audit(monkeypatch):
    events = []
    import shared_memory.audit as audit_mod
    monkeypatch.setattr(audit_mod, "log_audit",
                        lambda et, actor, project="", details=None, session_id="":
                        events.append((et, details or {})))
    return events


def _session(sid, project, role="agent", allowed=None):
    active_sessions[sid] = {"claude_instance": "t", "project": project,
                            "role": role, "allowed_projects": allowed or []}
    return sid


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    for k in [k for k in active_sessions if k.startswith("s-dbscope")]:
        active_sessions.pop(k, None)


async def _list(sid):
    return {d["name"] for d in json.loads(await db_mod.memory_db(sid, "list"))["databases"]}


@pytest.mark.asyncio
async def test_agent_sees_only_own_project_dbs(registry, auth_on):
    sid = _session("s-dbscope-1", "nimbus")
    assert await _list(sid) == {"nimbus_db", "shared_db"}


@pytest.mark.asyncio
async def test_project_name_is_normalized(registry, auth_on):
    sid = _session("s-dbscope-1n", "Nimbus")
    assert await _list(sid) == {"nimbus_db", "shared_db"}


@pytest.mark.asyncio
async def test_owner_and_admin_see_everything_incl_global(registry, auth_on):
    for role in ("owner", "admin"):
        sid = _session(f"s-dbscope-{role}", "junto", role=role)
        assert await _list(sid) == {"nimbus_db", "acct_db", "shared_db", "global_db"}


@pytest.mark.asyncio
async def test_global_db_denied_to_agent_and_user(registry, auth_on, audit):
    for role in ("agent", "user"):
        sid = _session(f"s-dbscope-g-{role}", "nimbus", role=role)
        out = json.loads(await db_mod.memory_db(sid, "query", database="global_db",
                                                query="SELECT 1"))
        assert out["error"].startswith("Access denied")
        assert "global_db" not in out["available"]
    assert [e for e, _ in audit] == ["db.access_denied", "db.access_denied"]


@pytest.mark.asyncio
async def test_other_projects_db_denied_same_as_missing(registry, auth_on, audit):
    sid = _session("s-dbscope-2", "nimbus")
    denied = json.loads(await db_mod.memory_db(sid, "schema", database="acct_db"))
    missing = json.loads(await db_mod.memory_db(sid, "schema", database="nope_db"))
    assert denied["error"].replace("acct_db", "X") == missing["error"].replace("nope_db", "X")
    assert set(denied["available"]) == {"nimbus_db", "shared_db"}
    assert len(audit) == 1  # only the real-but-denied one is audited


@pytest.mark.asyncio
async def test_allowed_db_reaches_connection(registry, auth_on):
    sid = _session("s-dbscope-3", "accounting")
    out = await db_mod.memory_db(sid, "schema", database="acct_db")
    assert "connection stubbed" in out


@pytest.mark.asyncio
async def test_readonly_role_denied(registry, auth_on):
    sid = _session("s-dbscope-4", "nimbus", role="readonly")
    assert await _list(sid) == set()


@pytest.mark.asyncio
async def test_key_scope_must_cover_session_project(registry, auth_on):
    # Defensive: a session whose key scope excludes its own project gets nothing.
    sid = _session("s-dbscope-5", "nimbus", allowed=["accounting"])
    assert await _list(sid) == set()


@pytest.mark.asyncio
async def test_auth_off_stays_open(registry, monkeypatch):
    monkeypatch.setattr(auth_mod, "AUTH_ENABLED", False)
    sid = _session("s-dbscope-6", "nimbus")
    assert await _list(sid) == {"nimbus_db", "acct_db", "shared_db", "global_db"}


def test_projects_env_parsed(monkeypatch):
    monkeypatch.setenv("DB_SCOPETEST_TYPE", "mysql")
    monkeypatch.setenv("DB_SCOPETEST_PROJECTS", " nimbus , accounting,")
    from shared_memory.config import DB_REGISTRY, _build_db_registry
    _build_db_registry()
    try:
        assert DB_REGISTRY["scopetest"]["projects"] == ["nimbus", "accounting"]
    finally:
        DB_REGISTRY.pop("scopetest", None)
