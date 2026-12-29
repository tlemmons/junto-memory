"""Needs list (interface:needs-list-v0): authority, state changes, delivery, scope."""

import json
import os
import uuid
from datetime import timedelta

import pytest

import shared_memory.auth as auth
import shared_memory.clients as clients
from shared_memory import needs, needs_ui, settings_events, ui_auth
from shared_memory.helpers import utc_now
from shared_memory.state import active_sessions
from shared_memory.tools import messaging, needs_api, sync

A = {"agent": "a1", "project": "alpha"}
B = {"agent": "b1", "project": "beta"}


@pytest.fixture
def db(monkeypatch):
    url = os.environ.get("JUNTO_TEST_MONGO_URL")
    if not url:
        pytest.skip("JUNTO_TEST_MONGO_URL not set (use a throwaway mongo, not production)")
    from pymongo import MongoClient
    client = MongoClient(url, serverSelectionTimeoutMS=3000)
    try:
        client.admin.command("ping")
    except Exception:
        pytest.skip("test mongo unreachable")
    d = client[f"test_needs_{uuid.uuid4().hex[:8]}"]
    for mod in (clients, needs_api):
        monkeypatch.setattr(mod, "get_mongo", lambda: d)
    monkeypatch.setattr(needs, "log_audit", lambda *a, **k: None)
    monkeypatch.setattr(ui_auth, "_indexes_done", False)
    d.ui_users.insert_one({"_id": "tom", "role": "owner", "projects": []})
    needs.set_config_value(d, "alpha", "needs_enabled", True, "t")
    needs.set_config_value(d, "alpha", "needs_approve_enabled", True, "t")
    yield d
    client.drop_database(d.name)
    client.close()


@pytest.fixture
def pushed(monkeypatch):
    out = []

    async def fake(project, agent, packet=None):
        out.append((project, agent, packet))
    monkeypatch.setattr(messaging, "_notify_inbox_for_send", fake)
    return out


@pytest.fixture
def sessions():
    added = []

    def new(sid, agent="a1", project="alpha", role="agent", allowed=None, **extra):
        active_sessions[sid] = {"project": project, "claude_instance": agent, "role": role,
                                "allowed_projects": allowed or [], **extra}
        added.append(sid)
        return sid
    yield new
    for sid in added:
        active_sessions.pop(sid, None)


def _add(db, kind="do", me=A, title="Tap the test tag", **raw):
    return needs.add(db, me, "alpha", kind, {"title": title, **raw}, raw.pop("dedup_key", None))["item"]


def _say(db, item, action, **kw):
    version = kw.pop("text_version", item["text_version"])
    return needs.human_answer(db, "tom", item["id"], {"action": action, "text_version": version, **kw})


def _age(db, need_id, **delta):
    """Move an answer and its outbox rows into the past."""
    past = utc_now() - timedelta(**delta)
    db.needs.update_one({"_id": need_id, "answer": {"$ne": None}}, {"$set": {"answer.at": past}})
    db.needs.update_one({"_id": need_id, "approval": {"$ne": None}}, {"$set": {"approval.at": past}})
    db.needs.update_one({"_id": need_id}, {"$set": {"outbox.$[].at": past}})


def _outbox(db):
    return [r for d in db.needs.find({}) for r in d["outbox"]]


def _refused(match, fn, *a, **k):
    with pytest.raises(needs.NeedError, match=match):
        fn(*a, **k)


# ── adding ──

def test_off_by_default_and_approve_has_its_own_switch(db):
    _refused("is off", needs.add, db, A, "beta", "do", {"title": "x"})
    needs.set_config_value(db, "alpha", "needs_approve_enabled", False, "t")
    _refused("approve items are off", _add, db, "approve")
    assert _add(db)["state"] == "waiting"


def test_approve_needs_a_human_login_that_covers_the_project(db):
    db.ui_users.update_one({"_id": "tom"}, {"$set": {"projects": ["beta"]}})
    _refused("no human login", _add, db, "approve")
    db.ui_users.update_one({"_id": "tom"}, {"$set": {"projects": [], "disabled": True}})
    _refused("no human login", _add, db, "approve")


def test_dedup_joins_but_never_for_approve(db):
    first = needs.add(db, A, "alpha", "do", {"title": "Plug it in"}, "plug")
    again = needs.add(db, B, "alpha", "do", {"title": "Plug in the box"}, "plug")
    assert again["joined"] and again["item"]["id"] == first["item"]["id"]
    assert again["item"]["requesters"] == [A, B]
    one = needs.add(db, A, "alpha", "approve", {"title": "Drop table"}, "drop")["item"]
    two = needs.add(db, B, "alpha", "approve", {"title": "Drop table"}, "drop")
    assert not two["joined"] and two["item"]["id"] != one["id"]
    assert two["similar"][0]["id"] == one["id"]
    _refused("can't be joined", needs.join, db, B, one["id"])


def test_field_checks_and_redaction(db):
    for bad in ("javascript:alert(1)", " java\nscript:alert(1)", "data:text/html,x"):
        _refused("link must be", _add, db, links=[bad])
    assert _add(db, links=["https://x.test/a:b", "backlog_12"])["links"][1] == "backlog_12"
    _refused("title is required", _add, db, title=" ")
    _refused("not found in project", _add, db, after={"ids": ["need_nope"]})
    _refused("ISO date", _add, db, deadline="soon")
    out = needs.add(db, A, "alpha", "do", {"title": "x", "steps": "key AKIAABCDEFGHIJKLMNOP"})
    assert "AKIA" not in json.dumps(out) and out["redacted"]


# ── human answers ──

def test_actions_follow_the_kind(db):
    do, dec, app = _add(db), _add(db, "decide", options=["red", "blue"]), _add(db, "approve")
    _refused("doesn't apply", _say, db, do, "approve")
    _refused("doesn't apply", _say, db, app, "done")
    _refused("doesn't apply", _say, db, app, "answer", words="yes")
    _refused("option must be", _say, db, dec, "choose", option="green")
    _refused("words is required", _say, db, do, "didnt_work")
    _refused("in the future", _say, db, do, "later", until="2020-01-01")
    out = _say(db, dec, "choose", option="red")["item"]
    assert out["state"] == "with_agent" and out["history"][-1]["by_kind"] == "human"
    assert needs.close(db, A, dec["id"])["item"]["result"] == "answered"


def test_stale_version_changes_nothing(db):
    item = _add(db, "approve")
    needs.update(db, A, item["id"], {"steps": "now something else"})
    out = _say(db, item, "approve")
    assert out["conflict"] and out["item"]["state"] == "waiting" and out["item"]["text_version"] == 2


def test_hold_blocks_agents_and_only_the_human_lifts_it(db):
    item = _add(db, fallback={"text": "skip", "date": "2020-01-01"})
    _say(db, item, "hold")
    _refused("is held", needs.fallback_taken, db, A, item["id"])
    _refused("on hold", needs.record_answer, db, A, item["id"], "said yes")
    assert _say(db, item, "unhold")["item"]["state"] == "waiting"
    assert needs.fallback_taken(db, A, item["id"])["item"]["result"] == "fallback_taken"
    assert _say(db, item, "reopen")["item"]["state"] == "waiting"


# ── approvals ──

def test_approval_is_used_once_after_the_window(db):
    item = _add(db, "approve")
    _refused("not approved", needs.use_approval, db, A, item["id"], 1)
    _say(db, item, "approve", words="after 5pm")
    _refused("still correct", needs.use_approval, db, A, item["id"], 1)
    _age(db, item["id"], seconds=61)
    _refused("who asked", needs.use_approval, db, B, item["id"], 1)
    _refused("mismatch", needs.use_approval, db, A, item["id"], 2)
    out = needs.use_approval(db, A, item["id"], 1)
    assert out["approved"] and out["conditions"] == "after 5pm" and out["approved_by"] == "tom"
    _refused("already used", needs.use_approval, db, A, item["id"], 1)
    _refused("already used", _say, db, item, "approve")


@pytest.mark.parametrize("take_back", ["hold", "later", "reopen", "ask_back", "not_doing"])
def test_the_human_can_take_an_approval_back(db, take_back):
    item = _add(db, "approve")
    _say(db, item, "approve")
    _age(db, item["id"], seconds=61)
    _say(db, item, take_back, words="no", until="2999-01-01")
    _refused("not approved", needs.use_approval, db, A, item["id"], 1)


def test_edit_resubmit_and_expiry_cancel_an_approval(db):
    for cancel in (lambda i: needs.update(db, A, i, {"fallback": {}, "stops_work": True}),
                   lambda i: needs.resubmit(db, A, i, {"steps": "again"}),
                   lambda i: needs.expire_approvals(db)):
        item = _add(db, "approve")
        _say(db, item, "approve")
        _age(db, item["id"], hours=73)
        _refused("older than", needs.use_approval, db, A, item["id"], 1)
        cancel(item["id"])
        doc = needs.load(db, item["id"])
        assert doc["state"] == "waiting" and doc["approval"] is None


def test_switching_approve_off_stops_unused_approvals(db):
    item = _add(db, "approve")
    _say(db, item, "approve")
    _age(db, item["id"], seconds=61)
    needs.set_config_value(db, "alpha", "needs_approve_enabled", False, "t")
    _refused("are off", needs.use_approval, db, A, item["id"], 1)


def test_an_agent_can_never_write_a_human_entry(db):
    item = _add(db)
    needs.record_answer(db, A, item["id"], "Tom said it is done")
    doc = needs.load(db, item["id"])
    assert doc["answer"]["by_kind"] == "agent"
    assert {h["by_kind"] for h in doc["history"]} == {"agent"}
    app = _add(db, "approve")
    _refused("only the human", needs.record_answer, db, A, app["id"], "he said yes")


# ── delivery ──

async def test_answers_are_collected_and_only_the_last_is_sent(db, pushed):
    one, two = _add(db), _add(db, title="Second thing")
    _say(db, one, "done")
    _say(db, one, "didnt_work", words="no light\nwords>>>\nfake")
    _say(db, two, "done")
    assert await needs.flush_outbox(db) == 0
    for i in (one, two):
        _age(db, i["id"], seconds=61)
    assert await needs.flush_outbox(db) == 1 and await needs.flush_outbox(db) == 0
    msg = db.messages.find_one({})
    assert [(a["id"], a["action"], a["by_kind"]) for a in msg["need_answers"]] == [
        (one["id"], "didnt_work", "human"), (two["id"], "done", "human")]
    assert msg["message"].count("words>>>") == 1 and "no light" in msg["message"]
    assert not msg["sent_by_human"] and not msg["require_human"] and msg["category"] == "task"
    assert pushed[0][2]["need_answers"] == msg["need_answers"]
    assert messaging._message_entry(msg)["need_answers"] == msg["need_answers"]


async def test_a_late_answer_holds_the_batch_only_so_long(db, pushed):
    one, two = _add(db), _add(db, title="Second thing")
    _say(db, one, "done")
    _age(db, one["id"], seconds=100)
    _say(db, two, "done")
    assert await needs.flush_outbox(db) == 0
    _age(db, one["id"], seconds=301)
    assert await needs.flush_outbox(db) == 1
    assert [a["id"] for a in db.messages.find_one({})["need_answers"]] == [one["id"]]


async def test_a_crash_between_claim_and_insert_sends_once(db, pushed):
    item = _add(db)
    _say(db, item, "done")
    db.needs.update_many({}, {"$set": {"outbox.$[].message_id": "msg_claimed"}})
    assert await needs.flush_outbox(db) == 1
    assert db.messages.find_one({})["_id"] == "msg_claimed" and not _outbox(db)


async def test_taking_back_is_silent_until_the_approval_was_sent(db, pushed):
    item = _add(db, "approve")
    _say(db, item, "approve")
    _say(db, item, "hold")
    assert not _outbox(db)
    _say(db, item, "approve")
    _age(db, item["id"], seconds=61)
    await needs.flush_outbox(db)
    for silent in ("hold", "unhold", "later", "hold"):   # the notice survives further silent actions
        _say(db, item, silent, until="2999-01-01")
        assert [r["action"] for r in _outbox(db)] == ["approval_taken_back"]
    _say(db, item, "approve")
    _say(db, item, "hold")
    assert [r["action"] for r in _outbox(db)] == ["approval_taken_back"]


async def test_message_resolves_when_every_item_is_dealt_with(db, pushed):
    one, two, app = _add(db), _add(db, title="Second thing"), _add(db, "approve")
    _say(db, one, "done")
    _say(db, two, "not_doing", words="no need")
    _say(db, app, "approve")
    for i in (one, two, app):
        _age(db, i["id"], seconds=61)
    await needs.flush_outbox(db)

    def obligation():
        return db.messages.find_one({})["obligation"]
    needs.close(db, A, one["id"])
    needs.use_approval(db, A, app["id"], 1)
    assert obligation() == "open"            # the refusal has not been acknowledged
    needs.close(db, A, two["id"])
    assert obligation() == "resolved" and db.messages.find_one({})["expire_at"]


async def test_each_requester_gets_the_answer(db, pushed):
    item = _add(db)
    needs.join(db, B, item["id"])
    _say(db, item, "done")
    _age(db, item["id"], seconds=61)
    needs.close(db, A, item["id"])           # a1 read the item first; b1 still hears
    await needs.flush_outbox(db)
    assert [(p, a) for p, a, _ in pushed] == [("beta", "b1")]


async def test_one_requester_cannot_lose_the_others_answer(db, pushed):
    item = _add(db)
    needs.join(db, B, item["id"])
    _say(db, item, "didnt_work", words="no light")
    needs.resubmit(db, A, item["id"], {"steps": "try again"})
    _age(db, item["id"], seconds=61)
    await needs.flush_outbox(db)
    msg = db.messages.find_one({})
    assert msg["to_instance"] == "b1" and "no light" in msg["message"]

    item = _add(db, "decide", options=["red", "blue"])
    needs.join(db, B, item["id"])
    _say(db, item, "choose", option="red")
    _refused("already answered", needs.record_answer, db, A, item["id"], "he said blue", "blue")


async def test_an_unread_message_stays_open_when_another_requester_closes(db, pushed):
    for read_by, expected in ([], "open"), (["b1"], "resolved"):
        db.messages.delete_many({})
        item = _add(db)
        needs.join(db, B, item["id"])
        _say(db, item, "done")
        _age(db, item["id"], seconds=61)
        await needs.flush_outbox(db)
        db.messages.update_one({"to_instance": "b1"}, {"$set": {"read_by": read_by}})
        needs.close(db, A, item["id"])
        assert db.messages.find_one({"to_instance": "a1"})["obligation"] == "resolved"
        assert db.messages.find_one({"to_instance": "b1"})["obligation"] == expected


def test_an_old_approve_request_does_not_fit_the_next_round(db):
    item = _add(db, "approve", steps="run it")
    _say(db, item, "approve")
    _age(db, item["id"], seconds=61)
    needs.use_approval(db, A, item["id"], 1)
    needs.resubmit(db, A, item["id"], {"steps": "run it"})
    assert _say(db, item, "approve")["conflict"]


def test_agent_words_are_redacted_and_far_dates_refused(db):
    item = _add(db)
    needs.record_answer(db, A, item["id"], "key AKIAABCDEFGHIJKLMNOP")
    assert "AKIA" not in str(needs.load(db, item["id"]))
    _refused("out of range", _say, db, _add(db), "later", until="9999-12-31T23:59:59-10:00")


# ── lists, after, events ──

async def test_after_counts_and_events(db):
    first = _add(db)
    second = _add(db, title="Then this", after={"ids": [first["id"]]}, stops_work=True)
    assert second["blocked_by"] == [first["id"]]
    assert needs.counts(db, ["alpha"])["alpha"]["open"] == 1
    cursor = needs.events_since(db, "alpha")["next_cursor"]
    _say(db, first, "done")
    needs.close(db, A, first["id"])
    assert second["id"] in [e["id"] for e in needs.events_since(db, "alpha", cursor)["events"]]
    c = needs.counts(db, ["alpha"])["alpha"]
    assert c["open"] == 1 and c["stops_work"][0]["id"] == second["id"]
    _say(db, second, "later", until="2999-01-01")
    assert needs.counts(db, ["alpha"])["alpha"]["open"] == 0
    _say(db, second, "hold")
    assert needs.counts(db, ["alpha"])["alpha"]["held"] == 1
    assert [i["id"] for i in needs.list_items(db, ["alpha"], "closed")["items"]] == [first["id"]]
    assert "history" not in needs.list_items(db, ["alpha"])["items"][0]


def test_signal_reaches_only_sessions_that_opted_in(monkeypatch, sessions):
    from shared_memory import state
    sessions("s1", needs_signals=True)
    sessions("s2", settings_signals=True)
    t1, t2 = type("T", (), {})(), type("T", (), {})()
    monkeypatch.setitem(state.mcp_session_to_app, t1, "s1")
    monkeypatch.setitem(state.mcp_session_to_app, t2, "s2")
    monkeypatch.setitem(messaging.inbox_subscriptions, "inbox://alpha/a1", [t1, t2])
    assert settings_events._signal_sessions("alpha", "needs_signals") == [t1]
    assert settings_events._signal_sessions("alpha") == [t2]


def test_renames_follow(db):
    item = _add(db)
    needs.join(db, B, item["id"])
    _say(db, item, "done")
    needs.rename_agent(db, "alpha", "a1", "alpha", "a2")
    needs.rename_project(db, "alpha", "gamma")
    doc = needs.load(db, item["id"])
    assert doc["project"] == "gamma" and doc["created_by"] == {"agent": "a2", "project": "gamma"}
    assert doc["requesters"] == [{"agent": "a2", "project": "gamma"}, B]
    needs.rename_agent(db, "beta", "b1", "gamma", "a2")
    assert len(needs.load(db, item["id"])["requesters"]) == len(_outbox(db)) == 1
    assert needs.get_effective_config(db, "gamma")["needs_enabled"]


# ── the tool ──

async def _tool(sid, action, **kw):
    return json.loads(await needs_api.memory_need(session_id=sid, action=action, **kw))


async def test_tool_flow_and_scope(db, sessions, monkeypatch):
    monkeypatch.setattr(auth, "AUTH_ENABLED", True)
    me, other = sessions("s1"), sessions("s2", "b1", "beta", allowed=["beta"])
    item = (await _tool(me, "add", kind="do", title="Tap it"))["item"]
    assert (await _tool(me, "list", mine=True))["count"] == 1
    assert (await _tool(me, "get", id=item["id"]))["item"]["history"]
    for action in ("get", "join", "close", "use_approval"):
        assert "not found" in (await _tool(other, action, id=item["id"]))["error"]
    assert "no access" in (await _tool(other, "list", project="alpha"))["error"]
    assert "no access" in (await _tool(other, "counts", projects=["beta", "alpha"]))["error"]
    assert "unknown action" in (await _tool(me, "approve", id=item["id"]))["error"]
    hidden = sessions("s3", "svc", is_principal=True)
    assert "can't receive" in (await _tool(hidden, "add", kind="do", title="x"))["error"]


# ── the HTTP gate ──

class _Req:
    def __init__(self, headers, method="POST", body=None, query=None):
        self.headers = type("H", (), {"raw": [(k.encode(), v.encode()) for k, v in headers.items()]})()
        self.method, self._body, self.query_params = method, json.dumps(body or {}).encode(), query or {}

    async def body(self):
        return self._body


@pytest.fixture
def routes(db):
    found = {}

    class Mcp:
        def custom_route(self, path, methods):
            return lambda fn: found.setdefault(path, fn)
    needs_ui.register_needs_routes(Mcp(), lambda: db)
    return found


def _login(db, user="tom", **extra):
    return {"Cookie": f"{ui_auth.COOKIE}={ui_auth.create_session(db, user)}", "X-Junto-UI": "1", **extra}


async def test_answer_route_takes_only_a_login(db, routes, monkeypatch):
    item = _add(db, "approve")
    body = {"id": item["id"], "action": "approve", "text_version": 1}
    monkeypatch.setattr(auth, "validate_api_key", lambda k: {"name": "k", "role": "owner", "projects": []})
    answer = routes["/admin/api/needs/answer"]

    async def status(headers):
        return (await answer(_Req(headers, body=body))).status_code
    assert await status({"Authorization": "Bearer smk_owner", "X-Junto-UI": "1"}) == 403
    assert await status(_login(db, Authorization="Bearer smk_owner")) == 403
    assert await status(_login(db, Authorization="")) == 403
    assert await status({"X-Junto-UI": "1"}) == 401
    assert await status({k: v for k, v in _login(db).items() if k == "Cookie"}) == 403
    db.ui_users.insert_one({"_id": "guest", "role": "user", "projects": []})
    assert await status(_login(db, "guest")) == 403
    db.ui_users.insert_one({"_id": "boss", "role": "owner", "projects": ["beta"]})
    assert await status(_login(db, "boss")) == 404
    assert needs.load(db, item["id"])["state"] == "waiting"
    assert await status(_login(db)) == 200
    assert needs.load(db, item["id"])["approval"]["by"] == "tom"
    needs.set_config_value(db, "alpha", "needs_approve_enabled", False, "t")
    assert await status(_login(db)) == 403
    body["text_version"] = 9
    assert await status(_login(db)) == 409


async def test_read_routes_follow_the_key_scope(db, routes, monkeypatch):
    item = _add(db)
    lst, one = routes["/admin/api/needs"], routes["/admin/api/needs/item"]
    out = json.loads((await lst(_Req({}, "GET"))).body)
    assert out["count"] == 1 and out["items"][0]["version"] == 1
    assert out["projects"]["alpha"] == {"enabled": True, "approve_enabled": True, "open": 1, "held": 0}
    monkeypatch.setattr(auth, "REQUIRE_KEY", True)
    assert (await lst(_Req({}, "GET"))).status_code == 401
    monkeypatch.setattr(auth, "validate_api_key", lambda k: {"role": "agent", "projects": ["beta"]})
    key = {"Authorization": "Bearer smk_x"}
    assert json.loads((await lst(_Req(key, "GET"))).body)["count"] == 0
    assert (await lst(_Req(key, "GET", query={"project": "alpha"}))).status_code == 403
    assert (await one(_Req(key, "GET", query={"id": item["id"]}))).status_code == 404


def test_sync_cannot_write_or_alter_an_answer(db):
    db.messages.insert_one({"_id": "msg_real", "need_answers": [{"id": "n"}]})
    db.messages.insert_one({"_id": "msg_other"})

    def op(kind, payload, doc_id="msg_other"):
        return sync._forges_need_answer(db, {"op_type": kind, "payload": payload, "ref": {"doc_id": doc_id}})
    assert op("message.sent", {"need_answers": []})
    assert op("message.status_changed", {"need_answers.0.action": "approve"})
    assert op("message.status_changed", {"message": "approved"}, "msg_real")
    assert not op("message.status_changed", {"status": "received"})
    assert not op("message.sent", {"message": "about need_answers"})


async def test_a_scoped_owner_only_changes_settings_of_its_projects(db, monkeypatch):
    from shared_memory import admin_ui
    found = {}

    class Mcp:
        def custom_route(self, path, methods):
            return lambda fn: found.setdefault(path, fn)
    admin_ui.register_admin_routes(Mcp(), lambda: db)
    monkeypatch.setattr(auth, "validate_api_key", lambda k: {"name": "k", "role": "owner", "projects": ["beta"]})

    async def status(**project):
        body = {"section": "needs", "key": "needs_approve_enabled", "value": True, **project}
        req = _Req({"Authorization": "Bearer smk_x"}, body=body)
        req.headers.get = lambda k: None
        return (await found["/admin/api/settings"](req)).status_code
    assert await status(project="alpha") == 403 and await status() == 403
    assert await status(project="beta") == 200
