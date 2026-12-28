"""The master keys that wrap the data keys of saved states (ADR-0020).

They are read from the file that ``BROWSERFLEET_SESSION_KEY_FILE`` names, by API
processes and the admin CLI only::

    {"active": "k1", "keys": {"k1": "<32 random bytes in base64>"}}

Losing the file loses every saved state. ``KeyProvider`` is what the rest of the code
asks, so that a key service can take the file's place.
"""

import base64
import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol, cast

from cryptography.exceptions import InvalidTag
from sqlalchemy import select
from sqlalchemy.orm import Session

from browserfleet_api.db.models import SessionSnapshot
from browserfleet_api.sessions.crypto import (
    KEY_BYTES,
    NONCE_BYTES,
    TAG_BYTES,
    SealError,
    associated_data,
    cipher,
)

KEY_FILE_ENV = "BROWSERFLEET_SESSION_KEY_FILE"
_KEY_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_MAX_FILE_BYTES = 64 * 1024


class SessionKeyError(Exception):
    """A key file that cannot be used, or a key that is not there.

    The text never holds a key or what the file says.
    """


class KeyProvider(Protocol):
    @property
    def active_key_id(self) -> str:
        """The key that new data keys are wrapped with."""
        ...

    def has(self, key_id: str) -> bool: ...

    def wrap(self, data_key: bytes, associated: bytes) -> tuple[str, bytes]:
        """The ID of the key used, and the wrapped data key."""
        ...

    def unwrap(self, key_id: str, wrapped: bytes, associated: bytes) -> bytes:
        """The data key; ``associated`` must be what it was wrapped with."""
        ...


def _bound(key_id: str, associated: bytes) -> bytes:
    return associated + b"|" + key_id.encode()


class KeyringFile:
    """The keys of one key file, held in memory."""

    def __init__(self, active: str, keys: Mapping[str, bytes]) -> None:
        if active not in keys:
            raise SessionKeyError("the active key is not in the key file")
        if any(
            not _KEY_ID.fullmatch(key_id) or len(key) != KEY_BYTES
            for key_id, key in keys.items()
        ):
            raise SessionKeyError(
                "every key needs an ID of 1 to 64 letters, digits, '.', '_' or '-' "
                f"and {KEY_BYTES} bytes"
            )
        self._active = active
        self._keys = dict(keys)

    def __repr__(self) -> str:
        return f"KeyringFile(active={self._active!r})"

    @classmethod
    def read(cls, path: Path) -> "KeyringFile":
        try:
            with path.open("rb") as file:
                raw = file.read(_MAX_FILE_BYTES + 1)
        except OSError:
            raise SessionKeyError("the key file cannot be read") from None
        if len(raw) > _MAX_FILE_BYTES:
            raise SessionKeyError("the key file is too large")
        # Raised outside the ``except``: the parser's error holds what it read.
        parsed: tuple[str, dict[str, bytes]] | None = None
        try:
            document = json.loads(raw.decode("utf-8-sig"))
            active = document["active"]
            encoded = cast("dict[str, str]", document["keys"])
            keys = {
                key_id: base64.b64decode(value, validate=True)
                for key_id, value in encoded.items()
            }
            if isinstance(active, str):
                parsed = (active, keys)
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            pass
        if parsed is None:
            raise SessionKeyError(
                'the key file is not {"active": "<id>", "keys": {"<id>": "<base64>"}}'
            )
        return cls(*parsed)

    @property
    def active_key_id(self) -> str:
        return self._active

    def has(self, key_id: str) -> bool:
        return key_id in self._keys

    def wrap(self, data_key: bytes, associated: bytes) -> tuple[str, bytes]:
        key_id = self._active
        nonce = os.urandom(NONCE_BYTES)
        sealed = cipher(self._keys[key_id]).encrypt(
            nonce, data_key, _bound(key_id, associated)
        )
        return key_id, nonce + sealed

    def unwrap(self, key_id: str, wrapped: bytes, associated: bytes) -> bytes:
        key = self._keys.get(key_id)
        if key is None:
            raise SessionKeyError("a data key was wrapped with a key that is not here")
        data_key: bytes | None = None
        if len(wrapped) == NONCE_BYTES + KEY_BYTES + TAG_BYTES:
            try:
                data_key = cipher(key).decrypt(
                    wrapped[:NONCE_BYTES],
                    wrapped[NONCE_BYTES:],
                    _bound(key_id, associated),
                )
            except InvalidTag:
                pass
        if data_key is None:
            raise SealError("The wrapped key is damaged or does not belong here.")
        return data_key


def load_key_provider(environ: Mapping[str, str] | None = None) -> KeyProvider | None:
    """None when no key file is named: sessions are off.

    A file that is named and cannot be used raises ``SessionKeyError``.
    """
    name = (os.environ if environ is None else environ).get(KEY_FILE_ENV, "").strip()
    return KeyringFile.read(Path(name)) if name else None


def unknown_key_ids(session: Session, provider: KeyProvider) -> list[str]:
    """Key IDs that stored data keys name and ``provider`` lacks.

    For a check at startup, across all tenants: it returns IDs only.
    """
    stored = session.scalars(
        select(SessionSnapshot.key_id)
        .where(SessionSnapshot.wrapped_key.is_not(None))
        .distinct()
    )
    return sorted(key_id for key_id in stored if not provider.has(key_id))


def unopenable_key_ids(session: Session, provider: KeyProvider) -> list[str]:
    """Key IDs that ``provider`` has and that do not open what was wrapped with them.

    A key file that was made again under the same ID is one. One stored data key is
    tried for each ID, the oldest. For the same check as ``unknown_key_ids``.
    """
    samples = session.scalars(
        select(SessionSnapshot)
        .where(SessionSnapshot.wrapped_key.is_not(None))
        .distinct(SessionSnapshot.key_id)
        .order_by(SessionSnapshot.key_id, SessionSnapshot.created_at)
    )
    wrong: list[str] = []
    for snapshot in samples:
        if snapshot.wrapped_key is None or not provider.has(snapshot.key_id):
            continue
        try:
            provider.unwrap(
                snapshot.key_id,
                snapshot.wrapped_key,
                associated_data(
                    tenant_id=snapshot.tenant_id,
                    session_id=snapshot.session_id,
                    generation=snapshot.generation,
                    version=snapshot.version,
                ),
            )
        except SealError:
            wrong.append(snapshot.key_id)
    return wrong
