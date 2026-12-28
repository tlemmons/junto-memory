"""interface:session-auth-hardening-v0: refs in listings, guideline write
checks, and the log-only cross-connection observer."""

import asyncio
import json
import time

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

import shared_memory.tools  # noqa: F401 - registers the tools
from shared_memory import app, audit, auth, helpers
from shared_memory import session_binding as sb
from shared_memory.state import active_sessions, active_signals, file_locks
from shared_memory.tools import admin, guidelines, locking, query

NOW = "2099-01-01T00:00:00+00:00"


class _Transport:
    pass


class _Col:
    def __init__(self, rows=()):
        self.rows = [dict(r, _id=i) for i, r in enumerate(rows)]

    def find(self, q=None, *_a):
        return [r for r in self.rows if all(r.get(k) == v for k, v in (q or {}).items() if not isinstance(v, dict))]

    def find_one(self, q, *_a):
        return next(iter(self.find(q)), None)

    def update_one(self, q, update, upsert=False):
        row = self.find_one(q)
        if row is None:
            row = dict(q, _id=len(self.rows))
            self.rows.append(row)
        row.update(update["$set"])

    def delete_one(self, q):
        before = len(self.rows)
        self.rows = [r for r in self.rows if r["_id"] != q["_id"]]
        return type("R", (), {"deleted_count": before - len(self.rows)})()


class _DB:
    def __init__(self, rules=(), projects=()):
        self.guidelines, self.projects = _Col(rules), _Col(projects)


def _sess(name, project="junto", role="agent", **kw):
    return {"claude_instance": name, "project": project, "task": "t", "role": role, "allowed_projects": [],
            "started": NOW, "last_activity": NOW, **kw}


@pytest.fixture(autouse=True)
def rows(monkeypatch):
    out = []
    monkeypatch.setattr(auth, "AUTH_ENABLED", True)
    monkeypatch.setattr(audit, "log_audit", lambda *a, **k: out.append(a))
    monkeypatch.delenv("JUNTO_SESSION_BINDING", raising=False)
    for d in (active_sessions, active_signals, file_locks):
        d.clear()
    active_sessions["junto_memory_aaaa"] = _sess("memory", role="owner", key_fp=sb.key_fingerprint("smk_own"))
    active_sessions["nimbus_amy_bbbb"] = _sess("amy", "nimbus")
    yield out
    for d in (active_sessions, active_signals, file_locks):
        d.clear()


# ── refs ──

def test_ref_is_stable_and_not_a_session():
    a = sb.session_ref("junto_memory_aaaa")
    assert a == sb.session_ref("junto_memory_aaaa") != sb.session_ref("nimbus_amy_bbbb")
    assert helpers.require_session(a).startswith("ERROR")
    assert sb.session_ref(None) is None


async def test_listings_never_carry_another_sessions_id(monkeypatch):
    other, me = "junto_memory_aaaa", "nimbus_amy_bbbb"
    file_locks["/a"] = {"session_id": other, "claude_instance": "memory", "locked_at": NOW}
    active_signals["done"] = {"from_session": other, "from_claude": "memory", "timestamp": NOW, "details": ""}
    active_sessions[other]["blocked_by"] = "amy"

    async def _chroma():
        return object()
    monkeypatch.setattr(query, "get_chroma", _chroma)
    monkeypatch.setattr(query, "get_shared_collection", _shared_empty)
    work = json.loads(await query.memory_get_active_work(me))
    assert work["currently_active"][0]["session_ref"] == sb.session_ref(other)
    assert work["recent_signals"][0]["session_ref"] == sb.session_ref(other)
    out = [work, json.loads(await locking.memory_get_locks(me)),
           json.loads(await locking.memory_lock_files(me, ["/a"], "x")),
           helpers.get_relevant_locks_for_session(me, "nimbus"), helpers.get_blocking_others("amy")]
    assert out[2]["conflicts"] and out[3] and out[4]
    assert other not in json.dumps(out)


async def _shared_empty(*_a, **_k):
    class C:
        async def get(self, **_k):
            return {"documents": [], "metadatas": []}
    return C()


async def test_audit_log_masks_ids(monkeypatch):
    class Cur(list):
        def sort(self, *_a):
            return self

        def limit(self, _n):
            return self

    class Log:
        def find(self, *_a):
            return Cur([{"event_type": "x", "session_id": "nimbus_amy_bbbb"}])
    monkeypatch.setattr("shared_memory.clients.get_mongo", lambda: type("D", (), {"audit_log": Log()})())
    out = await admin.memory_admin("junto_memory_aaaa", action="audit_log")
    assert "nimbus_amy_bbbb" not in out and sb.session_ref("nimbus_amy_bbbb") in out


# ── guideline writes ──

async def _set(monkeypatch, db, sid, scope, **kw):
    monkeypatch.setattr(guidelines, "get_mongo", lambda: db)

    async def _check(*_a, **_k):
        return {"status": "clear"}
    monkeypatch.setattr("shared_memory.guideline_conflicts.check_rule", _check)
    return json.loads(await guidelines.memory_guidelines("set", name="r", rule="x", scope=scope, session_id=sid, **kw))


@pytest.mark.parametrize("sid,scope,ok", [
    (None, "nimbus", False), ("made_up", "nimbus", False),
    ("nimbus_amy_bbbb", "nimbus", True), ("nimbus_amy_bbbb", "sage", False),
    ("nimbus_amy_bbbb", "ha", True),  # project admin there
    ("nimbus_amy_bbbb", "role:qa", False), ("junto_memory_aaaa", "sage", True),
    ("junto_memory_aaaa", "role:qa", True), ("s_ro", "nimbus", False), ("s_scoped", "sage", False),
])
async def test_who_may_set(monkeypatch, rows, sid, scope, ok):
    active_sessions["s_ro"] = _sess("ro", "nimbus", role="readonly")
    active_sessions["s_scoped"] = _sess("boss", "nimbus", role="admin", allowed_projects=["nimbus"])
    from shared_memory import roles
    monkeypatch.setattr(roles, "load_registry", lambda _db: {"qa": {"name": "qa", "aliases": []}})
    monkeypatch.setattr(roles, "parse_scope", lambda s, *_a, **_k: tuple(s.split(":")))
    db = _DB(projects=[{"name": "ha", "admins": ["amy"]}])
    out = await _set(monkeypatch, db, sid, scope)
    assert (out.get("status") == "created") is ok, out
    assert bool(db.guidelines.rows) is ok
    if ok:
        who = active_sessions[sid]["claude_instance"]
        assert db.guidelines.rows[0]["updated_by"] == who
        assert rows[-1][:3] == ("guideline.created", who, scope)


async def test_delete_checks_the_rows_own_scope(monkeypatch):
    db = _DB([{"name": "r", "scope": "sage", "rule": "x"}])
    monkeypatch.setattr(guidelines, "get_mongo", lambda: db)
    for sid in (None, "nimbus_amy_bbbb"):  # no scope passed: resolved to the sage row
        out = json.loads(await guidelines.memory_guidelines("delete", name="r", session_id=sid))
        assert out["rejected"] and db.guidelines.rows
    out = json.loads(await guidelines.memory_guidelines("delete", name="r", session_id="junto_memory_aaaa"))
    assert out["status"] == "deleted" and not db.guidelines.rows


# ── observer ──

def test_verdicts():
    mine, stranger = _Transport(), _Transport()
    sid = "junto_memory_aaaa"
    sb.note_binding(mine, sid)
    assert sb.classify(sid, mine, None) == "own"
    assert sb.classify(sid, stranger, None) == "unbound"
    assert sb.classify(sid, stranger, "smk_own") == "key"
    assert sb.classify(sid, stranger, "smk_other") == "unbound"
    assert sb.classify("nimbus_amy_bbbb", mine, None) == "other_session"
    # A keyless session is never matched by a key.
    assert sb.classify("nimbus_amy_bbbb", stranger, "smk_own") == "unbound"


def test_logged_once_per_connection_without_the_raw_id(rows):
    t = _Transport()
    for _ in range(3):
        assert sb.observe("junto_memory_aaaa", t, "memory_admin") == "unbound"
    assert len(rows) == 1
    event, actor, project, details = rows[0]
    assert (event, actor, project) == ("auth.session_mismatch", "memory", "junto")
    assert details["session_role"] == "owner" and details["tool"] == "memory_admin"
    assert "junto_memory_aaaa" not in json.dumps(details)
    assert sb.observe("made_up", t, "x") is None


async def test_two_real_connections_log_but_are_served(rows, monkeypatch):
    server = app.mcp._mcp_server
    args = {"session_id": "nimbus_amy_bbbb"}
    async with create_connected_server_and_client_session(server) as one, \
            create_connected_server_and_client_session(server) as two:
        res = await one.call_tool("memory_get_locks", args)
        await _settle()
        assert not res.isError and len(rows) == 1
        await one.call_tool("memory_get_locks", args)
        await _settle()
        assert len(rows) == 1
        res = await two.call_tool("memory_get_locks", args)
        await _settle()
        assert not res.isError and len(rows) == 2
        monkeypatch.setenv("JUNTO_SESSION_BINDING", "off")
        async with create_connected_server_and_client_session(server) as three:
            await three.call_tool("memory_get_locks", args)
        await _settle()
        assert len(rows) == 2


async def _settle():
    await asyncio.sleep(0.05)  # the audit row is written in a worker thread


async def test_a_slow_audit_write_never_blocks_and_a_failed_one_is_retried(monkeypatch):
    calls = []

    def slow_then_fail(*_a, **_k):
        calls.append(1)
        time.sleep(0.3)
        raise RuntimeError("mongo down")
    monkeypatch.setattr(audit, "log_audit", slow_then_fail)
    t, t0 = _Transport(), time.monotonic()
    sb.observe("nimbus_amy_bbbb", t, "x")
    assert time.monotonic() - t0 < 0.1
    await asyncio.sleep(0.5)
    sb.observe("nimbus_amy_bbbb", t, "x")
    await asyncio.sleep(0.5)
    assert len(calls) == 2


def test_rebind_compares_the_key_it_was_given(rows):
    assert sb.observe("junto_memory_aaaa", _Transport(), "rebind", "smk_own") == "key"
    assert sb.observe("junto_memory_aaaa", _Transport(), "rebind", "smk_other") == "unbound"
    assert len(rows) == 1


# ── ids that used to give a session away ──

async def test_get_by_id_prefix_never_reveals_a_live_session(monkeypatch):
    store = {}

    class Work:
        name = "shared_work"

        async def upsert(self, ids, documents, metadatas):
            store[ids[0]] = (documents[0], metadatas[0])

        async def get(self, ids=None, include=None, **_k):
            hit = [i for i in store if ids is None or i in ids]
            return {"ids": hit, "documents": [store[i][0] for i in hit], "metadatas": [store[i][1] for i in hit]}

        async def update(self, **_k):
            pass

    class Chroma:
        async def list_collections(self):
            return [Work()]

    async def _chroma():
        return Chroma()

    async def _work(*_a, **_k):
        return Work()
    from shared_memory.tools import lifecycle
    for m in (lifecycle, query):
        monkeypatch.setattr(m, "get_chroma", _chroma)
        monkeypatch.setattr(m, "get_shared_collection", _work)
    monkeypatch.setattr(query, "get_mongo", lambda: None)
    victim = "junto_memory_aaaa"
    await lifecycle.memory_update_work(victim, title="t", status="in_progress")
    await lifecycle.memory_update_work(victim, title="t2", status="in_progress")
    assert len(store) == 1 and victim not in next(iter(store))
    store["work_" + victim] = ("t", {"title": "written before the fix"})
    out = await query.memory_get_by_id("nimbus_amy_bbbb", "work_junto_memory")
    assert victim not in out and json.loads(out)["found"] is False


def test_backlog_page_sessions_are_random_readonly_and_not_persisted():
    from shared_memory import backlog_ui, session_persist
    reader = backlog_ui._reader()
    writer = backlog_ui._writer({"name": "tom", "via": "key", "role": "owner"}, None)
    assert reader == backlog_ui._reader() != writer
    assert active_sessions[reader]["role"] == "readonly"
    for sid in (reader, writer):
        assert len(sid.rsplit("_", 1)[1]) == 32
        assert not session_persist._persistable(active_sessions[sid])
    assert "web_backlog_reader" not in active_sessions


def test_old_fixed_page_sessions_are_not_restored():
    from shared_memory import session_persist

    class DB(dict):
        def __missing__(self, _k):
            return _Col([])
    col = _Col([])
    col.rows = [{"_id": "web_backlog_reader", "info": _sess("backlog-web", role="owner")},
                {"_id": "nimbus_bob_cccc", "info": _sess("bob", "nimbus")}]
    assert session_persist.restore_once(DB({session_persist.COLLECTION: col})) == 1
    assert "web_backlog_reader" not in active_sessions and "nimbus_bob_cccc" in active_sessions


async def test_a_logging_failure_never_fails_the_call(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("mongo down")
    monkeypatch.setattr(audit, "log_audit", boom)
    async with create_connected_server_and_client_session(app.mcp._mcp_server) as c:
        res = await c.call_tool("memory_get_locks", {"session_id": "nimbus_amy_bbbb"})
    assert not res.isError
