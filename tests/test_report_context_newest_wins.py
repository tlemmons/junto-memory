"""memory_report_context: newest capture wins, not last write (backlog_5388f409b425).

A box reporter re-posting an old context-metrics.json must not replace a newer
self-report."""

import asyncio
import json

import shared_memory.auth as auth
import shared_memory.idle_park as idle_park
import shared_memory.tools.messaging as msg
from shared_memory.state import active_sessions


class _Status:
    def __init__(self, stored=None):
        self.rows = {}
        if stored is not None:
            self.rows[("junto", "grok")] = {"context_reported_at": stored, "context_tokens": 23456}

    def find_one(self, q, proj=None):
        return self.rows.get((q["project"], q["instance"]))

    def update_one(self, q, u, upsert=False):
        self.rows[(q["project"], q["instance"])] = dict(u["$set"])


class _Db:
    def __init__(self, stored=None):
        self.agent_status = _Status(stored)


def _report(monkeypatch, stored, written_at):
    db = _Db(stored)
    monkeypatch.setattr(msg, "get_mongo", lambda: db)
    monkeypatch.setattr(auth, "REQUIRE_KEY", False)
    monkeypatch.setattr("shared_memory.context_stamp.record_history", lambda *a, **k: None)
    monkeypatch.setattr(idle_park, "note_turn", lambda *a, **k: None)
    monkeypatch.setattr(idle_park, "pending_resets_for", lambda db, names: [])
    active_sessions["s_nw"] = {"project": "junto", "claude_instance": "grok", "role": "owner"}
    rep = {"instance": "grok", "project": "junto", "context_tokens": 114143, "context_window": 0}
    if written_at is not None:
        rep["written_at"] = written_at
    try:
        out = json.loads(asyncio.run(msg.memory_report_context("s_nw", reports=[rep])))
    finally:
        active_sessions.pop("s_nw", None)
    return out, db.agent_status.rows.get(("junto", "grok"))


def test_older_file_does_not_replace_newer_self_report(monkeypatch):
    out, row = _report(monkeypatch, "2026-12-17T14:16:07+00:00", "2026-12-16T12:05:16Z")
    assert out["reported"] == 0
    assert out["skipped"] == ["grok (older than stored)"]
    assert row["context_tokens"] == 23456


def test_newer_report_replaces(monkeypatch):
    out, row = _report(monkeypatch, "2026-12-16T12:05:16Z", "2026-12-17T14:16:07Z")
    assert out["reported"] == 1 and row["context_tokens"] == 114143


def test_no_written_at_always_writes(monkeypatch):
    out, row = _report(monkeypatch, "2099-01-01T00:00:00Z", None)
    assert out["reported"] == 1


def test_no_stored_row_or_bad_stored_value_writes(monkeypatch):
    out, _ = _report(monkeypatch, None, "2026-12-16T12:05:16Z")
    assert out["reported"] == 1
    out, _ = _report(monkeypatch, "garbage", "2026-12-16T12:05:16Z")
    assert out["reported"] == 1


def test_equal_timestamp_writes(monkeypatch):
    out, _ = _report(monkeypatch, "2026-12-16T12:05:16+00:00", "2026-12-16T12:05:16Z")
    assert out["reported"] == 1
