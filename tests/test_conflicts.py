"""Open-conflict flags + typed relations (SOMem A/B, Tom 2026-12-19)."""

import json

import pytest

from shared_memory import conflicts
from shared_memory.helpers import format_status_warning
from shared_memory.state import active_sessions
from shared_memory.tools import lifecycle as lifecycle_mod


class _FakeCollection:
    """Same-file fake (tests/ isn't importable). get supports ids= and a
    single-key equality where=."""

    def __init__(self, docs=None):
        self.docs = {k: dict(v) for k, v in (docs or {}).items()}

    async def get(self, ids=None, where=None, include=None, limit=None):
        if ids is not None:
            found = [i for i in ids if i in self.docs]
        else:
            (k, v), = where.items()
            found = [i for i, m in self.docs.items() if m.get(k) == v]
        return {"ids": found, "metadatas": [dict(self.docs[i]) for i in found],
                "documents": ["body" for _ in found]}

    async def update(self, ids, metadatas):
        for i, m in zip(ids, metadatas):
            self.docs[i] = dict(m)


def _col():
    return _FakeCollection({
        "learning_new": {"status": "active", "title": "new"},
        "learning_p1": {"status": "active", "title": "p1"},
        "learning_p2": {"status": "active", "title": "p2"},
    })


async def test_mark_flags_both_sides_and_lists_each_pair_once():
    col = _col()
    marked = await conflicts.mark_conflicts(col, "learning_new", ["learning_p1", "learning_p2"], "T")
    assert set(marked) == {"learning_new", "learning_p1", "learning_p2"}
    assert conflicts.conflict_ids(col.docs["learning_new"]) == ["learning_p1", "learning_p2"]
    assert conflicts.conflict_ids(col.docs["learning_p1"]) == ["learning_new"]
    assert col.docs["learning_p1"]["status"] == "active"  # flag, never a status change
    pairs = await conflicts.list_open_conflicts(col)
    assert sorted((p["a"], p["b"]) for p in pairs) == [
        ("learning_new", "learning_p1"), ("learning_new", "learning_p2")]
    assert "OPEN CONFLICT" in conflicts.format_conflict_warning(col.docs["learning_p1"])


async def test_mark_skips_missing_prior_and_self():
    col = _col()
    marked = await conflicts.mark_conflicts(col, "learning_new", ["learning_gone", "learning_new"], "T")
    assert marked == []
    assert not col.docs["learning_new"].get("conflict_open")


def test_no_warning_without_open_flag():
    assert conflicts.format_conflict_warning({"conflicts_with": "x", "conflict_open": False}) == ""
    assert conflicts.format_conflict_warning(None) == ""


def test_rejected_warning():
    w = format_status_warning("deprecated", None, "learning_x")
    assert "REJECTED" in w and "learning_x" in w
    assert format_status_warning("active", None, "learning_x") == ""


@pytest.fixture
def lc(monkeypatch):
    col = _col()

    async def fake_get_chroma():
        return object()

    async def fake_get_project_collection(chroma, project):
        return col

    monkeypatch.setattr(lifecycle_mod, "get_chroma", fake_get_chroma)
    monkeypatch.setattr(lifecycle_mod, "get_project_collection", fake_get_project_collection)
    monkeypatch.setattr(lifecycle_mod, "_stamp_facets_status", lambda *a, **k: False)
    active_sessions["sessC"] = {"claude_instance": "t", "project": "nimbus",
                                "last_activity": "2099-01-01T00:00:00+00:00"}
    yield col
    active_sessions.pop("sessC", None)


async def _cs(**kw):
    return json.loads(await lifecycle_mod.memory_change_status(session_id="sessC", project="nimbus", **kw))


async def test_supersede_closes_all_conflicts_on_both_sides(lc):
    await conflicts.mark_conflicts(lc, "learning_new", ["learning_p1", "learning_p2"], "T")
    out = await _cs(doc_id="learning_new", new_status="superseded",
                    relation="superseded_by", related_id="learning_p1")
    assert out["status"] == "updated"
    assert sorted(out["conflicts_closed"]) == ["learning_p1", "learning_p2"]
    assert lc.docs["learning_new"]["superseded_by"] == "learning_p1"
    for d in ("learning_new", "learning_p1", "learning_p2"):
        assert not lc.docs[d]["conflict_open"], d
    assert await conflicts.list_open_conflicts(lc) == []


async def test_coexists_closes_only_that_pair(lc):
    await conflicts.mark_conflicts(lc, "learning_new", ["learning_p1", "learning_p2"], "T")
    out = await _cs(doc_id="learning_new", new_status="active",
                    relation="coexists_with", related_id="learning_p1")
    assert out["conflicts_closed"] == ["learning_p1"]
    assert lc.docs["learning_new"]["coexists_with"] == "learning_p1"
    assert conflicts.conflict_ids(lc.docs["learning_new"]) == ["learning_p2"]
    assert not lc.docs["learning_p1"]["conflict_open"]
    assert lc.docs["learning_p2"]["conflict_open"]


async def test_rejected_by_records_relation(lc):
    await conflicts.mark_conflicts(lc, "learning_new", ["learning_p1"], "T")
    out = await _cs(doc_id="learning_p1", new_status="deprecated",
                    relation="rejected_by", related_id="learning_new")
    assert lc.docs["learning_p1"]["rejected_by"] == "learning_new"
    assert out["conflicts_closed"] == ["learning_new"]
    assert not lc.docs["learning_new"]["conflict_open"]


async def test_active_without_relation_leaves_conflicts_open(lc):
    await conflicts.mark_conflicts(lc, "learning_new", ["learning_p1"], "T")
    out = await _cs(doc_id="learning_new", new_status="active")
    assert "conflicts_closed" not in out
    assert lc.docs["learning_new"]["conflict_open"]


async def test_legacy_superseded_by_still_works(lc):
    out = await _cs(doc_id="learning_p1", new_status="superseded", superseded_by="learning_new")
    assert out["superseded_by"] == "learning_new"
    assert out["relation"] == "superseded_by"
    assert lc.docs["learning_p1"]["superseded_by"] == "learning_new"


@pytest.mark.parametrize("kw,needle", [
    ({"relation": "bogus", "related_id": "x"}, "Invalid relation"),
    ({"relation": "rejected_by"}, "needs related_id"),
    ({"related_id": "x"}, "needs relation"),
    ({"superseded_by": "a", "relation": "rejected_by", "related_id": "b"}, "not both"),
])
async def test_relation_validation(lc, kw, needle):
    out = await _cs(doc_id="learning_p1", new_status="deprecated", **kw)
    assert needle in out["error"]
