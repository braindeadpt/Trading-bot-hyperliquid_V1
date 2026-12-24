"""API key resolution shared by the Liquidate.Fun experiment clients.

Order (plan §1, frozen prereg §7.7): vault first, environment variable as
fallback. The vault import is lazy and best-effort: the probe may run on a
bare host without the repo tree or the keyring backend, and keys arrive
there purely through the environment (the server's /etc/hyperliquid/bot.env).
A missing/corrupt vault is never fatal — the env fallback still applies.

The key value itself is never logged anywhere in this package; logs show at
most the last 4 characters (plan §1).
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


def _vault_lookup(env_name: str) -> Optional[str]:
    """Best-effort vault read. Never raises, never creates a vault file.

    The key name inside the vault is the lower-cased env var name
    (``LIQUIDATEFUN_API_KEY`` -> ``liquidatefun_api_key``), matching the
    vault's own env-fallback convention (``Vault.retrieve``).
    """
    try:
        from src.security.vault import VAULT_PATH, Vault  # lazy, optional
    except Exception:  # vault module unavailable (bare probe host) — fine
        return None
    try:
        if not Path(VAULT_PATH).exists():
            # Do not instantiate Vault against a missing file: the constructor
            # would create an empty vault as a side effect.
            return None
        value = Vault().retrieve(env_name.lower(), fallback_env=False)
        return value or None
    except Exception as exc:  # corrupt vault, keyring backend missing, …
        logger.info("vault lookup for %s unavailable (%s) — env fallback",
                    env_name, type(exc).__name__)
        return None


def resolve_api_key(env_name: str) -> Optional[str]:
    """Resolve an API key: vault first, then the environment.

    Returns the key or ``None`` when absent everywhere. Never raises and
    never logs the value.
    """
    value = _vault_lookup(env_name)
    if value:
        return value
    env_value = (os.environ.get(env_name) or "").strip()
    return env_value or None


def redact(key: Optional[str]) -> str:
    """Log-safe rendering: at most the last 4 characters (plan §1)."""
    if not key:
        return "<unset>"
    return "****" + key[-4:] if len(key) >= 4 else "****"
