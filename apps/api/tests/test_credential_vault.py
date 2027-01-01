import json
import os
from urllib.parse import parse_qs
from unittest.mock import Mock

import httpx
import pytest

from app import credential_vault
from app.connectors import ConnectorService
from app.credential_vault import CredentialVault
from app.mail_sync import MailSync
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


@pytest.mark.parametrize("failure", ["file unreadable", "file malformed", "keyring error", "keyring malformed"])
def test_key_loading_failure_keeps_healthy_source_usable(tmp_path, monkeypatch, failure):
    vault = CredentialVault(tmp_path)
    windows_key, portable_key = (credential_vault.Fernet.generate_key() for _ in range(2))
    windows = credential_vault.Fernet(windows_key)
    portable = credential_vault.Fernet(portable_key)
    read_key, write_key = Mock(return_value=windows_key.decode("ascii")), Mock()
    monkeypatch.setattr(credential_vault.keyring, "get_password", read_key)
    monkeypatch.setattr(credential_vault.keyring, "set_password", write_key)
    portable_contents = b"malformed key" if failure == "file malformed" else portable_key
    vault.key_path.write_bytes(portable_contents)
    target, sibling = (windows, portable) if failure.startswith("file") else (portable, windows)
    original = {
        "target": target.encrypt(b'{"value":"before"}').decode("ascii"),
        "sibling": sibling.encrypt(b'{"value":"keep"}').decode("ascii"),
    }
    vault.values_path.write_text(json.dumps(original), encoding="utf-8")

    read_bytes = type(vault.key_path).read_bytes

    def locked_read(path):
        if path == vault.key_path:
            raise PermissionError("fixture key file locked")
        return read_bytes(path)

    if failure == "file unreadable":
        monkeypatch.setattr(type(vault.key_path), "read_bytes", locked_read)
    elif failure == "keyring error":
        read_key.side_effect = OSError("fixture keyring unavailable")
    elif failure == "keyring malformed":
        read_key.return_value = "invalid key from backend"

    assert vault.get("target") == {"value": "before"}
    vault.put("target", {"value": "after"})
    assert vault.get("target") == {"value": "after"}
    updated = json.loads(vault.values_path.read_bytes())
    assert updated["sibling"] == original["sibling"]
    assert json.loads(target.decrypt(updated["target"].encode("ascii"))) == {"value": "after"}
    with pytest.raises(RuntimeError, match="could not be decrypted"):
        vault.put("new", {"value": "must not be saved"})
    assert json.loads(vault.values_path.read_bytes()) == updated

    vault.delete("sibling")
    vault.put("new", {"value": "new"})
    new_token = json.loads(vault.values_path.read_bytes())["new"]
    assert json.loads(target.decrypt(new_token.encode("ascii"))) == {"value": "new"}
    assert read_bytes(vault.key_path) == portable_contents
    write_key.assert_not_called()


@pytest.mark.parametrize("payload", [b"{broken", b"null", b'["value"]'])
def test_authenticated_non_object_payload_cannot_be_replaced(tmp_path, monkeypatch, payload):
    vault = CredentialVault(tmp_path)
    key = credential_vault.Fernet.generate_key()
    cipher = credential_vault.Fernet(key)
    vault.key_path.write_bytes(key)
    monkeypatch.setattr(credential_vault.keyring, "get_password", Mock(return_value=None))
    write_key = Mock()
    monkeypatch.setattr(credential_vault.keyring, "set_password", write_key)
    vault.values_path.write_text(json.dumps({"damaged": cipher.encrypt(payload).decode("ascii")}), encoding="utf-8")
    original = vault.values_path.read_bytes()

    with pytest.raises(RuntimeError):
        vault.put("damaged", {"value": "must not replace"})
    with pytest.raises(RuntimeError):
        vault.put("new", {"value": "must not be added"})
    with pytest.raises(RuntimeError):
        vault.get("damaged")
    assert vault.values_path.read_bytes() == original
    assert vault.key_path.read_bytes() == key
    write_key.assert_not_called()


@pytest.mark.parametrize("populated", [True, False])
def test_no_usable_key_keeps_broken_sources_untouched(tmp_path, monkeypatch, populated):
    vault = CredentialVault(tmp_path)
    vault.key_path.write_bytes(b"malformed key")
    monkeypatch.setattr(credential_vault.keyring, "get_password", Mock(side_effect=OSError("fixture keyring error")))
    write_key = Mock()
    monkeypatch.setattr(credential_vault.keyring, "set_password", write_key)
    saved = b'{"existing":"fixture ciphertext"}'
    if populated:
        vault.values_path.write_bytes(saved)
        with pytest.raises(RuntimeError, match="existing vault key"):
            vault.get("existing")
    with pytest.raises(RuntimeError, match="vault key"):
        vault.put("new", {"value": "must not be saved"})
    if populated:
        assert vault.values_path.read_bytes() == saved
    else:
        assert not vault.values_path.exists()
    assert vault.key_path.read_bytes() == b"malformed key"
    write_key.assert_not_called()


def test_empty_windows_credential_is_not_replaced_when_vault_is_new(tmp_path, monkeypatch):
    vault = CredentialVault(tmp_path)
    monkeypatch.setattr(credential_vault.keyring, "get_password", Mock(return_value=""))
    write_key = Mock()
    monkeypatch.setattr(credential_vault.keyring, "set_password", write_key)
    with pytest.raises(RuntimeError, match="vault key"):
        vault.put("new", {"value": "must not be saved"})
    assert not vault.values_path.exists()
    assert not vault.key_path.exists()
    write_key.assert_not_called()


@pytest.mark.asyncio
async def test_refresh_replace_failure_preserves_vault_and_fails_sync_job(tmp_path, monkeypatch):
    vault = CredentialVault(tmp_path)
    vault.key_path.write_bytes(credential_vault.Fernet.generate_key())
    monkeypatch.setattr(credential_vault.keyring, "get_password", Mock(return_value=None))
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "fixture-client")
    repository = Repository(tmp_path / "fixture.db")
    repository.initialize()
    account = repository.upsert_account("outlook", "fixture@example.test", "Fixture")
    account_id = account["id"]
    repository.save_sync_preferences(account_id, 12, 24, True)
    entry = f"account:{account_id}"
    vault.put(entry, {"refresh_token": "old-refresh"})
    original = vault.values_path.read_bytes()

    def provider(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/token")
        return httpx.Response(200, json={"access_token": "new-access", "refresh_token": "new-refresh"})

    async_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: async_client(transport=httpx.MockTransport(provider), **kwargs))
    replace = type(vault.values_path).replace

    def fail_replace(source, target):
        if target == vault.values_path:
            assert json.loads(source.read_bytes())[entry] != json.loads(original)[entry]
            raise PermissionError("fixture filesystem detail")
        return replace(source, target)

    monkeypatch.setattr(type(vault.values_path), "replace", fail_replace)
    sync = MailSync(repository, ConnectorService(repository, vault))
    await sync.run(account_id, manual=True)

    assert repository.get_sync_job(account_id)["status"] == "failed"
    assert repository.get_sync_job(account_id)["error"] == "The local credential vault could not save refreshed mailbox credentials"
    assert repository.get_account(account_id)["sync_error"] == repository.get_sync_job(account_id)["error"]
    assert vault.values_path.read_bytes() == original
    assert vault.get(entry) == {"refresh_token": "old-refresh"}
    assert not list(tmp_path.glob("*.tmp"))
