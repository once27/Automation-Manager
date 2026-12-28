"""The sealed format of a saved browser state, as the worker writes it (ADR-0020).

A sealed object is ``BFS1 | nonce (12) | AES-256-GCM ciphertext and tag``. The worker
seals and opens states (``browserfleet_worker/session_snapshot.py``); the API opens one
only to check an upload before it replaces the good one, and keeps nothing of it.
"""

import os
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"BFS1"
NONCE_BYTES = 12
TAG_BYTES = 16
KEY_BYTES = 32
# The largest sealed object the API takes; the worker has the same limit.
MAX_SEALED_BYTES = 10 * 1024 * 1024


class SealError(Exception):
    """An object or a key that cannot be used. The text holds nothing of either."""


def new_data_key() -> bytes:
    """The key of one version of one session's state."""
    return os.urandom(KEY_BYTES)


def associated_data(
    *, tenant_id: UUID, session_id: UUID, generation: int, version: int
) -> bytes:
    """What an object is bound to. The worker builds the same bytes."""
    return (
        f"browserfleet-session|v1|{tenant_id}|{session_id}|{generation}|{version}"
    ).encode()


def cipher(key: bytes) -> AESGCM:
    # AESGCM also takes 16 and 24 bytes.
    if len(key) != KEY_BYTES:
        raise SealError("The key is not 32 bytes.")
    return AESGCM(key)


def seal(plaintext: bytes, key: bytes, associated: bytes) -> bytes:
    nonce = os.urandom(NONCE_BYTES)
    return MAGIC + nonce + cipher(key).encrypt(nonce, plaintext, associated)


def open_sealed(sealed: bytes, key: bytes, associated: bytes) -> bytes:
    opener = cipher(key)
    header = len(MAGIC) + NONCE_BYTES
    if len(sealed) > MAX_SEALED_BYTES:
        raise SealError("The object is larger than the limit.")
    if not sealed.startswith(MAGIC) or len(sealed) < header + TAG_BYTES:
        raise SealError("The object is in an unknown format.")
    try:
        return opener.decrypt(sealed[len(MAGIC) : header], sealed[header:], associated)
    except InvalidTag:
        raise SealError("The object is damaged or does not belong here.") from None
