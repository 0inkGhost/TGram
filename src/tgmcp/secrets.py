import hmac
import json
import os
import re
from hashlib import sha256
from pathlib import Path
from typing import Protocol

from cryptography.fernet import Fernet, InvalidToken

from .db import Store


class Vault(Protocol):
    def get_password(self, service: str, username: str) -> str | None: ...

    def set_password(self, service: str, username: str, password: str) -> None: ...


def windows_vault() -> Vault:
    if os.name != "nt":
        raise RuntimeError("WINDOWS_CREDENTIAL_MANAGER_REQUIRED")
    from keyring.backends.Windows import WinVaultKeyring

    return WinVaultKeyring()


def platform_vault(platform) -> Vault:
    if platform == "win32":
        return windows_vault()
    if platform not in {"darwin", "linux"}:
        raise RuntimeError("PLATFORM_UNSUPPORTED")
    code = "MACOS_KEYCHAIN_UNAVAILABLE" if platform == "darwin" else "LINUX_SECRET_SERVICE_UNAVAILABLE"
    try:
        if platform == "darwin":
            from keyring.backends.macOS import Keyring
        else:
            from keyring.backends.SecretService import Keyring
        backend = Keyring()
        if backend.priority <= 0:
            raise RuntimeError(code)
    except Exception:  # noqa: BLE001 - No default or plaintext backend fallback.
        raise RuntimeError(code) from None
    return backend


def _store_vault_service(database: Path) -> str:
    path_hash = sha256(os.path.normcase(str(database)).encode("utf-8")).hexdigest()
    return f"tgmcp:{path_hash}"


def bound_history_vault_service(database: Path) -> str:
    return f"{_store_vault_service(database.resolve())}:bound-history"


def bound_history_delivery(store: Store, name: str):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name):
        raise ValueError("BOUND_HISTORY_CREDENTIAL_NAME_INVALID")
    service = bound_history_vault_service(store.path)

    def deliver(token):
        try:
            vault = windows_vault()
            occupied = vault.get_password(service, name) is not None
            # WinVault places the latest username at the service address.
            # Its exact-username lookup misses case variants of that entry.
            # The keyring username resolver falls back to None@service.
            # Inspect the same physical targets that WinVault writes instead.
            from keyring.backends.Windows import WinVaultKeyring
            if not occupied and isinstance(vault, WinVaultKeyring):
                primary = vault._read_credential(service)
                if primary is not None:
                    # WinVault moves this entry before writing the new one.
                    # A legacy compound record may already own that target.
                    username = primary["UserName"]
                    move_target = vault._compound_name(username, service)
                    occupied = (username.casefold() == name.casefold()
                                or vault._read_credential(move_target) is not None)
            if not occupied:
                vault.set_password(service, name, token)
        except Exception:  # noqa: BLE001 - never disclose credential backend diagnostics
            raise RuntimeError("BOUND_HISTORY_CREDENTIAL_DELIVERY_FAILED") from None
        if occupied:
            raise ValueError("BOUND_HISTORY_CREDENTIAL_DESTINATION_EXISTS")

    return deliver


class SessionCipher:
    def __init__(self, vault: Vault, store: Store):
        self.vault = vault
        self.store = store
        self.service = _store_vault_service(store.path)

    def save_api_credentials(self, api_id: int, api_hash: str):
        if api_id <= 0 or len(api_hash) != 32 or not all(c in "0123456789abcdefABCDEF" for c in api_hash):
            raise ValueError("TELEGRAM_API_CREDENTIALS_INVALID")
        value = json.dumps([api_id, api_hash.lower()])
        with self.store.transaction(immediate=True) as db:
            previous = self.vault.get_password(self.service, "telegram-api")
            if previous != value and db.execute("SELECT 1 FROM accounts LIMIT 1").fetchone():
                raise RuntimeError("TELEGRAM_API_CREDENTIALS_IN_USE")
            if previous != value:
                self.vault.set_password(self.service, "telegram-api", value)

    def api_credentials(self):
        value = self.vault.get_password(self.service, "telegram-api")
        if value is None:
            raise RuntimeError("TELEGRAM_API_CREDENTIALS_MISSING")
        api_id, api_hash = json.loads(value)
        return api_id, api_hash

    def encrypt(self, session: str) -> bytes:
        return self._fernet(create=True).encrypt(session.encode("utf-8"))

    def decrypt(self, ciphertext: bytes) -> str:
        try:
            return self._fernet(create=False).decrypt(ciphertext).decode("utf-8")
        except (InvalidToken, UnicodeDecodeError):
            raise RuntimeError("SESSION_DECRYPTION_FAILED") from None

    def phone_digest(self, phone: str) -> bytes:
        digits = phone.removeprefix("+")
        if not digits.isascii() or not digits.isdecimal() or not 6 <= len(digits) <= 15:
            raise ValueError("TELEGRAM_PHONE_INVALID")
        key = self._key(create=False).encode("ascii")
        return hmac.digest(key, b"tgmcp-account-phone-v1:" + digits.encode("ascii"), "sha256")

    def _fernet(self, *, create: bool) -> Fernet:
        value = self._key(create=create)
        try:
            return Fernet(value)
        except (TypeError, ValueError):
            raise RuntimeError("SESSION_KEY_INVALID") from None

    def _key(self, *, create: bool) -> str:
        with self.store.transaction(immediate=create) as db:
            value = self.vault.get_password(self.service, "session-key")
            if value is None:
                if not create or db.execute("SELECT 1 FROM accounts LIMIT 1").fetchone():
                    raise RuntimeError("SESSION_KEY_MISSING")
                value = Fernet.generate_key().decode("ascii")
                self.vault.set_password(self.service, "session-key", value)
        return value
