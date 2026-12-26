"""contrib/hooks/recall_prompt_hook.py cue mode: prompt-only query, routine skip."""

import importlib.util
import io
import json
import pathlib

_spec = importlib.util.spec_from_file_location(
    "recall_prompt_hook",
    pathlib.Path(__file__).resolve().parents[1] / "contrib/hooks/recall_prompt_hook.py")
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)


def test_cue_is_just_the_prompt():
    assert hook.build_cue({"prompt": "  why does the idle nudge show 243K?  ",
                           "transcript_path": "/nonexistent"}) == "why does the idle nudge show 243K?"


def test_cue_skips_header_only_and_system_notices():
    hdr = '<channel source="plugin:junto-inbox:junto-inbox" mode="header" msg_id="m">x [info]: subj</channel>'
    sysn = '<channel source="x" mode="inject" is_system_notice="true">Server restarting</channel>'
    assert hook.build_cue({"prompt": hdr}) == ""
    assert hook.build_cue({"prompt": sysn}) == ""


def test_cue_keeps_inject_channel_bodies():
    body = '<channel source="x" mode="inject" is_system_notice="false">please review PR #31 task events</channel>'
    assert hook.build_cue({"prompt": body}) == body


def test_cue_caps_length():
    assert len(hook.build_cue({"prompt": "a" * 10_000})) == hook.PROMPT_CAP


def _run_main(monkeypatch, capsys, tmp_path):
    sent = []

    def fake_urlopen(req, timeout=None):
        sent.append(json.loads(req.data))
        return io.BytesIO(b'{"count": 0}')

    monkeypatch.setattr(hook.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("JUNTO_RECALL_QUERY", "cue")
    monkeypatch.setenv("JUNTO_RECALL_LOG", str(tmp_path / "log.jsonl"))
    monkeypatch.delenv("JUNTO_RECALL_DISABLE", raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"prompt": "x" * 60})))
    hook.main()
    return sent, capsys.readouterr().out


def test_unset_project_searches_nothing_and_says_so(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("JUNTO_PROJECT", raising=False)
    monkeypatch.delenv("JUNTO_RECALL_PROJECT", raising=False)
    sent, out = _run_main(monkeypatch, capsys, tmp_path)
    assert sent == []
    assert "JUNTO_PROJECT is not set" in json.loads(out)["hookSpecificOutput"]["additionalContext"]


def test_set_project_is_the_one_searched(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("JUNTO_PROJECT", "nimbus")
    monkeypatch.setenv("JUNTO_RECALL_PROJECT", "other")
    sent, out = _run_main(monkeypatch, capsys, tmp_path)
    assert [b["project"] for b in sent] == ["nimbus"] and out == ""


def test_recall_project_is_the_fallback(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("JUNTO_PROJECT", raising=False)
    monkeypatch.setenv("JUNTO_RECALL_PROJECT", "cerebro")
    sent, _ = _run_main(monkeypatch, capsys, tmp_path)
    assert [b["project"] for b in sent] == ["cerebro"]
