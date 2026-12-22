"""Unit tests for src/security/vault.py — the phase-0 triple-bug fix.

Covers: password-vault persistence across restart (HLV2 salt header),
wrong-password rejection, rotate() 3-tuple unpack, import_from_env(),
headless fallback without keyring, and concurrent access without
deadlock (RLock).
"""
from __future__ import annotations

import threading

import pytest

import src.security.vault as vault_mod
from src.security.vault import Vault, VaultIntegrityError

pytestmark = pytest.mark.unit


def test_password_vault_reopens_after_restart(tmp_path):
    """A password-derived vault must decrypt itself with the same password
    in a fresh process instance — the salt travels in the HLV2 header."""
    path = tmp_path / "vault.enc"
    v1 = Vault(password="correct horse", vault_path=path)
    v1.store("hyperliquid_api_key", "secret-1")

    raw = path.read_bytes()
    assert raw[:5] == b"HLV2:"  # cleartext salt header present

    v2 = Vault(password="correct horse", vault_path=path)
    assert v2.retrieve("hyperliquid_api_key") == "secret-1"


def test_wrong_password_rejected(tmp_path):
    path = tmp_path / "vault.enc"
    Vault(password="right", vault_path=path).store("k", "v")
    with pytest.raises(VaultIntegrityError):
        Vault(password="wrong", vault_path=path)


def test_rotate_reencrypts_and_reopens_with_new_password(tmp_path):
    """rotate() must unpack the 3-tuple (regression: it deadlocked on the
    lock and crashed on the unpack) and the vault must reopen with the
    new password only."""
    path = tmp_path / "vault.enc"
    v = Vault(password="old-pass", vault_path=path)
    v.store("k", "value-before-rotate")
    v.rotate(new_password="new-pass")

    reopened = Vault(password="new-pass", vault_path=path)
    assert reopened.retrieve("k") == "value-before-rotate"
    with pytest.raises(VaultIntegrityError):
        Vault(password="old-pass", vault_path=path)


def test_import_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HYPERLIQUID_API_KEY", "env-secret")
    path = tmp_path / "vault.enc"
    v = Vault(password="pw", vault_path=path)
    assert v.import_from_env("hyperliquid_api_key") == 1
    assert v.retrieve("hyperliquid_api_key") == "env-secret"
    # no overwrite by default
    monkeypatch.setenv("HYPERLIQUID_API_KEY", "changed")
    assert v.import_from_env("hyperliquid_api_key") == 0
    assert v.retrieve("hyperliquid_api_key") == "env-secret"
    assert v.import_from_env("hyperliquid_api_key", overwrite=True) == 1
    assert v.retrieve("hyperliquid_api_key") == "changed"


def test_headless_fallback_without_keyring(tmp_path, monkeypatch):
    """No password and no keyring: the vault still works in-process (the
    key is random and non-persisted) instead of crashing."""
    monkeypatch.setattr(vault_mod, "_key_from_keyring", lambda *a, **k: None)
    monkeypatch.setattr(vault_mod, "_save_key_to_keyring", lambda *a, **k: False)
    path = tmp_path / "vault.enc"
    v = Vault(password=None, vault_path=path)
    v.store("k", "in-memory-value")
    assert v.retrieve("k") == "in-memory-value"


def test_concurrent_store_retrieve_no_deadlock(tmp_path):
    """8 threads hammering store/retrieve/delete must complete — a plain
    threading.Lock self-deadlocked on the first store() because _save()
    re-acquires it."""
    path = tmp_path / "vault.enc"
    v = Vault(password="pw", vault_path=path)
    errors: list[BaseException] = []

    def worker(n: int) -> None:
        try:
            for i in range(15):
                v.store(f"key_{n}_{i}", f"val-{n}-{i}")
                v.retrieve(f"key_{n}_{i}")
                if i % 3 == 0:
                    v.delete(f"key_{n}_{i}")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads), "deadlock: a thread never finished"
    assert not errors
