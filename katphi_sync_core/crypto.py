"""
Cifrado de extremo a extremo de Katphi Sync.

- Clave de cuenta: 32 bytes aleatorios, generados en el primer equipo. Nunca
  sale de los equipos del usuario en claro.
- Frase de sincronización: la escribe el usuario en cada equipo nuevo. Con
  scrypt (sal aleatoria) se deriva la clave que envuelve a la de cuenta; el
  resultado (keys.json) es lo único que se guarda en el almacenamiento junto
  a los datos. Cambiar la frase solo reenvuelve la clave de cuenta.
- Datos: JSON comprimido con zlib y cifrado con AES-256-GCM. La clave de cada
  uso sale de la de cuenta con HKDF, y el AAD liga cada bloque a su ruta
  (dispositivo y colección): un bloque no se puede mover a otro sitio ni
  cambiar por otro sin que falle el descifrado.

El servidor (carpeta sincronizada, WebDAV...) solo ve nombres de fichero
opacos (ids aleatorios de dispositivo y nombres de colección) y bytes cifrados.
"""
from __future__ import annotations

from katphi_sync_i18n import tr
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import zlib
from typing import Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

KEY_LEN = 32
NONCE_LEN = 12
BLOB_MAGIC = b"KSY1"
KEYS_VERSION = 1
MIN_PASSPHRASE_LEN = 10

# scrypt: ~64 MiB y ~0,3 s en un portátil actual. Se guardan en keys.json para
# poder subirlos en el futuro sin romper cuentas existentes.
SCRYPT_N = 2 ** 16
SCRYPT_R = 8
SCRYPT_P = 1


class CryptoError(Exception):
    """Datos dañados, manipulados o cifrados con otra clave."""


class WrongPassphrase(CryptoError):
    pass


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"), validate=True)


def generate_account_key() -> bytes:
    return secrets.token_bytes(KEY_LEN)


def _scrypt(passphrase: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    normalized = " ".join(passphrase.split())   # espacios de más no cambian la frase
    return Scrypt(salt=salt, length=KEY_LEN, n=n, r=r, p=p).derive(normalized.encode("utf-8"))


def check_passphrase_strength(passphrase: str) -> Optional[str]:
    """Motivo por el que la frase es demasiado débil, o None si vale."""
    text = " ".join((passphrase or "").split())
    if len(text) < MIN_PASSPHRASE_LEN:
        return tr("La frase debe tener al menos {MIN_PASSPHRASE_LEN} caracteres.", MIN_PASSPHRASE_LEN=MIN_PASSPHRASE_LEN)
    if len(set(text)) < 5:
        return tr("La frase repite demasiado los mismos caracteres.")
    return None


def wrap_account_key(account_key: bytes, passphrase: str,
                     n: int = SCRYPT_N, r: int = SCRYPT_R, p: int = SCRYPT_P) -> dict:
    """keys.json: la clave de cuenta cifrada con la frase."""
    salt = secrets.token_bytes(16)
    kek = _scrypt(passphrase, salt, n, r, p)
    nonce = secrets.token_bytes(NONCE_LEN)
    wrapped = AESGCM(kek).encrypt(nonce, account_key, b"katphi-sync|account-key|v1")
    return {
        "version": KEYS_VERSION,
        "kdf": {"name": "scrypt", "n": n, "r": r, "p": p, "salt": _b64(salt)},
        "wrapped_key": _b64(nonce + wrapped),
        "key_id": key_id(account_key),
        "created": time.time(),
    }


def unwrap_account_key(keys: dict, passphrase: str) -> bytes:
    try:
        if keys.get("version") != KEYS_VERSION or keys["kdf"]["name"] != "scrypt":
            raise CryptoError(tr("Formato de claves no compatible con esta versión de Katphi Sync."))
        kdf = keys["kdf"]
        kek = _scrypt(passphrase, _unb64(kdf["salt"]), int(kdf["n"]), int(kdf["r"]),
                      int(kdf["p"]))
        blob = _unb64(keys["wrapped_key"])
    except (KeyError, TypeError, ValueError) as e:
        raise CryptoError(tr("keys.json dañado: {e}", e=e)) from e
    try:
        account_key = AESGCM(kek).decrypt(blob[:NONCE_LEN], blob[NONCE_LEN:],
                                          b"katphi-sync|account-key|v1")
    except InvalidTag:
        raise WrongPassphrase(tr("La frase de sincronización no es correcta.")) from None
    if keys.get("key_id") and not hmac.compare_digest(keys["key_id"], key_id(account_key)):
        raise CryptoError(tr("keys.json no corresponde a su clave."))
    return account_key


def key_id(account_key: bytes) -> str:
    """Huella pública de la clave (detecta que otro equipo la cambió)."""
    return hashlib.sha256(b"katphi-sync|key-id|" + account_key).hexdigest()[:16]


def _subkey(account_key: bytes, purpose: str) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=KEY_LEN, salt=None,
                info=f"katphi-sync|{purpose}|v1".encode()).derive(account_key)


def encrypt_json(account_key: bytes, obj, aad: str) -> bytes:
    plain = zlib.compress(json.dumps(obj, ensure_ascii=False, separators=(",", ":"),
                                     sort_keys=True).encode("utf-8"), 6)
    nonce = os.urandom(NONCE_LEN)
    ct = AESGCM(_subkey(account_key, "data")).encrypt(nonce, plain, aad.encode("utf-8"))
    return BLOB_MAGIC + nonce + ct


def decrypt_json(account_key: bytes, blob: bytes, aad: str):
    if not blob or not blob.startswith(BLOB_MAGIC) or len(blob) < 4 + NONCE_LEN + 16:
        raise CryptoError(tr("Bloque de datos no reconocido."))
    nonce = blob[4:4 + NONCE_LEN]
    try:
        plain = AESGCM(_subkey(account_key, "data")).decrypt(nonce, blob[4 + NONCE_LEN:],
                                                             aad.encode("utf-8"))
    except InvalidTag:
        raise CryptoError(tr("No se pudo descifrar (clave distinta o datos manipulados).")) from None
    try:
        return json.loads(zlib.decompress(plain).decode("utf-8"))
    except (zlib.error, ValueError) as e:
        raise CryptoError(tr("Bloque dañado: {e}", e=e)) from e


def record_hash(data) -> str:
    """Huella estable del contenido de un registro (detecta cambios locales)."""
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
