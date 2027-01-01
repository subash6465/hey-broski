"""Device-local encryption for provider credentials.

Encrypted values stay in the data directory. The key lives in Windows
Credential Manager or in a local file with owner-only POSIX permissions.
"""

from __future__ import annotations

import json
import os
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
import keyring
from keyring.errors import KeyringError


class CredentialVault:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.key_path = data_dir / "vault.key"
        self.values_path = data_dir / "credentials.enc.json"
        self._lock = Lock()

    def _windows_cipher(self, *, create: bool = False) -> Fernet | None:
        if os.name == "nt":
            try:
                account = str(self.data_dir.resolve())
                saved = keyring.get_password("Hey Broski vault", account)
                if saved is None and create:
                    saved = Fernet.generate_key().decode("ascii")
                    keyring.set_password("Hey Broski vault", account, saved)
                if saved is not None:
                    return Fernet(saved.encode("ascii"))
            except Exception as exc:
                # The Windows backend can propagate ERROR_NO_SUCH_LOGON_SESSION
                # directly when a process runs without an interactive session.
                if not isinstance(exc, KeyringError) and getattr(exc, "winerror", None) != 1312:
                    raise
        return None

    def _ciphers(self, *, existing_values: bool) -> list[Fernet]:
        source_failed = False
        try:
            windows = self._windows_cipher()
        except Exception:
            # Keyring is a platform backend. Its read or key decoding failure
            # must not prevent trying the portable source.
            windows = None
            source_failed = True
        ciphers = [windows] if windows is not None else []
        try:
            ciphers.append(Fernet(self.key_path.read_bytes()))
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            source_failed = True
        if ciphers:
            return ciphers
        if existing_values:
            raise RuntimeError("The existing vault key could not be found or accessed")
        if source_failed:
            raise RuntimeError("The local vault key could not be read")
        windows = self._windows_cipher(create=True)
        if windows is not None:
            return [windows]
        try:
            descriptor = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(Fernet.generate_key())
        return [Fernet(self.key_path.read_bytes())]

    @staticmethod
    def _read_entry(ciphers: list[Fernet], encrypted: str) -> tuple[Fernet, dict[str, Any]]:
        if not isinstance(encrypted, str) or not encrypted.isascii():
            raise RuntimeError("The local credential vault entry is invalid")
        token = encrypted.encode("ascii")
        for cipher in ciphers:
            try:
                plaintext = cipher.decrypt(token)
            except InvalidToken:
                continue
            try:
                value = json.loads(plaintext)
            except ValueError:
                raise RuntimeError("The local credential vault entry is invalid") from None
            if not isinstance(value, dict):
                raise RuntimeError("The local credential vault entry is invalid")
            return cipher, value
        raise RuntimeError("The local credential vault could not be decrypted")

    def _read(self) -> dict[str, str]:
        try:
            values = json.loads(self.values_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            raise RuntimeError("The local credential vault could not be read") from None
        if not isinstance(values, dict):
            raise RuntimeError("The local credential vault could not be read")
        return values

    def _write(self, values: dict[str, str]) -> None:
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.data_dir,
                                    prefix=".credentials-", suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(values, handle)
            temporary.replace(self.values_path)
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)

    def get(self, name: str) -> dict[str, Any] | None:
        with self._lock:
            values = self._read()
            if name not in values:
                return None
            _, value = self._read_entry(self._ciphers(existing_values=True), values[name])
            return value

    def put(self, name: str, value: dict[str, Any]) -> None:
        with self._lock:
            values = self._read()
            ciphers = self._ciphers(existing_values=bool(values))
            if name in values:
                # A refresh only needs the target's existing key. Keep sibling
                # ciphertext intact even when its key is temporarily unavailable.
                cipher, _ = self._read_entry(ciphers, values[name])
            else:
                # A new entry follows the established key, preferring Credential
                # Manager when both keys are in use.
                used = {self._read_entry(ciphers, token)[0] for token in values.values()}
                cipher = next((candidate for candidate in ciphers if candidate in used), ciphers[0])
            values[name] = cipher.encrypt(json.dumps(value).encode("utf-8")).decode("ascii")
            self._write(values)

    def delete(self, name: str) -> None:
        with self._lock:
            values = self._read()
            if name in values:
                del values[name]
                self._write(values)
