"""scripts/fact_loss_report.py: which notes are checked, and what the report says."""
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_p = Path(__file__).resolve().parent.parent / "scripts" / "fact_loss_report.py"
_spec = importlib.util.spec_from_file_location("fact_loss_report", _p)
fl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fl)

NOW = datetime(2026, 12, 25, 2, 41, tzinfo=timezone.utc)


def _doc(status="active", hours=1, by=None, text="body", **meta):
    m = {"status": status, "updated": (NOW - timedelta(hours=hours)).isoformat(), "title": "T", **meta}
    if by:
        m["superseded_by"] = by
    return {"text": text, "meta": m, "collection": "proj_x"}


def _ask(labels):
    def ask(system, user, schema, max_tokens):
        if system == fl.EXTRACT:
            return {"facts": [f"fact {n}" for n in range(len(labels))]}
        return {"labels": labels}
    return ask


def _run(tmp_path, docs, ask, *args):
    return fl.main(["--out", str(tmp_path), *args], docs=docs, ask=ask, now=NOW)


def _ledger(capsys):
    line = [x for x in capsys.readouterr().out.splitlines() if x.startswith("LEDGER ")][-1]
    return json.loads(line[7:])


def test_select_takes_only_recent_superseded_learnings_with_a_replacement():
    docs = {
        "learning_new": _doc(),
        "learning_a": _doc("superseded", 5, "learning_new"),
        "learning_b": _doc("superseded", 9, "learning_new"),
        "learning_old": _doc("superseded", 100, "learning_new"),
        "learning_done": _doc("superseded", 2, "learning_new"),
        "learning_nolink": _doc("superseded", 2),
        "learning_gone": _doc("superseded", 2, "learning_nowhere"),
        "learning_archived": _doc("archived", 2, "learning_new"),
        "func_x": _doc("superseded", 2, "learning_new"),
    }
    pairs, broken, waiting = fl.select(docs, {"learning_done"}, NOW, 3, 30)
    assert pairs == [("learning_b", "learning_new"), ("learning_a", "learning_new")]
    assert broken == ["learning_gone"] and waiting == []
    pairs, _, waiting = fl.select(docs, {"learning_done"}, NOW, 3, 1)
    assert pairs == [("learning_b", "learning_new")] and waiting == ["learning_a"]


def test_replacement_chain_is_followed_and_loops_end():
    docs = {"learning_a": _doc("superseded", by="learning_b"), "learning_b": _doc("superseded", by="spec_c"),
            "spec_c": _doc(), "learning_x": _doc("superseded", by="learning_y"),
            "learning_y": _doc("superseded", by="learning_x")}
    assert fl.current_replacement(docs, "learning_a") == "spec_c"
    assert fl.current_replacement(docs, "learning_x") is None


def test_report_lists_missing_facts_once(tmp_path, capsys):
    docs = {"learning_new": _doc(), "learning_a": _doc("superseded", by="learning_new")}
    assert _run(tmp_path, docs, _ask(["CARRIED", "MISSING", "RETRACTED"])) == 0
    text = (tmp_path / "2026-12-25.md").read_text()
    assert "learning_a -> learning_new" in text and "- fact 1" in text
    assert "- fact 0" not in text and "- fact 2" not in text
    led = _ledger(capsys)
    assert (led["checked"], led["found"]) == (1, 1) and led["deliverable"].endswith("2026-12-25.md")
    assert _run(tmp_path, docs, _ask(["MISSING"])) == 0
    assert _ledger(capsys)["checked"] == 0
    assert (tmp_path / "2026-12-25.md").read_text().count("learning_a -> ") == 1


def test_quiet_night_still_writes_a_report(tmp_path, capsys):
    assert _run(tmp_path, {"learning_new": _doc()}, _ask([])) == 0
    assert "Checked 0 replaced learnings" in (tmp_path / "2026-12-25.md").read_text()
    assert _ledger(capsys)["found"] == 0


def test_model_failure_is_reported_retried_and_exits_nonzero(tmp_path, capsys):
    docs = {"learning_new": _doc(), "learning_a": _doc("superseded", by="learning_new")}

    def down(*a):
        raise OSError("connection refused")
    assert _run(tmp_path, docs, down) == 1
    assert "learning_a: OSError: connection refused" in (tmp_path / "2026-12-25.md").read_text()
    assert not (tmp_path / "results.jsonl").exists()
    assert _run(tmp_path, docs, _ask(["MISSING"])) == 0
    assert _ledger(capsys)["found"] == 1


def test_secrets_are_redacted(tmp_path):
    docs = {"learning_new": _doc(), "learning_a": _doc("superseded", by="learning_new")}

    def ask(system, user, schema, max_tokens):
        return {"facts": ["password=hunter2abcXYZ99"]} if system == fl.EXTRACT else {"labels": ["MISSING"]}
    _run(tmp_path, docs, ask)
    for f in tmp_path.iterdir():
        assert "hunter2abcXYZ99" not in f.read_text()


@pytest.mark.parametrize("labels", [["MISSING"], ["MISSING", "MAYBE"]])
def test_bad_labels_are_an_error(labels):
    def ask(system, user, schema, max_tokens):
        return {"facts": ["a", "b"]} if system == fl.EXTRACT else {"labels": labels}
    with pytest.raises(ValueError):
        fl.check(_doc(), _doc(), ask)


def test_dry_run_writes_nothing(tmp_path):
    docs = {"learning_new": _doc(), "learning_a": _doc("superseded", by="learning_new")}
    assert _run(tmp_path / "out", docs, _ask(["MISSING"]), "--dry-run") == 0
    assert not (tmp_path / "out").exists()
