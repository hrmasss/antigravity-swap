import json
import time

import pytest

from antigravity_swap import agy
from antigravity_swap.credentials import Credential, parse_rfc3339
from antigravity_swap.fsutil import write_json
from antigravity_swap.manager import SwitchError
from antigravity_swap.settings import Settings
from antigravity_swap.store import Registry, StoreError, load_cred, usage_path
from antigravity_swap.usage import binding_used, normalize, weekly_reset

from conftest import make_cred


def reading(g5=0.0, gw=0.0, p5=0.0, pw=0.0, week_reset_in=86400):
    def iso(sec):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + sec))
    return {"ts": time.time(), "project": "p", "host": "h", "groups": normalize({"groups": [
        {"displayName": "Gemini Models", "buckets": [
            {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 1 - g5 / 100, "resetTime": iso(3600)},
            {"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 1 - gw / 100,
             "resetTime": iso(week_reset_in)}]},
        {"displayName": "Claude and GPT models", "buckets": [
            {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 1 - p5 / 100, "resetTime": iso(3600)},
            {"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 1 - pw / 100,
             "resetTime": iso(week_reset_in)}]}]})}


def put_usage(slot, r):
    write_json(usage_path(slot), {"status": "ok", "reading": r, "checked_at": time.time()})


def add_accounts(env, *emails):
    reg = Registry.load()
    mgr = env.manager()
    for e in emails:
        env.login(e)
        mgr.add(reg)
    reg.save()
    return mgr, reg


# --- parsing -----------------------------------------------------------------------------


def test_rfc3339_nanoseconds():
    from datetime import datetime, timezone
    want = datetime(2026, 10, 1, 17, 51, 40, 514475, tzinfo=timezone.utc).timestamp()
    assert abs(parse_rfc3339("2026-10-01T17:51:40.514475381Z") - want) < 0.001


@pytest.mark.parametrize("text,secs", [
    ("Resets in 4h42m2s.", 4 * 3600 + 42 * 60 + 2),
    ("Resets in 54m44s", 54 * 60 + 44),
    ("Resets in 47h", 47 * 3600),
    ("Resets in ~4h40m", None),
    ("no reset here", None),
])
def test_parse_reset(text, secs):
    assert agy.parse_reset(text) == secs


def test_classify():
    assert agy.classify_failure("RESOURCE_EXHAUSTED (code 429): Individual quota reached.") == "quota"
    assert agy.classify_failure("Error: Please sign in to view available models.") == "signin"
    assert agy.classify_failure("PERMISSION_DENIED: Verify your account to continue.") == "verify"
    assert agy.classify_failure("503 No capacity available") == "error"


def test_identity_and_pools():
    c = make_cred("a@example.com")
    assert c.identity().email == "a@example.com"
    r = reading(g5=30, gw=60, p5=95)
    assert binding_used(r, "gemini") == 60
    assert binding_used(r, "3p") == 95
    assert binding_used(r, "all") == 95
    assert weekly_reset(r, "gemini") > time.time()


def test_settings_validation():
    s = Settings()
    assert s.get("autoswitch.threshold") == 90.0
    with pytest.raises(ValueError):
        s.set("autoswitch.threshold", "150")
    with pytest.raises(ValueError):
        s.set("autoswitch.strategy", "random")
    assert s.set("switch.verify", "off") is False


# --- store -------------------------------------------------------------------------------


def test_add_updates_instead_of_duplicating(env):
    mgr, reg = add_accounts(env, "a@example.com", "b@example.com")
    assert [a.slot for a in reg.accounts] == [1, 2]
    env.login("a@example.com", access="new-token")
    acct, what = mgr.add(reg)
    assert (acct.slot, what) == (1, "updated")
    assert len(reg.accounts) == 2
    assert load_cred(1).access_token == "new-token"



def test_add_reads_email_only_login(env):
    # agy 1.4.9+ drops the id_token JWT and writes id_token_email instead
    mgr, reg = add_accounts(env, "a@example.com")
    data = json.loads(make_cred("a@example.com", access="new-format").raw)
    del data["id_token"]
    data["id_token_email"] = "a@example.com"
    env.backend.write(Credential(json.dumps(data)))
    acct, what = mgr.add(reg)
    assert (acct.slot, what) == (1, "updated")
    assert load_cred(1).access_token == "new-format"
    data["id_token_email"] = "c@example.com"
    env.backend.write(Credential(json.dumps(data)))
    acct, what = mgr.add(reg)
    assert (acct.slot, acct.email, acct.sub, what) == (2, "c@example.com", None, "added")


def test_file_backend_supports_unified_and_legacy_token_files(tmp_path):
    from antigravity_swap.credentials import FileBackend
    from antigravity_swap.paths import TOKEN_FILENAME, UNIFIED_TOKEN_FILENAME, cli_dir, token_file

    gdir = tmp_path / "gemini"
    cdir = cli_dir(gdir)
    cdir.mkdir(parents=True)
    fb = FileBackend(gdir)

    # Empty dir defaults to legacy filename
    assert token_file(gdir) == cdir / TOKEN_FILENAME
    assert fb.read() is None

    # Legacy credential writes to legacy filename
    legacy_cred = make_cred("old@example.com", access="old-tok")
    fb.write(legacy_cred)
    assert (cdir / TOKEN_FILENAME).exists()
    assert not (cdir / UNIFIED_TOKEN_FILENAME).exists()
    assert fb.read().access_token == "old-tok"

    # Unified token file takes precedence when present (even alongside stale legacy)
    unified_data = json.loads(make_cred("new@example.com", access="new-tok").raw)
    del unified_data["id_token"]
    unified_data["id_token_email"] = "new@example.com"
    unified_data["unified"] = True
    unified_path = cdir / UNIFIED_TOKEN_FILENAME
    unified_path.write_text(json.dumps(unified_data), encoding="utf-8")
    assert token_file(gdir) == unified_path
    assert fb.path == unified_path
    assert fb.read().access_token == "new-tok"
    assert fb.read().identity().email == "new@example.com"

    # Fresh dir with a unified credential writes to unified filename
    fresh = tmp_path / "fresh"
    fb_fresh = FileBackend(fresh)
    fb_fresh.write(Credential(json.dumps(unified_data)))
    assert (cli_dir(fresh) / UNIFIED_TOKEN_FILENAME).exists()
    assert not (cli_dir(fresh) / TOKEN_FILENAME).exists()
    assert fb_fresh.read().access_token == "new-tok"

def test_resolve(env):
    mgr, reg = add_accounts(env, "a@example.com", "b@example.com")
    reg.accounts[1].alias = "work"
    assert reg.resolve("2").email == "b@example.com"
    assert reg.resolve("work").slot == 2
    assert reg.resolve("A@EXAMPLE.COM").slot == 1
    with pytest.raises(StoreError):
        reg.resolve("nobody")


# --- switch ------------------------------------------------------------------------------


def test_switch_writes_login_and_captures_previous(env):
    env.plan({"a@example.com": "ok", "b@example.com": "ok"})
    mgr, reg = add_accounts(env, "a@example.com", "b@example.com")
    # b is the live login now; agy renews its token while we are away
    from antigravity_swap.store import save_cred
    save_cred(1, make_cred("a@example.com", expiry_in=100))
    env.login("b@example.com", access="b-renewed", expiry_in=7200)
    res = mgr.switch(reg, reg.get(1))
    assert res.switched and res.verified
    assert env.backend.read().identity().email == "a@example.com"
    assert load_cred(2).access_token == "b-renewed"  # captured back before leaving
    assert load_cred(1).access_token == "renewed-a@example.com"  # agy models renewed it


def test_switch_to_active_is_noop(env):
    mgr, reg = add_accounts(env, "a@example.com")
    assert not mgr.switch(reg, reg.get(1)).switched


def test_switch_dead_login_quarantines_and_restores(env):
    env.plan({"a@example.com": "ok", "b@example.com": "dead"})
    mgr, reg = add_accounts(env, "a@example.com", "b@example.com")
    mgr.switch(reg, reg.get(1))
    with pytest.raises(SwitchError):
        mgr.switch(reg, reg.get(2))
    assert reg.get(2).quarantined
    assert env.backend.read().identity().email == "a@example.com"
    with pytest.raises(SwitchError):
        mgr.switch(reg, reg.get(2))  # refused while quarantined


# --- picking -----------------------------------------------------------------------------


def test_pick_strategies(env):
    mgr, reg = add_accounts(env, "a@x.io", "b@x.io", "c@x.io", "d@x.io")
    put_usage(1, reading(gw=50))
    put_usage(2, reading(gw=20, week_reset_in=5 * 86400))
    put_usage(3, reading(gw=70, week_reset_in=3600 * 5))
    put_usage(4, reading(gw=100))
    cur = reg.get(1)
    assert mgr.pick(reg, "rotate", "gemini", current=cur).slot == 2
    assert mgr.pick(reg, "best", "gemini", current=cur).slot == 2
    assert mgr.pick(reg, "consume-first", "gemini", current=cur).slot == 3
    reg.get(2).disabled = True
    assert mgr.pick(reg, "rotate", "gemini", current=cur).slot == 3
    assert mgr.pick(reg, "next-available", "gemini", current=reg.get(3)).slot == 1
    reg.get(3).limited_until = time.time() + 600
    assert mgr.pick(reg, "best", "gemini", current=cur) is None  # 4 is exhausted, 2 disabled, 3 limited


# --- auto --------------------------------------------------------------------------------


def _decide(env, mgr, reg, policy, last=0.0):
    from antigravity_swap.auto import decide
    return decide(mgr, reg, mgr.active(reg), policy, last, time.time())


def test_auto_decisions(env):
    from antigravity_swap.auto import Outcome, Policy
    mgr, reg = add_accounts(env, "a@x.io", "b@x.io", "c@x.io")
    env.login("a@x.io")
    p = Policy(threshold=90, hysteresis=10, cooldown=300)
    put_usage(1, reading(g5=50))
    put_usage(2, reading(g5=10))
    put_usage(3, reading(g5=85))
    t, why, out, _ = _decide(env, mgr, reg, p)
    assert t is None and out == Outcome.NOTHING

    put_usage(1, reading(g5=92))
    t, *_ = _decide(env, mgr, reg, p)
    assert t.slot == 2

    t, why, out, _ = _decide(env, mgr, reg, p, last=time.time())
    assert t is None and why == "cooldown"

    put_usage(1, reading(g5=100))
    t, *_ = _decide(env, mgr, reg, p, last=time.time())
    assert t.slot == 2  # exhausted skips the cooldown

    put_usage(2, reading(g5=88))
    put_usage(3, reading(g5=85))
    put_usage(1, reading(g5=93))
    t, why, out, _ = _decide(env, mgr, reg, p)
    assert t is None and "hysteresis" in why

    put_usage(2, reading(g5=95))
    put_usage(3, reading(g5=99))
    t, why, out, _ = _decide(env, mgr, reg, p)
    assert t is None and out == Outcome.BLOCKED


def test_auto_consume_first(env):
    from antigravity_swap.auto import Policy
    mgr, reg = add_accounts(env, "a@x.io", "b@x.io")
    env.login("a@x.io")
    p = Policy(strategy="consume-first")
    put_usage(1, reading(gw=20, week_reset_in=6 * 86400))
    put_usage(2, reading(gw=40, week_reset_in=86400))
    t, *_ = _decide(env, mgr, reg, p)
    assert t.slot == 2  # its weekly window is about to reset: spend it first


def test_auto_once_switches(env, monkeypatch):
    from antigravity_swap import auto, manager
    env.plan({"a@x.io": "ok", "b@x.io": "ok"})
    mgr, reg = add_accounts(env, "a@x.io", "b@x.io")
    env.login("a@x.io")
    readings = {"at-a@x.io": reading(g5=97), "renewed-a@x.io": reading(g5=97),
                "at-b@x.io": reading(g5=5), "renewed-b@x.io": reading(g5=5)}
    monkeypatch.setattr(manager, "fetch", lambda tok, project=None: readings[tok])
    t = auto.tick(mgr, auto.Policy())
    assert t.outcome == auto.Outcome.SWITCHED
    assert env.backend.read().identity().email == "b@x.io"


def test_renew_inactive_by_swap_on_global_login(env, monkeypatch):
    """Windows-style single login: an expired non-active account is renewed and the default restored."""
    from antigravity_swap import manager
    from antigravity_swap.credentials import FileBackend
    from antigravity_swap.store import save_cred

    class GlobalBackend(FileBackend):
        isolates_sessions = False

    env.plan({"a@x.io": "ok", "b@x.io": "ok"})
    mgr, reg = add_accounts(env, "a@x.io", "b@x.io")
    mgr.backend = GlobalBackend(env.gdir)
    env.login("a@x.io")
    save_cred(2, make_cred("b@x.io", expiry_in=-60))
    seen = []
    monkeypatch.setattr(manager, "fetch", lambda tok, project=None: seen.append(tok) or reading(g5=5))
    rec = mgr.refresh_usage(reg, reg.get(2), force=True, active=reg.get(1))
    assert rec["status"] == "ok"
    assert seen == ["renewed-b@x.io"]
    assert load_cred(2).access_token == "renewed-b@x.io"
    assert env.backend.read().identity().email == "a@x.io"  # default login is back


def test_quota_user_agent_is_agys_own(monkeypatch):
    """The quota summary carries the Gemini group only for agy's own client prefix."""
    import json as _json
    from antigravity_swap import usage

    seen = {}

    class _Resp:
        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return _json.dumps(self.body).encode()

    def fake_urlopen(req, timeout=None):
        seen["ua"] = req.get_header("User-agent")
        return _Resp({"cloudaicompanionProject": "p"} if "loadCodeAssist" in req.full_url else {"groups": []})

    monkeypatch.setattr(usage.urllib.request, "urlopen", fake_urlopen)
    usage.fetch("tok")
    assert seen["ua"].startswith("antigravity/cli/")
    assert seen["ua"].split("/", 2)[2][:1].isdigit()
