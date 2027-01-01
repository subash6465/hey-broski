import json
import os
from urllib.parse import parse_qs
from unittest.mock import Mock

import httpx
import pytest

from app import credential_vault
from app.connectors import ConnectorService
from app.credential_vault import CredentialVault
from app.repository import Repository


class NoLogonSession(Exception):
    winerror = 1312


@pytest.fixture(autouse=True)
def windows_platform(monkeypatch):
    class WindowsOS:
        name = "nt"

        def __getattr__(self, attribute):
            return getattr(os, attribute)

    monkeypatch.setattr(credential_vault, "os", WindowsOS())


def test_headless_windows_uses_the_same_portable_key_after_restart(tmp_path, monkeypatch):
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


@pytest.mark.parametrize("unreadable", ["windows", "portable", "damaged sibling"])
def test_replacing_a_readable_entry_keeps_an_unreadable_sibling(tmp_path, monkeypatch, unreadable):
    vault = CredentialVault(tmp_path)
    windows_key, portable_key = (credential_vault.Fernet.generate_key() for _ in range(2))
    windows = credential_vault.Fernet(windows_key)
    portable = credential_vault.Fernet(portable_key)
    read_key = Mock(return_value=windows_key.decode("ascii"))
    write_key = Mock()
    monkeypatch.setattr(credential_vault.keyring, "get_password", read_key)
    monkeypatch.setattr(credential_vault.keyring, "set_password", write_key)
    vault.key_path.write_bytes(portable_key)

    target_cipher, sibling_cipher = (windows, portable) if unreadable == "portable" else (portable, windows)
    saved = {
        "target": target_cipher.encrypt(b'{"value":"before"}').decode("ascii"),
        "sibling": sibling_cipher.encrypt(b'{"value":"keep"}').decode("ascii"),
    }
    if unreadable == "windows":
        read_key.side_effect = NoLogonSession
    elif unreadable == "portable":
        vault.key_path.unlink()
    else:
        saved["sibling"] = "damaged token"
    vault.values_path.write_text(json.dumps(saved), encoding="utf-8")

    assert vault.get("target") == {"value": "before"}
    vault.put("target", {"value": "after"})
    contents = vault.values_path.read_bytes()
    updated = json.loads(contents)
    assert updated["sibling"] == saved["sibling"]
    assert json.loads(target_cipher.decrypt(updated["target"].encode("ascii"))) == {"value": "after"}

    for name in ("sibling", "new"):
        with pytest.raises(RuntimeError, match="could not be decrypted"):
            vault.put(name, {"value": "must not be saved"})
        assert vault.values_path.read_bytes() == contents
    write_key.assert_not_called()
    if unreadable == "portable":
        assert not vault.key_path.exists()
        vault.key_path.write_bytes(portable_key)
    else:
        assert vault.key_path.read_bytes() == portable_key
        read_key.side_effect = None
    if unreadable != "damaged sibling":
        assert vault.get("sibling") == {"value": "keep"}


@pytest.mark.asyncio
async def test_refresh_saves_rotated_tokens_during_a_windows_keyring_outage(tmp_path, monkeypatch):
    vault = CredentialVault(tmp_path)
    portable_key = credential_vault.Fernet.generate_key()
    portable = credential_vault.Fernet(portable_key)
    windows = credential_vault.Fernet(credential_vault.Fernet.generate_key())
    sibling = windows.encrypt(b'{"refresh_token":"sibling-refresh"}').decode("ascii")
    vault.key_path.write_bytes(portable_key)
    vault.values_path.write_text(json.dumps({
        "account:fixture": portable.encrypt(b'{"refresh_token":"old-refresh"}').decode("ascii"),
        "account:sibling": sibling,
    }), encoding="utf-8")
    monkeypatch.setattr(credential_vault.keyring, "get_password", Mock(side_effect=NoLogonSession))
    write_key = Mock()
    monkeypatch.setattr(credential_vault.keyring, "set_password", write_key)
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "fixture-client")

    def provider(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "login.microsoftonline.com"
        assert parse_qs(request.content.decode("ascii"))["refresh_token"] == ["old-refresh"]
        return httpx.Response(200, json={"access_token": "new-access", "refresh_token": "new-refresh"})

    async_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(transport=httpx.MockTransport(provider), **kwargs))
    connector = ConnectorService(Repository(tmp_path / "fixture.db"), vault)
    assert await connector.access_token({"id": "fixture", "provider": "outlook"}) == "new-access"
    assert CredentialVault(tmp_path).get("account:fixture") == {
        "access_token": "new-access", "refresh_token": "new-refresh",
    }
    assert json.loads(vault.values_path.read_bytes())["account:sibling"] == sibling
    write_key.assert_not_called()
