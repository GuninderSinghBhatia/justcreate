"""API keys and the gateway token in the OS keychain (Windows Credential Manager, macOS Keychain),
never in a plain file, for the installed app. Development keeps using .env.

    keychain.set_secret("GROQ_API_KEY", "gsk_...")
    keychain.get_secret("GROQ_API_KEY")

Only the names in SECRET_NAMES are stored. Every entry is under the service "JustCreate". A
machine without a usable keychain (a Linux container, a locked keychain) reads as empty and
refuses writes with KeychainUnavailable, so callers can say so instead of falling back to a file.
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)

SERVICE = "JustCreate"
SECRET_NAMES = ("ANTHROPIC_API_KEY", "GROQ_API_KEY", "GEMINI_API_KEY", "HF_API_KEY")
_backend = None  # tests put an in-memory one here


class KeychainUnavailable(RuntimeError):
    pass


class MemoryKeychain:
    """Stand-in for tests: the same three calls keyring has."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, name: str) -> str | None:
        return self.items.get((service, name))

    def set_password(self, service: str, name: str, value: str) -> None:
        self.items[(service, name)] = value

    def delete_password(self, service: str, name: str) -> None:
        if (service, name) not in self.items:
            raise KeyError(name)
        del self.items[(service, name)]


def _keyring():
    if _backend is not None:
        return _backend
    try:
        import keyring
        from keyring.backends import fail
    except ImportError as err:
        raise KeychainUnavailable("the keyring package is not installed") from err
    if isinstance(keyring.get_keyring(), fail.Keyring):
        raise KeychainUnavailable("no OS keychain on this machine")
    return keyring


def _check(name: str) -> None:
    if name not in (*SECRET_NAMES, "CHATGPT_VAULT_KEY"):
        raise ValueError(f"not a secret this app stores: {name}")


def get_secret(name: str) -> str | None:
    _check(name)
    try:
        return _keyring().get_password(SERVICE, name) or None
    except KeychainUnavailable:
        return None
    except Exception as err:  # noqa: BLE001 - a locked or broken keychain reads as empty
        log.warning("keychain read failed for %s: %s", name, type(err).__name__)
        return None


def set_secret(name: str, value: str) -> None:
    _check(name)
    value = value.strip()
    if not value:
        delete_secret(name)
        return
    try:
        _keyring().set_password(SERVICE, name, value)
    except KeychainUnavailable:
        raise
    except Exception as err:  # noqa: BLE001
        raise KeychainUnavailable(f"couldn't save {name} in the keychain: {type(err).__name__}") from err


def delete_secret(name: str) -> None:
    _check(name)
    try:
        _keyring().delete_password(SERVICE, name)
    except KeychainUnavailable:
        raise
    except Exception:  # noqa: BLE001 - not there: nothing to delete
        pass


def secrets() -> dict[str, str]:
    """Every stored secret (name → value)."""
    return {name: value for name in SECRET_NAMES if (value := get_secret(name))}


def hint(value: str | None) -> str | None:
    """What a settings screen may show of a key: its last 4 characters."""
    return f"…{value[-4:]}" if value and len(value) >= 12 else ("set" if value else None)
