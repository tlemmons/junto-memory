"""Project-scoped admin keys on sync and the audit log
(interface:project-scope-enforcement-v0 R11, backlog_1d9338bf95b2)."""

import json

import pytest

import shared_memory.auth as auth
import shared_memory.clients as clients
from shared_memory import op_log
from shared_memory.state import active_sessions
from shared_memory.tools import admin
from shared_memory.tools import sync as sync_tool


def _resolve(row, dotted):
    for part in dotted.split("."):
        row = row.get(part) if isinstance(row, dict) else None
    return row


def _match(row, q):
    for k, v in q.items():
        if k == "$and":
            ok = all(_match(row, x) for x in v)
        elif k == "$or":
            ok = any(_match(row, x) for x in v)
        elif isinstance(v, dict):
            a = _resolve(row, k)
            checks = {"$in": lambda x, a=a: a in x, "$nin": lambda x, a=a: a not in x,
                      "$gt": lambda x, a=a: a is not None and a > x,
                      "$exists": lambda x, a=a: (a is not None) is x}
            ok = all(checks[op](x) for op, x in v.items())
        else:
            ok = _resolve(row, k) == v
        if not ok:
            return False
    return True


class _Cursor(list):
    def sort(self, key, direction=None):
        for k, d in reversed(key if isinstance(key, list) else [(key, direction)]):
            list.sort(self, key=lambda r: r.get(k), reverse=d < 0)
        return self

    def limit(self, n):
        return _Cursor(self[:n])


class _Coll:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def distinct(self, field):
        return sorted({r[field] for r in self.rows})

    def find(self, q=None, projection=None, **kw):
        return _Cursor(dict(r) for r in self.rows if _match(r, q or {}))

    def insert_one(self, doc, **kw):
        self.rows.append(doc)

    def find_one(self, q, projection=None, **kw):
        return next(iter(self.find(q)), None)


class _DB(dict):
    def __missing__(self, name):
        self[name] = _Coll()
        return self[name]

    __getattr__ = dict.__getitem__


def _op(seq, collection, op_type="learning.recorded", actor="alpha", origin="central", **payload):
    return {"_id": f"op{seq}", "seq": seq, "origin": origin, "intent_id": None,
            "actor": {"agent": "a", "project": actor}, "op_type": op_type,
            "ref": {"collection": collection, "doc_id": f"d{seq}"},
            "payload": payload, "schema_version": 1}


OPS = [
    _op(1, "proj_alpha"),
    _op(2, "proj_beta", actor="beta"),
    _op(3, "proj_beta"),                                        # alpha's agent writing into beta
    _op(4, "proj_alpha", actor="beta"),                         # beta's agent writing into alpha
    _op(5, "shared_patterns", actor="beta"),
    _op(6, "shared_patterns", "spec.updated", actor="beta", project="beta", content="secret"),
    _op(7, "messages", "message.sent", from_project="beta", to_project="alpha"),
    _op(8, "messages", "message.sent", from_project="beta", to_project="beta"),
    _op(9, "messages", "message.sent", from_project="alpha", to_project="beta"),
    _op(10, "locks", "lock.expired", actor=None),
    _op(11, "messages", "message.status_changed", status="done"),
]


@pytest.fixture
def db(monkeypatch):
    fake = _DB({op_log.OPLOG_COLLECTION: _Coll(OPS)})
    monkeypatch.setattr(auth, "AUTH_ENABLED", True)
    monkeypatch.setattr(sync_tool, "get_mongo", lambda: fake)
    monkeypatch.setattr(clients, "get_mongo", lambda: fake)
    for sid, allowed in (("s-sync-scoped", ["Alpha"]), ("s-sync-open", [])):
        active_sessions[sid] = {"claude_instance": "peer", "project": "alpha",
                                "role": "admin", "allowed_projects": allowed}
    yield fake
    active_sessions.pop("s-sync-scoped", None)
    active_sessions.pop("s-sync-open", None)


async def _pull(sid, **kw):
    return json.loads(await sync_tool.memory_sync_pull(sid, **kw))


@pytest.mark.asyncio
async def test_pull_without_projects_stays_in_scope(db):
    assert [o["seq"] for o in (await _pull("s-sync-scoped"))["ops"]] == [1, 4, 5, 7, 9]


@pytest.mark.asyncio
async def test_pull_projects_filter_narrows_but_never_widens(db):
    got = await _pull("s-sync-scoped", projects=["beta"])
    assert [o["seq"] for o in got["ops"]] == [4, 5]


@pytest.mark.asyncio
async def test_pull_paging_and_head_follow_the_scope(db):
    page = await _pull("s-sync-scoped", limit=2)
    assert (page["next_cursor"], page["has_more"]) == ({"central": 4}, {"central": True})
    head = await _pull("s-sync-scoped", head_only=True)
    assert head["next_cursor"] == {"central": 9}


@pytest.mark.asyncio
async def test_unscoped_pull_is_unchanged(db):
    assert len((await _pull("s-sync-open"))["ops"]) == len(OPS)


@pytest.mark.parametrize("op,denied", [
    (_op(1, "proj_alpha"), False),
    (_op(1, "proj_alpha", actor="beta"), False),
    (_op(1, "proj_beta"), True),
    (_op(1, "shared_patterns"), False),
    (_op(1, "shared_patterns", "spec.updated", project="beta"), True),
    (_op(1, "proj_alpha", "spec.updated", project="beta"), True),
    (_op(1, "spec_history"), True),
    (_op(1, "messages"), True),
    (_op(1, "proj_Alpha"), True),                                          # would fork proj_alpha
    (_op(1, "proj_"), True),
    (_op(1, "shared_work", "store.created", actor="beta"), True),          # labelled as beta's
    (_op(1, "proj_alpha", project=["alpha"]), True),
    (_op(1, "messages", "message.sent", from_project="alpha", to_project="beta", sent_by_human=True), True),
    (_op(1, "messages", "message.sent", from_project="alpha", to_project="beta"), False),
    (_op(1, "proj_alpha", "message.sent", from_project="beta", to_project="alpha"), True),
    (_op(1, "messages", "message.sent", to_project="alpha"), True),
    (_op(1, "messages", "message.status_changed", status="done"), True),   # unknown message
    (_op(2, "messages", "message.status_changed", status="done"), True),   # sets any field
    (_op(2, "messages", "message.status_changed", from_project="beta"), True),
    (_op(3, "messages", "message.status_changed", status="done"), True),
])
def test_push_scope_decision(db, op, denied):
    assert sync_tool._op_denied(active_sessions["s-sync-scoped"], op) is denied
    assert sync_tool._op_denied(active_sessions["s-sync-open"], op) is False
    assert sync_tool._op_denied(None, op) is False


@pytest.mark.asyncio
async def test_push_tool_rejects_before_applying(db, monkeypatch):
    applied = []

    async def fake_apply(db_, chroma, op):
        applied.append(op["_id"])
        return {"disposition": "applied"}

    async def fake_chroma():
        return object()

    monkeypatch.setattr(sync_tool, "_apply_op", fake_apply)
    monkeypatch.setattr(sync_tool, "get_chroma", fake_chroma)
    ops = [_op(1, "proj_beta", origin="peer"), _op(2, "proj_alpha", origin="peer")]
    out = json.loads(await sync_tool.memory_sync_push("s-sync-scoped", ops))
    assert "tenant isolation" in out["results"][0]["reason"]
    assert applied == ["op2"]
    assert [r["disposition"] for r in out["results"]] == ["rejected", "applied"]
    assert "op1" not in [r["_id"] for r in db[op_log.OPLOG_COLLECTION].rows if r["origin"] == "peer"]


@pytest.mark.asyncio
async def test_audit_log_shows_only_scoped_projects(db):
    db["audit_log"] = _Coll([{"timestamp": n, "event_type": "spec.updated", "project": p}
                             for n, p in enumerate(["Alpha", "beta", ""])])
    for sid, want in (("s-sync-scoped", ["Alpha"]), ("s-sync-open", ["", "beta", "Alpha"])):
        out = json.loads(await admin.memory_admin(sid, "audit_log"))
        assert [e["project"] for e in out["entries"]] == want


def test_push_refuses_a_legacy_history_row(db):
    op = _op(1, "shared_context", "spec.updated", project="alpha")
    op["ref"]["doc_id"] = "spec_history_api_x_1_0_0"
    assert sync_tool._op_denied(active_sessions["s-sync-scoped"], op) is True


@pytest.mark.asyncio
async def test_pull_masks_session_ids_for_scoped_keys_only(db):
    row = _op(1, "shared_patterns", actor="beta", from_session="gone_beta_0123456789abcdef",
              archived_by="s-sync-open", content="text")
    row["actor"]["session_id"] = "s-sync-open"
    db[op_log.OPLOG_COLLECTION] = _Coll([row])
    raw = await sync_tool.memory_sync_pull("s-sync-scoped")
    assert "s-sync-open" not in raw and "gone_beta" not in raw
    assert json.loads(raw)["ops"][0]["payload"]["content"] == "text"
    assert (await _pull("s-sync-open"))["ops"][0]["actor"]["session_id"] == "s-sync-open"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,args", [
    ("memory_batch_backlog", {"action": "update", "items": [{"item_id": "spec_history_x_1_0_0"}]}),
    ("memory_sync_pull", {"projects": ["beta"]}),
])
@pytest.mark.parametrize("as_text", [False, True])
async def test_list_sent_as_json_text_is_checked_too(db, tool, args, as_text):
    """FastMCP decodes JSON text after the wrapper ran: the wrapper must see the same list."""
    import shared_memory.tools  # noqa: F401  (registers the tools)
    from mcp import types as T
    from shared_memory.project_scope import build_call_tool_handler_with_project_scope

    reached = []

    async def inner(req):
        reached.append(req)
    if as_text:
        args = {k: json.dumps(v) if isinstance(v, list) else v for k, v in args.items()}
    out = await build_call_tool_handler_with_project_scope(inner)(T.CallToolRequest(
        method="tools/call",
        params=T.CallToolRequestParams(name=tool, arguments={"session_id": "s-sync-scoped", **args})))
    assert not reached and out.root.isError
