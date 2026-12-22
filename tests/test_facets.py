"""Write-time facets (design:memory-facets-v0 v0.4.0).

Pins the contract-load-bearing behaviors:
  1. Dormant by default — no env knob, no task scheduled, no response field.
  2. Fail-quiet parsing: bad shelf_life word → omitted; trigger (12-10)
     and operation (12-18) are retired (never extracted, never written,
     nothing mirrored to Chroma); empty claim → NO facets
     row at all (claim is guaranteed-non-empty when the container exists).
  3. Claim reuse: a gate-cached claim is never re-extracted.
  4. Stored row carries recipe_version/model/extracted_at stamps.
  5. get_facets_for_ids: batched read, plumbing stripped, empty on failure.
  6. memory_query attaches facets inline to learning_ rows (delivery-surface
     guarantee) and leaves rows without facets untouched.
"""

import asyncio

import pytest

from shared_memory import claim_gate, facets


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------

class _FakeMongoCollection:
    def __init__(self):
        self.rows = {}

    def update_one(self, filt, update, upsert=False):
        _id = filt["_id"]
        row = self.rows.get(_id, {"_id": _id})
        row.update(update["$set"])
        self.rows[_id] = row

    def find_one(self, filt):
        return self.rows.get(filt["_id"])

    def find(self, filt):
        ids = filt["_id"]["$in"]
        return [dict(r) for _id, r in self.rows.items() if _id in ids]


class _FakeMongo:
    def __init__(self):
        self.collections = {}

    def __getitem__(self, name):
        return self.collections.setdefault(name, _FakeMongoCollection())


class _FakeChroma:
    def __init__(self, metadatas=None):
        self.metadatas = metadatas or {}
        self.updates = []

    async def get(self, ids, include=None):
        metas = [self.metadatas.get(i) for i in ids]
        return {"ids": ids, "metadatas": metas, "documents": [None] * len(ids)}

    async def update(self, ids, metadatas):
        self.updates.append((ids, metadatas))


def _scripted_chat(responses):
    """Monkeypatch replacement for claim_gate._chat: pops scripted responses
    keyed by the system prompt."""
    async def chat(client, system, user, max_tokens, **kw):
        return responses[system].pop(0)
    return chat


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("JUNTO_FACETS_ENABLED", "true")


# ---------------------------------------------------------------------------
# 1. dormant by default
# ---------------------------------------------------------------------------

def test_disabled_schedules_nothing(monkeypatch):
    monkeypatch.delenv("JUNTO_FACETS_ENABLED", raising=False)
    assert facets.schedule_facet_extraction(None, None, "learning_x", "t", "d") is False


# ---------------------------------------------------------------------------
# 2/3/4. extraction pipeline
# ---------------------------------------------------------------------------

def _run_pipeline(monkeypatch, db, chroma, chat_responses,
                  cached_claim=None, doc_id="learning_x"):
    monkeypatch.setattr(claim_gate, "_chat", _scripted_chat(chat_responses))
    if cached_claim:
        db[claim_gate.CLAIMS_COLLECTION].update_one(
            {"_id": doc_id},
            {"$set": {"claim": cached_claim,
                      "recipe_version": claim_gate.RECIPE_VERSION}},
            upsert=True,
        )
    asyncio.run(facets._extract_and_store(db, chroma, doc_id, "Title", "Details"))


def test_full_pipeline_stores_row_without_operation(monkeypatch, enabled):
    db, chroma = _FakeMongo(), _FakeChroma(
        metadatas={"learning_x": {"title": "Title", "type": "learning",
                                  "status": "active"}}
    )
    _run_pipeline(monkeypatch, db, chroma, {
        claim_gate.EXTRACT_SYSTEM: ["The server does X."],
        facets.SHELF_LIFE_SYSTEM: ["VOLATILE"],
    })
    row = db[facets.FACETS_COLLECTION].rows["learning_x"]
    assert row["claim"] == "The server does X."
    assert row["shelf_life"] == "volatile"
    assert "trigger" not in row  # retired 2026-12-10
    assert "operation" not in row  # retired 2026-12-18
    assert row["recipe_version"] == facets.FACETS_RECIPE_VERSION
    assert row["model"] and row["extracted_at"]
    # nothing mirrored to chroma any more
    assert chroma.updates == []


def test_bad_shelf_life_is_omitted(monkeypatch, enabled):
    db, chroma = _FakeMongo(), _FakeChroma()
    _run_pipeline(monkeypatch, db, chroma, {
        claim_gate.EXTRACT_SYSTEM: ["Claim."],
        facets.SHELF_LIFE_SYSTEM: ["it depends on many factors"],
    })
    row = db[facets.FACETS_COLLECTION].rows["learning_x"]
    assert "operation" not in row
    assert "shelf_life" not in row
    assert row["claim"] == "Claim."
    assert chroma.updates == []  # nothing to mirror


def test_empty_claim_means_no_row(monkeypatch, enabled):
    db, chroma = _FakeMongo(), _FakeChroma()
    _run_pipeline(monkeypatch, db, chroma, {
        claim_gate.EXTRACT_SYSTEM: [""],
        facets.SHELF_LIFE_SYSTEM: ["DURABLE"],
    })
    assert facets.FACETS_COLLECTION not in db.collections or \
        "learning_x" not in db[facets.FACETS_COLLECTION].rows


def test_gate_cached_claim_is_reused_not_reextracted(monkeypatch, enabled):
    db, chroma = _FakeMongo(), _FakeChroma()
    # EXTRACT_SYSTEM deliberately has NO scripted response — a re-extract
    # would KeyError/IndexError and the fail-quiet boundary would skip the
    # row; a stored row therefore proves the cache was used.
    _run_pipeline(monkeypatch, db, chroma, {
        claim_gate.EXTRACT_SYSTEM: [],
        facets.SHELF_LIFE_SYSTEM: ["DURABLE"],
    }, cached_claim="Cached claim.")
    row = db[facets.FACETS_COLLECTION].rows["learning_x"]
    assert row["claim"] == "Cached claim."
    assert row["shelf_life"] == "durable"


def test_model_failure_degrades_to_no_row(monkeypatch, enabled):
    async def boom(client, system, user, max_tokens, **kw):
        raise RuntimeError("endpoint down")
    monkeypatch.setattr(claim_gate, "_chat", boom)
    db, chroma = _FakeMongo(), _FakeChroma()
    asyncio.run(facets._extract_and_store(db, chroma, "learning_x", "T", "D"))
    assert facets.FACETS_COLLECTION not in db.collections or \
        "learning_x" not in db[facets.FACETS_COLLECTION].rows


# ---------------------------------------------------------------------------
# 5/6. delivery surface
# ---------------------------------------------------------------------------

def test_get_facets_for_ids_batched_and_stripped():
    db = _FakeMongo()
    db[facets.FACETS_COLLECTION].update_one(
        {"_id": "learning_a"},
        {"$set": {"claim": "A", "operation": "diagnose",
                  "recipe_version": "0.3.0"}},
        upsert=True,
    )
    out = facets.get_facets_for_ids(db, ["learning_a", "learning_missing"])
    assert set(out) == {"learning_a"}
    assert out["learning_a"]["claim"] == "A"
    assert "_id" not in out["learning_a"]


def test_get_facets_for_ids_renders_datetimes_as_iso_strings():
    """2026-12-21: a BSON-date reviewed_at (librarian mongosh new Date())
    broke json.dumps in memory_query and get_by_id."""
    import datetime as _dt
    import json as _json
    db = _FakeMongo()
    db[facets.FACETS_COLLECTION].update_one(
        {"_id": "learning_d"},
        {"$set": {"claim": "D",
                  "reviewed_at": _dt.datetime(2026, 12, 21, 2, 53, 17, 591000),
                  "nested": {"at": _dt.datetime(2026, 12, 21, 3, 0,
                                                tzinfo=_dt.timezone.utc)},
                  "trigger": [_dt.datetime(2026, 1, 2, 3, 4, 5)]}},
        upsert=True,
    )
    out = facets.get_facets_for_ids(db, ["learning_d"])["learning_d"]
    assert out["reviewed_at"] == "2026-12-21T02:53:17.591Z"
    assert out["nested"]["at"] == "2026-12-21T03:00:00.000Z"
    assert out["trigger"] == ["2026-01-02T03:04:05.000Z"]
    _json.dumps(out)  # must not raise


def test_get_facets_for_ids_failure_returns_empty():
    class _Broken:
        def __getitem__(self, name):
            raise RuntimeError("mongo down")
    assert facets.get_facets_for_ids(_Broken(), ["learning_a"]) == {}
    assert facets.get_facets_for_ids(None, ["learning_a"]) == {}
    assert facets.get_facets_for_ids(_FakeMongo(), []) == {}


# ---------------------------------------------------------------------------
# content-free park summaries get no claim (backlog_71da3eeff444)
# ---------------------------------------------------------------------------

# The four bodies the librarian flagged on 2026-12-19, verbatim.
_FLAGGED_PARK_BODIES = [
    "learning_0b9779e1d39d7a6a, learning_ee7f34d38edce9d8, learning_8cf375e0f2606b93",
    "learning_4765b404efec4164 (boot-watch/parkAt reading), "
    "learning_c30586b8e223e0d1 (apron Windows CI already red on main)",
    "Nothing non-obvious this session.",
    "No new non-obvious learnings: the missing grant matched the known shape in "
    "learning_8a41c1e2f944455d. No functions written (one grant-matrix line).",
]


@pytest.mark.parametrize("body", _FLAGGED_PARK_BODIES)
def test_flagged_park_bodies_are_content_free(body):
    assert facets.content_free_park_body(body) in ("pointers", "nothing-new")


@pytest.mark.parametrize("body", [
    "Kit part ledger rows are always RefType 'ORDER' (learning_582ad9f7fa2614f3).",
    "learning_0f427c695bc9b320: amount+date-window pairing must be 1:1 across items.",
    "Pure briefing/triage session — no functions written, no non-obvious bugs or gotchas hit.",
    "None new. " + "A real finding that runs long enough to be worth a claim. " * 5,
])
def test_park_bodies_with_content_keep_claim(body):
    assert facets.content_free_park_body(body) == ""


def test_content_free_park_summary_skips_model_and_row(monkeypatch, enabled):
    db, chroma = _FakeMongo(), _FakeChroma()
    calls = []

    async def _no_chat(*a, **k):
        calls.append(1)
        return "fabricated"
    monkeypatch.setattr(claim_gate, "_chat", _no_chat)
    asyncio.run(facets._extract_and_store(
        db, chroma, "1e72ef0917f52dbb", "Learning from HAClaude",
        _FLAGGED_PARK_BODIES[0], '["park-summary", "HAClaude"]'))
    assert calls == []
    assert "1e72ef0917f52dbb" not in db[facets.FACETS_COLLECTION].rows
    assert "facets_cost_log" not in db.collections or not db["facets_cost_log"].rows


def test_untagged_pointer_body_still_extracts(monkeypatch, enabled):
    """The body test alone is not trusted: without the park-summary tag an
    id-only learning is extracted as before."""
    db, chroma = _FakeMongo(), _FakeChroma()
    monkeypatch.setattr(claim_gate, "_chat", _scripted_chat({
        claim_gate.EXTRACT_SYSTEM: ["Claim."],
        facets.SHELF_LIFE_SYSTEM: ["DURABLE"],
    }))
    asyncio.run(facets._extract_and_store(
        db, chroma, "learning_y", "T", _FLAGGED_PARK_BODIES[0], ["ops"]))
    assert db[facets.FACETS_COLLECTION].rows["learning_y"]["claim"] == "Claim."
