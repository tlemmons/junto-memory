"""contrib/job-ledger/junto-job (design:job-ledger-v0)."""
import datetime as dt
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "contrib" / "job-ledger" / "junto-job"


def _load():
    loader = importlib.machinery.SourceFileLoader("junto_job", str(SCRIPT))
    spec = importlib.util.spec_from_loader("junto_job", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


jj = _load()
NOW = dt.datetime(2026, 12, 22, 12, 0, tzinfo=dt.timezone.utc)


def _row(job, hours_ago, outcome="ok_found", **kw):
    t = jj._iso(NOW - dt.timedelta(hours=hours_ago))
    return {"job": job, "start": t, "end": t, "outcome": outcome, **kw}


def _run(tmp_path, *args):
    env = dict(os.environ, JUNTO_JOB_LEDGER_DIR=str(tmp_path))
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, env=env)


def _rows(tmp_path):
    out = []
    for f in sorted(tmp_path.glob("*.jsonl")):
        out += [json.loads(line) for line in f.read_text().splitlines()]
    return out


@pytest.mark.parametrize("rc,killed,ledger,want", [
    (0, False, {}, "ok"),
    (1, False, {"deliverable": "x"}, "failed"),
    (0, True, {}, "killed"),
    (0, False, {"found": 3, "deliverable": "f 3B"}, "ok_found"),
    (0, False, {"found": 0}, "ok_empty"),
    (0, False, {"found": 5, "deliverable": False}, "failed"),
    (0, False, {"outcome": "skipped", "note": "guard"}, "skipped"),
    (0, False, {"outcome": "bogus", "found": 1}, "ok_found"),
])
def test_decide_outcome(rc, killed, ledger, want):
    assert jj.decide_outcome(rc, killed, ledger) == want


def test_run_writes_row_and_merges_last_ledger_line(tmp_path):
    cmd = 'echo hi; echo \'LEDGER {"found":1}\'; echo \'LEDGER {"found":2,"deliverable":"d","note":"n"}\''
    p = _run(tmp_path, "run", "j1", "--", "bash", "-c", cmd)
    assert p.returncode == 0
    assert "hi" in p.stdout  # stdout passes through to the job's log
    (row,) = _rows(tmp_path)
    assert row["job"] == "j1" and row["exit"] == 0
    assert row["outcome"] == "ok_found" and row["found"] == 2 and row["deliverable"] == "d"


def test_run_keeps_exit_code_and_logs_failure(tmp_path):
    p = _run(tmp_path, "run", "j2", "--", "bash", "-c", "exit 3")
    assert p.returncode == 3
    assert _rows(tmp_path)[0]["outcome"] == "failed"


def test_run_missing_command_is_a_failed_row(tmp_path):
    p = _run(tmp_path, "run", "j3", "--", "/nonexistent/cmd")
    assert p.returncode == 127
    assert _rows(tmp_path)[0]["outcome"] == "failed"


def test_run_fails_open_when_ledger_unwritable(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    marker = tmp_path / "ran"
    env = dict(os.environ, JUNTO_JOB_LEDGER_DIR=str(blocker / "sub"))
    p = subprocess.run([sys.executable, str(SCRIPT), "run", "j4", "--", "bash", "-c", f"echo x >> {marker}"],
                       capture_output=True, text=True, env=env)
    assert p.returncode == 0
    assert marker.read_text() == "x\n"  # ran exactly once, never re-exec'd
    assert "ledger write failed" in p.stderr


def test_problems_overdue_failed_and_deliverable():
    jobs = [{"name": "a", "max_gap": "26h"},
            {"name": "b", "max_gap": "26h"},
            {"name": "c", "max_gap": "26h", "deliverable": "required"},
            {"name": "d", "max_gap": "10m"},
            {"name": "never", "max_gap": "2h"}]
    rows = [_row("a", 30), _row("b", 1, "failed", exit=1), _row("c", 1, "ok"), _row("d", 0.1)]
    got = {(k, n) for k, n, _ in jj.find_problems(jobs, [], rows, [], now=NOW)}
    assert got == {("overdue", "a"), ("failed", "b"), ("no_deliverable", "c"), ("overdue", "never")}


def test_no_rows_yet_is_grace_not_overdue():
    jobs = [{"name": "new", "max_gap": "26h"}]
    rows = [_row("other", 1)]  # ledger only an hour old
    assert jj.find_problems(jobs, [], rows, [], now=NOW) == []


def test_unmanifested_entries():
    jobs = [{"name": "backup-mongo", "max_gap": "26h"}]
    ignore = [{"match": "sage-diskwatch.timer"}, {"match": "nimbus/"}]
    entries = [("cron", "15 3 * * * ~/.local/bin/junto-job run backup-mongo -- x.sh >> log"),
               ("cron", "0 3 * * * /x/backup-chroma.sh >> /tmp/c.log"),
               ("cron", "* * * * * cd ~/nimbus/ && thing"),
               ("timer", "sage-diskwatch.timer"),
               ("timer", "mystery.timer")]
    got = [(k, n) for k, n, _ in jj.find_problems(jobs, ignore, [_row("backup-mongo", 1)], entries, now=NOW)]
    assert got == [("unmanifested", "cron"), ("unmanifested", "timer")]


def test_run_name_prefix_does_not_match_longer_name():
    jobs = [{"name": "backup", "max_gap": "26h"}]
    entries = [("cron", "0 3 * * * junto-job run backup-mongo -- x")]
    got = [k for k, _, _ in jj.find_problems(jobs, [], [_row("backup", 1)], entries, now=NOW)]
    assert got == ["unmanifested"]


def test_shipped_manifest_parses():
    pytest.importorskip("yaml")  # only the checker needs PyYAML; not a server dependency
    jobs, ignore = jj.load_manifest(str(SCRIPT.parent / "jobs.yaml"))
    assert {j["name"] for j in jobs} >= {"backup-chroma", "backup-mongo", "notify-runner", "job-ledger-check"}
    for j in jobs:
        jj.parse_gap(j["max_gap"])
