"""Crear la cuenta de sincronización, unir un equipo y cambiar la frase."""
from __future__ import annotations

from katphi_sync_i18n import tr
import json
from typing import Optional

from .backends import BackendError, StorageBackend
from .crypto import (CryptoError, check_passphrase_strength, generate_account_key,
                     unwrap_account_key, wrap_account_key)
from .engine import KEYS_FILE


def read_keys(backend: StorageBackend) -> Optional[dict]:
    raw = backend.read(KEYS_FILE)
    if raw is None:
        return None
    try:
        keys = json.loads(raw.decode("utf-8"))
    except ValueError as e:
        raise CryptoError(tr("keys.json dañado: {e}", e=e)) from e
    if not isinstance(keys, dict):
        raise CryptoError(tr("keys.json dañado."))
    return keys


def account_exists(backend: StorageBackend) -> bool:
    return read_keys(backend) is not None


def _write_keys(backend: StorageBackend, keys: dict) -> None:
    backend.write(KEYS_FILE, json.dumps(keys, indent=2).encode("utf-8"))


def create_account(backend: StorageBackend, passphrase: str, **kdf) -> bytes:
    """Primer equipo: genera la clave de cuenta y la guarda envuelta con la frase."""
    problem = check_passphrase_strength(passphrase)
    if problem:
        raise CryptoError(problem)
    if account_exists(backend):
        raise BackendError(tr("Ya hay una cuenta de Katphi Sync en ese almacenamiento: "
                           "únete a ella con su frase."))
    account_key = generate_account_key()
    _write_keys(backend, wrap_account_key(account_key, passphrase, **kdf))
    return account_key


def join_account(backend: StorageBackend, passphrase: str) -> bytes:
    """Otro equipo: recupera la clave de cuenta con la frase."""
    keys = read_keys(backend)
    if keys is None:
        raise BackendError(tr("No hay ninguna cuenta de Katphi Sync en ese almacenamiento."))
    return unwrap_account_key(keys, passphrase)


def change_passphrase(backend: StorageBackend, account_key: bytes, old_passphrase: str,
                      new_passphrase: str, **kdf) -> None:
    """Reenvuelve la clave de cuenta. Los datos no cambian: los demás equipos
    siguen sincronizando; la frase nueva solo hace falta para unir equipos."""
    problem = check_passphrase_strength(new_passphrase)
    if problem:
        raise CryptoError(problem)
    keys = read_keys(backend)
    if keys is None:
        raise BackendError(tr("No hay ninguna cuenta de Katphi Sync en ese almacenamiento."))
    if unwrap_account_key(keys, old_passphrase) != account_key:
        raise CryptoError(tr("La cuenta del almacenamiento no es la de este equipo."))
    _write_keys(backend, wrap_account_key(account_key, new_passphrase, **kdf))
