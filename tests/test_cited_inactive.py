"""cites_inactive (DUNE-lite, 2026-12-18): a doc that cites a superseded or
deprecated learning says so on read, with the replacement id."""

import asyncio

from shared_memory import state_pointers as sp

A = "learning_" + "a" * 16
B = "learning_" + "b" * 16
C = "learning_" + "c" * 16
SELF = "learning_" + "d" * 16


def _run(docs, metas, projects=("junto",), seen=None):
    async def fake_resolve(db, chroma, ids, local, op_type, allowed):
        if seen is not None:
            seen.append((sorted(ids), list(local), op_type))
        return {i: metas[i] for i in ids if i in metas}
    orig = sp._resolve_chroma
    sp._resolve_chroma = fake_resolve
    try:
        return asyncio.run(sp.cited_inactive(None, None, docs, list(projects)))
    finally:
        sp._resolve_chroma = orig


def test_superseded_and_deprecated_reported_with_replacement():
    out = _run({SELF: f"see {A} and {B} and {C}"}, {
        A: {"status": "superseded", "superseded_by": C},
        B: {"status": "deprecated"},
        C: {"status": "active"},
    })
    assert out == {SELF: [
        {"id": A, "status": "superseded", "superseded_by": C},
        {"id": B, "status": "deprecated"},
    ]}


def test_active_archived_missing_and_self_not_reported():
    out = _run({SELF: f"{SELF} {A} {B} {C}"}, {
        SELF: {"status": "superseded"},
        A: {"status": "active"},
        B: {"status": "archived"},
    })
    assert out == {}


def test_one_batched_lookup_across_docs_and_local_collections():
    seen = []
    out = _run({SELF: A, B: f"{A} {A}"}, {A: {"status": "superseded"}},
               projects=("junto", "nimbus", "junto", ""), seen=seen)
    assert set(out) == {SELF, B}
    assert len(seen) == 1
    ids, local, op = seen[0]
    assert ids == [A]
    assert local == ["proj_junto", "proj_nimbus", "patterns", sp.SCOPED_KIND]
    assert op == "learning.recorded"


def test_no_citations_skips_lookup():
    seen = []
    assert _run({SELF: "no ids here"}, {}, seen=seen) == {}
    assert seen == []


def test_per_doc_cap():
    ids = [f"learning_{i:016x}" for i in range(sp.CITES_MAX_PER_DOC + 10)]
    seen = []
    _run({SELF: " ".join(ids)}, {}, seen=seen)
    assert len(seen[0][0]) == sp.CITES_MAX_PER_DOC


def test_error_returns_empty():
    async def boom(*a, **k):
        raise RuntimeError("chroma down")
    orig = sp._resolve_chroma
    sp._resolve_chroma = boom
    try:
        assert asyncio.run(sp.cited_inactive(None, None, {SELF: A}, ["junto"])) == {}
    finally:
        sp._resolve_chroma = orig


def test_note_names_replacement():
    note = sp.cites_inactive_note([{"id": A, "status": "superseded", "superseded_by": C},
                                   {"id": B, "status": "deprecated"}])
    assert f"{A} (superseded -> {C})" in note and f"{B} (deprecated)" in note
