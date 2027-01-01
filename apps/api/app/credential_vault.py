"""Device-local encryption for provider credentials.

Encrypted values stay in the data directory. The key lives in Windows
Credential Manager or in a local file with owner-only POSIX permissions.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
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
                if not saved and create:
                    saved = Fernet.generate_key().decode("ascii")
                    keyring.set_password("Hey Broski vault", account, saved)
                if saved:
                    return Fernet(saved.encode("ascii"))
            except Exception as exc:
                # The Windows backend can propagate ERROR_NO_SUCH_LOGON_SESSION
                # directly when a process runs without an interactive session.
                if not isinstance(exc, KeyringError) and getattr(exc, "winerror", None) != 1312:
                    raise
        return None

    def _ciphers(self, *, existing_values: bool) -> list[Fernet]:
        windows = self._windows_cipher()
        ciphers = [windows] if windows is not None else []
        if self.key_path.exists():
            ciphers.append(Fernet(self.key_path.read_bytes()))
        if ciphers:
            return ciphers
        if existing_values:
            raise RuntimeError("The existing vault key could not be found or accessed")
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
    def _decrypt(ciphers: list[Fernet], encrypted: str) -> tuple[Fernet, bytes]:
        token = encrypted.encode("ascii")
        for cipher in ciphers:
            try:
                return cipher, cipher.decrypt(token)
            except InvalidToken:
                continue
        raise RuntimeError("The local credential vault could not be decrypted")

    def _read(self) -> dict[str, str]:
        if not self.values_path.exists():
            return {}
        try:
            return json.loads(self.values_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError("The local credential vault could not be read") from exc

    def get(self, name: str) -> dict[str, Any] | None:
        with self._lock:
            encrypted = self._read().get(name)
            if not encrypted:
                return None
            try:
                _, plaintext = self._decrypt(self._ciphers(existing_values=True), encrypted)
                return json.loads(plaintext)
            except ValueError as exc:
                raise RuntimeError("The local credential vault could not be decrypted") from exc

    def put(self, name: str, value: dict[str, Any]) -> None:
        with self._lock:
            values = self._read()
            ciphers = self._ciphers(existing_values=bool(values))
            if name in values:
                # A refresh only needs the target's existing key. Keep sibling
                # ciphertext intact even when its key is temporarily unavailable.
                cipher, _ = self._decrypt(ciphers, values[name])
            else:
                # A new entry follows the established key, preferring Credential
                # Manager when both keys are in use.
                used = {self._decrypt(ciphers, token)[0] for token in values.values()}
                cipher = next((candidate for candidate in ciphers if candidate in used), ciphers[0])
            values[name] = cipher.encrypt(json.dumps(value).encode("utf-8")).decode("ascii")
            temporary = self.values_path.with_suffix(".tmp")
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(values, handle)
            temporary.replace(self.values_path)

    def delete(self, name: str) -> None:
        with self._lock:
            values = self._read()
            if name in values:
                del values[name]
                temporary = self.values_path.with_suffix(".tmp")
                descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump(values, handle)
                temporary.replace(self.values_path)
