"""Shared-settings versioning + change events (interface:apron-junto-settings-v0, project apron).

Pins: settings_version bumps on set_mode / update_agent (profile, role_description)
/ admin roles; expected_version is compare-and-set (a stale write changes
nothing); every bump writes a settings.changed event that settings_since pages
through with an opaque cursor; the push hint reaches only settings_signals
sessions of the event's project; the admin settings catalog carries limits,
write_role, a section version, and never a secret's tail.
"""

import json
import os
import uuid

import pytest

from shared_memory import settings_events as se
from shared_memory.state import active_sessions
from shared_memory.tools import projects as projects_mod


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
    name = f"test_settings_{uuid.uuid4().hex[:8]}"
    d = client[name]
    monkeypatch.setattr(projects_mod, "get_mongo", lambda: d)
    monkeypatch.setattr(se, "_indexed", False)
    d.projects.insert_one({"name": "alpha", "admins": ["host-principal"]})
    d.projects.insert_one({"name": "beta", "admins": []})
    d.registered_agents.insert_many([
        {"project": "alpha", "name": "worker1", "tier": "named",
         "profile": {"roles": ["coder"], "tech": ["python"]}},
        {"project": "beta", "name": "other", "tier": "named"},
    ])
    yield d
    client.drop_database(name)
    client.close()


@pytest.fixture
def sessions():
    added = []

    def add(sid, instance, role="agent", project="alpha", allowed=None, **extra):
        active_sessions[sid] = {"project": project, "claude_instance": instance, "role": role,
                                "allowed_projects": allowed or [], **extra}
        added.append(sid)
    yield add
    for sid in added:
        active_sessions.pop(sid, None)


async def _call(sid, **kw):
    return json.loads(await projects_mod.memory_project(session_id=sid, **kw))


async def test_set_mode_bumps_version_and_logs_event(db, sessions):
    sessions("s1", "host-principal")
    assert (await _call("s1", action="get", name="alpha"))["settings_version"] == 0
    out = await _call("s1", action="set_mode", name="alpha", working_mode="coordinator")
    assert out["settings_version"] == 1
    out = await _call("s1", action="set_mode", name="alpha", working_mode="team")
    assert out["settings_version"] == 2
    listed = {p["name"]: p for p in (await _call("s1", action="list"))["projects"]}
    assert listed["alpha"]["settings_version"] == 2
    ev = await _call("s1", action="settings_since", name="alpha")
    assert [e["version"] for e in ev["events"]] == [1, 2]
    assert ev["events"][0]["scope"] == "project" and ev["events"][0]["fields"] == ["working_mode"]
    assert ev["events"][0]["by"] == "host-principal"


async def test_set_mode_cas_conflict_changes_nothing(db, sessions):
    sessions("s1", "host-principal")
    await _call("s1", action="set_mode", name="alpha", working_mode="coordinator")  # v1
    stale = await _call("s1", action="set_mode", name="alpha", working_mode="team",
                        expected_version=0)
    assert stale["conflict"] is True and stale["current_version"] == 1
    assert db.projects.find_one({"name": "alpha"})["working_mode"] == "coordinator"
    ok = await _call("s1", action="set_mode", name="alpha", working_mode="team",
                     expected_version=1)
    assert ok["settings_version"] == 2
    assert len((await _call("s1", action="settings_since", name="alpha"))["events"]) == 2


async def test_update_agent_profile_cas_and_whole_profile_replace(db, sessions):
    sessions("s1", "host-principal")
    row = next(a for a in (await _call("s1", action="get", name="alpha"))["agents"]
               if a["name"] == "worker1")
    assert row["settings_version"] == 0
    prof = dict(row["profile"])
    prof["lifecycle"] = {"mode": "on-call", "model": "opus", "park_at": 600000}
    out = await _call("s1", action="update_agent", name="alpha", agent="worker1",
                      profile=prof, expected_version=0)
    assert out["settings_version"] == 1
    stored = db.registered_agents.find_one({"project": "alpha", "name": "worker1"})
    assert stored["profile"]["lifecycle"]["mode"] == "on-call"
    assert stored["profile"]["roles"] == ["coder"]  # read-edit-write kept it
    stale = await _call("s1", action="update_agent", name="alpha", agent="worker1",
                        profile={"lifecycle": {}}, aliases=["x-alias"], expected_version=0)
    assert stale["conflict"] is True and stale["current_version"] == 1
    stored = db.registered_agents.find_one({"project": "alpha", "name": "worker1"})
    assert stored["profile"]["lifecycle"]["mode"] == "on-call"
    assert "x-alias" not in (stored.get("aliases") or [])  # early CAS: nothing applied
    ev = (await _call("s1", action="settings_since", name="alpha"))["events"]
    assert ev[-1]["scope"] == "agent" and ev[-1]["agent"] == "worker1"
    assert ev[-1]["fields"] == ["profile"]


async def test_update_agent_non_shared_field_does_not_bump(db, sessions):
    sessions("s1", "host-principal")
    out = await _call("s1", action="update_agent", name="alpha", agent="worker1",
                      purpose="testing")
    assert "settings_version" not in out
    assert (await _call("s1", action="settings_since", name="alpha"))["count"] == 0


async def test_role_description_counts_as_shared(db, sessions):
    sessions("s1", "host-principal")
    out = await _call("s1", action="update_agent", name="alpha", agent="worker1",
                      role_description="does things")
    assert out["settings_version"] == 1
    ev = (await _call("s1", action="settings_since", name="alpha"))["events"]
    assert ev[0]["fields"] == ["role_description"]


async def test_settings_since_cursor_pages_and_scopes(db, sessions):
    sessions("s1", "host-principal")
    for mode in ("coordinator", "team", "coordinator"):
        await _call("s1", action="set_mode", name="alpha", working_mode=mode)
    p1 = await _call("s1", action="settings_since", name="alpha", limit=2)
    assert p1["count"] == 2 and p1["has_more"] is True
    p2 = await _call("s1", action="settings_since", name="alpha", cursor=p1["next_cursor"])
    assert [e["version"] for e in p2["events"]] == [3] and p2["has_more"] is False
    p3 = await _call("s1", action="settings_since", name="alpha", cursor=p2["next_cursor"])
    assert p3["count"] == 0 and p3["next_cursor"] == p2["next_cursor"]
    assert (await _call("s1", action="settings_since", name="beta"))["count"] == 0
    assert "error" in await _call("s1", action="settings_since", name="alpha", cursor="junk")


async def test_settings_since_respects_key_scope(db, sessions, monkeypatch):
    from shared_memory import auth
    monkeypatch.setattr(auth, "AUTH_ENABLED", True)
    sessions("s2", "scoped", project="beta", allowed=["beta"])
    out = await _call("s2", action="settings_since", name="alpha")
    assert "error" in out


def test_signal_sessions_filters_flag_and_project(monkeypatch):
    from shared_memory import state
    from shared_memory.tools import messaging

    a, b, c = object(), object(), object()
    monkeypatch.setattr(messaging, "inbox_subscriptions",
                        {"inbox://alpha/x": {a, b}, "inbox://beta/y": {c}})
    monkeypatch.setattr(state, "mcp_session_to_app", {a: "sa", b: "sb", c: "sc"})
    monkeypatch.setattr(state, "active_sessions", {
        "sa": {"project": "alpha", "settings_signals": True},
        "sb": {"project": "alpha"},
        "sc": {"project": "beta", "settings_signals": True},
    })
    assert se._signal_sessions("alpha") == [a]
    assert se._signal_sessions("beta") == [c]


def test_catalog_has_limits_write_role_version_and_no_secret_tail():
    from shared_memory import admin_ui as ui

    class _CC:
        def count_documents(self, q):
            return 3 if q.get("section") == "push_control" else 0

    class _DB:
        config_changes = _CC()

    assert ui._section_version(_DB(), "push_control") == 3
    assert ui._section_version(None, "push_control") == 0
    assert ui.SETTING_LIMITS["recovery_behavior"]["allowed"] == ["annotated", "leave_it", "quarantine"]
    assert ui.SETTING_LIMITS["depth_cap"] == {"min": 1}
    assert ui._mask("webhook_token", "abcdef123456") == "••••"


def test_catalog_limits_match_validators():
    """Every bound in SETTING_LIMITS is enforced by the real validator."""
    from shared_memory import admin_ui as ui
    from shared_memory import push_control, query_config

    sentinel = object()  # invalid values are refused before any db use

    def refused(mod, key, value):
        err = mod.set_config_value(sentinel, None, key, value, "t").get("error") or ""
        return bool(err) and "MongoDB" not in err

    for key, lim in ui.SETTING_LIMITS.items():
        mod = push_control if key in push_control.CONFIG_KEYS else query_config
        typ = mod.CONFIG_KEYS[key]
        if "allowed" in lim:
            assert refused(mod, key, "not-a-choice"), key
            continue
        step = 1 if typ is int else 0.01
        if "min" in lim and not lim.get("exclusive"):
            assert refused(mod, key, typ(lim["min"] - step)), key
        if "max" in lim and not lim.get("exclusive"):
            assert refused(mod, key, typ(lim["max"] + step)), key
