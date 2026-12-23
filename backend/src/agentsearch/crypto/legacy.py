"""Read-only access to secrets stored before envelope encryption: Fernet tokens under AS_SECRET_KEY (comma-separated keys), with
the tenant id bound into the plaintext as `<tenant id>:<secret>`. Nothing writes this format any more;
`agentsearch secrets reencrypt` moves every value to the envelope format, after which AS_SECRET_KEY can be removed."""
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from agentsearch.config import settings


class LegacyError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def configured() -> bool:
    return bool((settings().secret_key or "").strip())


def _fernet() -> MultiFernet:
    keys = [k.strip() for k in (settings().secret_key or "").split(",") if k.strip()]
    if not keys:
        raise LegacyError("secret_key_missing", "this value was stored with AS_SECRET_KEY (pre-envelope format), "
                          "which is not set; restore it and run `agentsearch secrets reencrypt`")
    try:
        return MultiFernet([Fernet(k.encode()) for k in keys])
    except ValueError:
        raise LegacyError("secret_key_invalid", "AS_SECRET_KEY is not a valid Fernet key") from None


def encrypt(tenant_id: UUID | str, secret: str) -> str:
    """Only for tests and the re-encryption drill: produce a legacy value."""
    return _fernet().encrypt(f"{tenant_id}:{secret}".encode()).decode()


def decrypt(tenant_id: UUID | str, token: str) -> str:
    try:
        plain = _fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        raise LegacyError("secret_undecryptable",
                          "the stored secret cannot be decrypted (AS_SECRET_KEY changed?)") from None
    tid, sep, secret = plain.partition(":")
    if not sep or tid != str(tenant_id):
        raise LegacyError("secret_undecryptable", "the stored secret does not belong to this workspace")
    return secret
