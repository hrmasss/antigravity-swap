"""A slot only ever holds its own account's login.

Several agy sessions can share one directory (the default ~/.gemini), and each writes its
renewed token there. aswap used to save whatever login it found in a session's directory
into that session's slot, so one account's login spread into every slot until all of them
were the same account.
"""

import io
import time

from antigravity_swap import agy, paths, supervise
from antigravity_swap.credentials import Credential, FileBackend
from antigravity_swap.failover import run_exec
from antigravity_swap.store import Registry, account_cred_path, capture, cred_path, load_cred, usage_path
from antigravity_swap.fsutil import write_json

from conftest import make_cred
from test_core import add_accounts


def slot_file_email(slot: int) -> str | None:
    return Credential(cred_path(slot).read_text()).identity().email


def test_shared_default_dir_never_moves_a_login_into_another_slot(env, monkeypatch, capfd):
    env.plan({"a@x.io": "quota", "b@x.io": "ok"})
    add_accounts(env, "a@x.io", "b@x.io")
    env.login("a@x.io")  # account 1 is the default login, so its session runs in the shared dir
    real = supervise.subprocess.Popen

    def popen(cmd, *a, **k):
        proc = real(cmd, *a, **k)
        if f"--gemini_dir={env.gdir}" in cmd:
            deadline = time.time() + 10
            while not env.calls() and time.time() < deadline:  # the session has read its login
                time.sleep(0.02)
            env.login("b@x.io", expiry_in=7200)  # another session in the same dir renews b@ there
        return proc

    monkeypatch.setattr(supervise.subprocess, "Popen", popen)
    err = io.StringIO()
    rc = supervise.run_interactive(env.manager(), [], target="1", strategy="rotate", err=err, grace=0)
    assert rc == 0, err.getvalue()
    assert env.calls()[0]["email"] == "a@x.io" and env.calls()[0]["gdir"] == str(env.gdir)
    assert slot_file_email(1) == "a@x.io"
    assert slot_file_email(2) == "b@x.io"


def test_capture_refuses_another_accounts_login(env):
    add_accounts(env, "a@x.io", "b@x.io")
    a = Registry.load().get(1)
    assert capture(a, make_cred("b@x.io", expiry_in=99999)) is False
    assert slot_file_email(1) == "a@x.io"
    assert capture(a, make_cred("a@x.io", expiry_in=99999, access="fresh")) is True
    assert load_cred(a).access_token == "fresh"


def test_slot_file_overwritten_by_an_older_aswap_is_repaired(env):
    add_accounts(env, "a@x.io", "b@x.io")
    a = Registry.load().get(1)
    cred_path(1).write_text(make_cred("b@x.io", expiry_in=99999).raw)
    assert load_cred(a).identity().email == "a@x.io"
    assert slot_file_email(1) == "a@x.io"


def test_slot_without_its_own_login_never_runs_on_another(env):
    env.plan({"a@x.io": "ok", "b@x.io": "ok"})
    add_accounts(env, "a@x.io", "b@x.io")
    reg = Registry.load()
    a = reg.get(1)
    # account 1's login is gone: its slot file and its session directory hold b@'s
    account_cred_path(a).unlink()
    cred_path(1).write_text(make_cred("b@x.io").raw)
    FileBackend(paths.session_dir(1)).write(make_cred("b@x.io"))
    write_json(usage_path(1), {"status": "ok", "checked_at": time.time() - 3600,
                               "reading": {"ts": time.time() - 3600, "groups": []}}, private=True)

    assert load_cred(a) is None
    rec = env.manager().refresh_usage(reg, a, force=True)
    assert rec["status"] == "no_login" and rec["reading"] is None  # b@'s numbers are not account 1's

    sdir = agy.prepare_session(a, default_gdir=env.gdir)
    assert not FileBackend(sdir).path.exists()

    out, err = io.StringIO(), io.StringIO()
    rc = run_exec(env.manager(), ["-p", "x"], target="1", strategy="rotate", out=out, err=err)
    assert rc == 0, err.getvalue()
    assert "done by b@x.io" in out.getvalue()
    assert Registry.load().get(1).quarantined
    in_slot1 = [c for c in env.calls() if c["gdir"] == str(paths.session_dir(1))]
    assert in_slot1 and all(c["email"] is None for c in in_slot1)
