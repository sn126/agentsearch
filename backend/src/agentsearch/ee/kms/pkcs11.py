"""PKCS#11 HSM KEK: `pkcs11:<token label>/<key label>` (CKM_AES_GCM with an AES secret key that stays in the HSM).

Config: AS_KMS_PKCS11_LIB (path of the vendor's PKCS#11 module), AS_KMS_PKCS11_PIN (user PIN). Needs the optional
`python-pkcs11` package, imported lazily (not a core dependency). Each wrap uses a fresh random 12-byte IV and the
associated data as GCM AAD; the stored ciphertext is iv || (ciphertext || 16-byte tag). The session is opened on first
use and calls are serialised with a lock (many HSMs dislike concurrent calls on one session).

Tests inject any object with gcm_encrypt(iv, data, aad) and gcm_decrypt(iv, data, aad) as `session`.
"""
from __future__ import annotations

import os
import threading
from typing import Protocol

from agentsearch.crypto import kms
from agentsearch.crypto.kms import KmsError

IV_LEN = 12


class GcmSession(Protocol):
    def gcm_encrypt(self, iv: bytes, data: bytes, aad: bytes) -> bytes: ...

    def gcm_decrypt(self, iv: bytes, data: bytes, aad: bytes) -> bytes: ...


class _Pkcs11Session:
    def __init__(self, token_label: str, key_label: str):
        try:
            import pkcs11  # type: ignore[import-not-found]
        except ImportError:
            raise KmsError("the PKCS#11 KEK needs the python-pkcs11 package: install python-pkcs11") from None
        lib_path, pin = os.environ.get("AS_KMS_PKCS11_LIB"), os.environ.get("AS_KMS_PKCS11_PIN")
        if not lib_path or not pin:
            raise KmsError("PKCS#11 not configured: set AS_KMS_PKCS11_LIB and AS_KMS_PKCS11_PIN")
        self._p = pkcs11
        try:
            token = pkcs11.lib(lib_path).get_token(token_label=token_label)
            self._session = token.open(user_pin=pin)
            self._key = self._session.get_key(label=key_label, key_type=pkcs11.KeyType.AES,
                                              object_class=pkcs11.ObjectClass.SECRET_KEY)
        except Exception as e:
            raise KmsError(f"PKCS#11 session setup failed ({type(e).__name__})") from None

    def gcm_encrypt(self, iv: bytes, data: bytes, aad: bytes) -> bytes:
        return self._key.encrypt(data, mechanism=self._p.Mechanism.AES_GCM, mechanism_param=(iv, aad, 128))

    def gcm_decrypt(self, iv: bytes, data: bytes, aad: bytes) -> bytes:
        return self._key.decrypt(data, mechanism=self._p.Mechanism.AES_GCM, mechanism_param=(iv, aad, 128))


class Pkcs11Kek:
    def __init__(self, uri: str, session: GcmSession | None = None):
        self.uri = uri
        token, sep, key = uri.removeprefix("pkcs11:").partition("/")
        if not uri.startswith("pkcs11:") or not sep or not token or not key or "/" in key:
            raise KmsError(f"malformed PKCS#11 URI (want pkcs11:<token label>/<key label>): {uri!r}")
        self._labels = (token, key)
        self._session = session
        self._lock = threading.Lock()

    def _sess(self) -> GcmSession:
        if self._session is None:
            self._session = _Pkcs11Session(*self._labels)
        return self._session

    def encrypt(self, plaintext: bytes, associated_data: bytes) -> bytes:
        iv = os.urandom(IV_LEN)
        try:
            with self._lock:
                return iv + bytes(self._sess().gcm_encrypt(iv, plaintext, associated_data))
        except KmsError:
            raise
        except Exception as e:
            raise KmsError(f"{self.uri}: HSM encrypt failed ({type(e).__name__})") from None

    def decrypt(self, ciphertext: bytes, associated_data: bytes) -> bytes:
        if len(ciphertext) <= IV_LEN:
            raise KmsError(f"{self.uri}: ciphertext too short")
        try:
            with self._lock:
                return bytes(self._sess().gcm_decrypt(ciphertext[:IV_LEN], ciphertext[IV_LEN:], associated_data))
        except KmsError:
            raise
        except Exception as e:
            raise KmsError(f"{self.uri}: HSM decrypt failed ({type(e).__name__})") from None


kms.register("pkcs11", Pkcs11Kek)
