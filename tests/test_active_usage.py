import json
from types import SimpleNamespace

from antigravity_swap import manager, usage
from antigravity_swap.cli import main
from antigravity_swap.store import Registry, load_cred
from test_core import put_usage, reading


REPORT = {"status": "SUCCESS", "response": (
    "Gemini Models\tWeekly Limit Remaining\t92%\t2026-12-31T01:02:03Z\n"
    "Gemini Models\tFive Hour Limit Remaining\t81%\t2026-12-30T08:00:00Z\n"
    "Claude and GPT models\tWeekly Limit Remaining\t100%\t\n"
    "Claude and GPT models\tFive Hour Limit Remaining\t100%\t")}


def result(data=REPORT):
    return SimpleNamespace(returncode=0, stdout=json.dumps(data), stderr="")


def setup_account(env):
    env.login("a@example.com")
    mgr, reg = env.manager(), Registry.load()
    acct, _ = mgr.add(reg)
    return mgr, reg, acct


def test_cli_reports_four_windows_and_uses_cache(env, monkeypatch, capsys):
    env.login("a@example.com")
    assert main(["add"]) == 0
    capsys.readouterr()
    calls = []
    run_subprocess = usage.subprocess.run

    def run(command, **kwargs):
        if command[-2:] == ["usage", "--json"]:
            calls.append(command)
            return result()
        return run_subprocess(command, **kwargs)

    monkeypatch.setattr(usage.subprocess, "run", run)

    assert main(["list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    windows = listed["accounts"][0]["usage"]
    assert {name: windows[name]["usedPct"] for name in (
        "gemini-weekly", "gemini-5h", "3p-weekly", "3p-5h"
    )} == {"gemini-weekly": 8, "gemini-5h": 19, "3p-weekly": 0, "3p-5h": 0}
    assert windows["gemini-weekly"]["resetsAt"] == "2026-12-31T01:02:03Z"
    assert main(["list", "--cached", "--json"]) == 0
    cached = json.loads(capsys.readouterr().out)
    assert cached["accounts"][0]["usage"] == windows
    assert len(calls) == 1


def test_invalid_report_preserves_previous_reading_without_quarantine(env, monkeypatch):
    mgr, reg, acct = setup_account(env)
    old = reading(g5=42)
    put_usage(acct.slot, old)
    monkeypatch.setattr(usage.subprocess, "run", lambda *a, **kw: result(
        {"status": "SUCCESS", "response": "Gemini Models\tWeekly Limit Remaining\t101%\t"}))
    rec = mgr.refresh_usage(reg, acct, active=acct, force=True)
    assert rec["status"] == "unavailable" and rec["reading"] == old
    assert not acct.quarantined


def test_changed_active_account_rejects_report(env, monkeypatch):
    mgr, reg, acct = setup_account(env)
    old = reading(g5=42)
    put_usage(acct.slot, old)
    stored = load_cred(acct.slot).raw

    def run(*args, **kwargs):
        env.login("b@example.com")
        return result()

    monkeypatch.setattr(usage.subprocess, "run", run)
    rec = mgr.refresh_usage(reg, acct, active=acct, force=True)
    assert rec["status"] == "unavailable" and rec["error"] == "account_mismatch"
    assert rec["reading"] == old and load_cred(acct.slot).raw == stored


def test_active_refresh_retains_project_for_later_inactive_refresh(env, monkeypatch):
    mgr, reg, acct = setup_account(env)
    old = reading(g5=42)
    put_usage(acct.slot, old)
    monkeypatch.setattr(usage.subprocess, "run", lambda *a, **kw: result())
    rec = mgr.refresh_usage(reg, acct, active=acct, force=True)
    assert rec["status"] == "ok" and rec["reading"]["project"] == old["project"]
    seen = []
    monkeypatch.setattr(manager, "fetch", lambda token, project=None: seen.append(project) or old)
    mgr.refresh_usage(reg, acct, active=None, force=True)
    assert seen == [old["project"]]
