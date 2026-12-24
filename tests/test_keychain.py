import base64
import json
import subprocess

import pytest

from antigravity_swap import credentials
from antigravity_swap.credentials import Credential, GO_KEYRING_PREFIX, MacKeychainBackend


def encoded(raw):
    return GO_KEYRING_PREFIX + base64.b64encode(raw.encode()).decode()


@pytest.fixture
def keychain(monkeypatch):
    items = {}
    calls = []

    def run(args, **kwargs):
        assert args[0] == "security"
        assert kwargs == {"capture_output": True, "text": True}
        calls.append(args)
        user = args[args.index("-a") + 1]
        assert args[args.index("-s") + 1] == "gemini"
        if args[1] == "find-generic-password":
            value = items.get(user)
            return subprocess.CompletedProcess(args, 0 if value else 44, (value + "\n") if value else "", "")
        assert args[1] == "add-generic-password" and "-U" in args
        items[user] = args[args.index("-w") + 1]
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(credentials.subprocess, "run", run)
    return items, calls


def credential(name, unified=False):
    return Credential(json.dumps({"token": {"access_token": name}, "id_token_email": name,
                                  "unified": unified}))


@pytest.mark.parametrize("user,prefixed", [("antigravity-unified", True), ("antigravity", False)])
def test_read_and_detect_keychain(keychain, monkeypatch, tmp_path, user, prefixed):
    items, calls = keychain
    cred = credential("synthetic@example.test")
    items[user] = encoded(cred.raw) if prefixed else cred.raw
    monkeypatch.delenv("ASWAP_BACKEND", raising=False)
    monkeypatch.setattr(credentials, "IS_MACOS", True)
    monkeypatch.setattr(credentials, "IS_WINDOWS", False)
    backend = credentials.default_backend(tmp_path)
    assert isinstance(backend, MacKeychainBackend)
    assert backend.read().raw == cred.raw
    assert calls[0][calls[0].index("-a") + 1] == "antigravity-unified"


def test_unified_precedence_and_switch_write_routing(keychain):
    items, _ = keychain
    old = credential("legacy@example.test")
    active = credential("active@example.test", unified=True)
    switched = credential("switched@example.test")
    items.update({"antigravity": encoded(old.raw), "antigravity-unified": encoded(active.raw)})
    backend = MacKeychainBackend()
    assert backend.read().raw == active.raw
    backend.write(switched)
    assert items["antigravity"] == encoded(old.raw)
    assert items["antigravity-unified"] == encoded(switched.raw)
    assert backend.read().raw == switched.raw
    backend.write(active)  # rollback uses the same selected item
    assert backend.read().raw == active.raw


def test_legacy_write_and_new_item_routing(keychain):
    items, _ = keychain
    backend = MacKeychainBackend()
    legacy = credential("legacy@example.test")
    unified = credential("unified@example.test", unified=True)
    items["antigravity"] = encoded(legacy.raw)
    backend.write(unified)
    assert items == {"antigravity": encoded(unified.raw)}
    assert backend.read().raw == unified.raw
    items.clear()
    backend.write(unified)
    assert items == {"antigravity-unified": encoded(unified.raw)}
    items.clear()
    backend.write(legacy)
    assert items == {"antigravity": encoded(legacy.raw)}


def test_lookup_error_does_not_fallback_or_write(monkeypatch):
    calls = []
    secret = "synthetic-secret-must-not-appear"

    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 1, secret, secret)

    monkeypatch.setattr(credentials.subprocess, "run", run)
    with pytest.raises(credentials.CredentialError) as exc:
        MacKeychainBackend().write(credential("synthetic@example.test"))
    assert "exit 1" in str(exc.value)
    assert secret not in str(exc.value)
    assert len(calls) == 1
    assert calls[0][1] == "find-generic-password"
    assert calls[0][calls[0].index("-a") + 1] == "antigravity-unified"
