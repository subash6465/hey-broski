import json
import os
from unittest.mock import Mock

import pytest

from app import credential_vault
from app.credential_vault import CredentialVault


@pytest.fixture(autouse=True)
def windows_platform(monkeypatch):
    class WindowsOS:
        name = "nt"

        def __getattr__(self, attribute):
            return getattr(os, attribute)

    monkeypatch.setattr(credential_vault, "os", WindowsOS())


def test_headless_windows_uses_the_same_portable_key_after_restart(tmp_path, monkeypatch):
    class NoLogonSession(Exception):
        winerror = 1312

    monkeypatch.setattr(credential_vault.keyring, "get_password", Mock(return_value=None))
    write_key = Mock(side_effect=NoLogonSession)
    monkeypatch.setattr(credential_vault.keyring, "set_password", write_key)
    vault = CredentialVault(tmp_path)
    vault.put("test", {"value": "fixture"})
    assert vault.key_path.is_file()
    assert CredentialVault(tmp_path).get("test") == {"value": "fixture"}
    write_key.assert_called_once()


def test_missing_windows_key_preserves_existing_ciphertext(tmp_path, monkeypatch):
    read_key = Mock(return_value=credential_vault.Fernet.generate_key().decode("ascii"))
    monkeypatch.setattr(credential_vault.keyring, "get_password", read_key)
    write_key = Mock()
    monkeypatch.setattr(credential_vault.keyring, "set_password", write_key)

    vault = CredentialVault(tmp_path)
    vault.put("test", {"value": "fixture"})
    saved = vault.values_path.read_bytes()
    read_key.return_value = None
    with pytest.raises(RuntimeError, match="existing vault key"):
        vault.put("other", {"value": "fixture"})
    assert vault.values_path.read_bytes() == saved
    assert not vault.key_path.exists()
    write_key.assert_not_called()


@pytest.mark.parametrize("established_keys", ["windows", "portable", "mixed"])
def test_upgrade_retains_existing_vault_keys(tmp_path, monkeypatch, established_keys):
    windows_key, portable_key = (credential_vault.Fernet.generate_key() for _ in range(2))
    windows = credential_vault.Fernet(windows_key)
    portable = credential_vault.Fernet(portable_key)
    monkeypatch.setattr(credential_vault.keyring, "get_password", Mock(return_value=windows_key.decode("ascii")))
    write_key = Mock()
    monkeypatch.setattr(credential_vault.keyring, "set_password", write_key)
    vault = CredentialVault(tmp_path)
    vault.key_path.write_bytes(portable_key)
    established = {"mixed": {"windows": windows, "portable": portable},
                   "windows": {"windows": windows}, "portable": {"portable": portable}}[established_keys]
    original = {name: cipher.encrypt(b'{"value":"original"}').decode("ascii") for name, cipher in established.items()}
    vault.values_path.write_text(json.dumps(original), encoding="utf-8")

    for name in original:
        assert vault.get(name) == {"value": "original"}
    vault.put("new", {"value": "new"})
    added = json.loads(vault.values_path.read_text(encoding="utf-8"))
    assert {name: added[name] for name in original} == original
    expected_new_cipher = portable if established_keys == "portable" else windows
    assert json.loads(expected_new_cipher.decrypt(added["new"].encode("ascii"))) == {"value": "new"}

    for name, cipher in established.items():
        vault.put(name, {"value": "updated"})
        updated = json.loads(vault.values_path.read_text(encoding="utf-8"))
        assert json.loads(cipher.decrypt(updated[name].encode("ascii"))) == {"value": "updated"}
    assert vault.key_path.read_bytes() == portable_key
    write_key.assert_not_called()
