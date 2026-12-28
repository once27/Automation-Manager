"""The saved browser state of a persistent session, sealed for storage.

The state is what Playwright's ``storage_state(indexed_db=True)`` returns: cookies,
``localStorage`` and IndexedDB. It is a login, so it stays in memory here, nothing is
logged, and no error carries any of it.

Not kept: ``sessionStorage``, service workers and caches; a ``Blob`` or ``CryptoKey``
stored in IndexedDB comes back as an empty object.

A sealed object is ``BFS1 | nonce (12) | AES-256-GCM ciphertext and tag``. Inside is
gzip of ``{"format": 1, "browser": ..., "playwright": ..., "state": ...}``. The
associated data ties it to one tenant, session, generation and version.
"""

import base64
import gzip
import hashlib
import json
import os
import zlib
from collections.abc import Collection, Mapping
from importlib.metadata import version as package_version
from typing import Any, Literal, cast
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from playwright.async_api import StorageState

from browserfleet_worker.job_secrets import is_exact_origin

MAX_STATE_BYTES = 10 * 1024 * 1024
"""The largest state, as JSON before compression."""
MAX_SEALED_BYTES = MAX_STATE_BYTES
"""The largest sealed object; also the most to download."""
KEY_BYTES = 32

_MAGIC = b"BFS1"
_NONCE_BYTES = 12
_TAG_BYTES = 16
_PAYLOAD_FORMAT = 1

Reason = Literal[
    "too_large",
    "bad_key",
    "bad_origins",
    "unsupported_format",
    "not_openable",
    "invalid_state",
    "wrong_browser",
]

_MESSAGES: dict[Reason, str] = {
    "too_large": "The session state is larger than the limit.",
    "bad_key": "The session key is not 32 bytes.",
    "bad_origins": "A website of the session is not an exact origin.",
    "unsupported_format": "The saved session state is in an unknown format.",
    "not_openable": "The saved session state is damaged or does not belong here.",
    "invalid_state": "The session state is not in the expected shape.",
    "wrong_browser": "The session state was saved by another browser.",
}


class SessionSnapshotError(Exception):
    """Why a state could not be sealed or opened. The text is fixed.

    Raised outside the ``except`` blocks: a JSON or Unicode error holds the whole
    text it failed on, and must not stay attached as the context.
    """

    def __init__(self, reason: Reason) -> None:
        super().__init__(_MESSAGES[reason])
        self.reason: Reason = reason


def decode_key(text: str) -> bytes:
    """The data key of a grant, from base64."""
    try:
        key = base64.b64decode(text, validate=True)
    except ValueError:
        key = b""
    if len(key) != KEY_BYTES:
        raise SessionSnapshotError("bad_key")
    return key


def associated_data(
    *, tenant_id: UUID, session_id: UUID, generation: int, version: int
) -> bytes:
    """What an object is bound to. The API builds the same bytes."""
    return (
        f"browserfleet-session|v1|{tenant_id}|{session_id}|{generation}|{version}"
    ).encode()


def checksum(sealed: bytes) -> str:
    """The checksum of a sealed object, as the completion report writes it."""
    return f"sha256:{hashlib.sha256(sealed).hexdigest()}"


def filter_state(state: Mapping[str, Any], origins: Collection[str]) -> StorageState:
    """Only what belongs to the websites the session allows.

    Storage is kept for an origin in the list. A cookie is kept when a browser would
    send it to the host of one: its domain matches, and a secure cookie needs https
    or a loopback host. A parent-domain cookie therefore stays.
    """
    if not all(is_exact_origin(origin) for origin in origins):
        raise SessionSnapshotError("bad_origins")
    websites = [_website(origin) for origin in origins]
    cookies = [
        cookie
        for cookie in _entries(state, "cookies", "domain")
        if any(_is_sent_to(cookie, scheme, host) for scheme, host in websites)
    ]
    stored = [
        entry
        for entry in _entries(state, "origins", "origin")
        if entry["origin"] in origins
    ]
    return cast(StorageState, {"cookies": cookies, "origins": stored})


def seal_state(
    state: Mapping[str, Any],
    *,
    browser: str,
    origins: Collection[str],
    key: bytes,
    associated: bytes,
) -> bytes:
    """Filter, pack and encrypt a captured state, with a fresh nonce.

    This takes time for a large state: call it in a thread.
    """
    cipher = _cipher(key)
    payload = {
        "format": _PAYLOAD_FORMAT,
        "browser": browser,
        "playwright": package_version("playwright"),
        "state": filter_state(state, origins),
    }
    data: bytes | None = None
    try:
        # A page may store a lone surrogate, which strict UTF-8 refuses.
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8", "surrogatepass"
        )
    except (TypeError, ValueError, RecursionError):
        pass
    if data is None:
        raise SessionSnapshotError("invalid_state")
    if len(data) > MAX_STATE_BYTES:
        raise SessionSnapshotError("too_large")
    nonce = os.urandom(_NONCE_BYTES)
    sealed = _MAGIC + nonce + cipher.encrypt(nonce, gzip.compress(data), associated)
    if len(sealed) > MAX_SEALED_BYTES:
        raise SessionSnapshotError("too_large")
    return sealed


def open_state(
    sealed: bytes,
    *,
    browser: str,
    origins: Collection[str],
    key: bytes,
    associated: bytes,
) -> StorageState:
    """Decrypt, unpack and filter a sealed state, for ``new_context``.

    Either the whole state is returned or an error is raised: never a partial or an
    empty one in place of what was saved.
    """
    cipher = _cipher(key)
    if len(sealed) > MAX_SEALED_BYTES:
        raise SessionSnapshotError("too_large")
    header = len(_MAGIC) + _NONCE_BYTES
    if not sealed.startswith(_MAGIC) or len(sealed) < header + _TAG_BYTES:
        raise SessionSnapshotError("unsupported_format")
    packed: bytes | None = None
    try:
        packed = cipher.decrypt(
            sealed[len(_MAGIC) : header], sealed[header:], associated
        )
    except InvalidTag:
        pass
    if packed is None:
        raise SessionSnapshotError("not_openable")
    payload = _unpack(packed)
    if payload.get("format") != _PAYLOAD_FORMAT:
        raise SessionSnapshotError("unsupported_format")
    if payload.get("browser") != browser:
        raise SessionSnapshotError("wrong_browser")
    state = payload.get("state")
    if not isinstance(state, dict):
        raise SessionSnapshotError("invalid_state")
    return filter_state(cast("dict[str, Any]", state), origins)


def _cipher(key: bytes) -> AESGCM:
    # AESGCM also takes 16 and 24 bytes.
    if len(key) != KEY_BYTES:
        raise SessionSnapshotError("bad_key")
    return AESGCM(key)


def _unpack(packed: bytes) -> dict[str, Any]:
    data: bytes | None = None
    # Bounded: a small object must not fill the memory.
    inflater = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
    try:
        data = inflater.decompress(packed, MAX_STATE_BYTES + 1)
    except zlib.error:
        pass
    if data is not None and len(data) > MAX_STATE_BYTES:
        raise SessionSnapshotError("too_large")
    payload: object = None
    if data is not None and inflater.eof and not inflater.unused_data:
        try:
            payload = json.loads(data.decode("utf-8", "surrogatepass"))
        except (ValueError, RecursionError):
            pass
    if not isinstance(payload, dict):
        raise SessionSnapshotError("invalid_state")
    return cast("dict[str, Any]", payload)


def _entries(
    state: Mapping[str, Any], name: str, required: str
) -> list[dict[str, Any]]:
    entries = state.get(name)
    if not isinstance(entries, list):
        raise SessionSnapshotError("invalid_state")
    for entry in cast("list[object]", entries):
        if not isinstance(entry, dict) or not isinstance(
            cast("dict[str, object]", entry).get(required), str
        ):
            raise SessionSnapshotError("invalid_state")
    return cast("list[dict[str, Any]]", entries)


def _website(origin: str) -> tuple[str, str]:
    """Scheme and host of an exact origin; an IPv6 host keeps its brackets."""
    scheme, _, rest = origin.partition("://")
    if rest.startswith("["):
        return scheme, rest[: rest.index("]") + 1]
    return scheme, rest.partition(":")[0]


def _is_sent_to(cookie: Mapping[str, Any], scheme: str, host: str) -> bool:
    domain = cast(str, cookie["domain"])
    if domain.startswith("."):
        matches = host == domain[1:] or host.endswith(domain)
    else:
        matches = host == domain
    if not matches:
        return False
    return not cookie.get("secure") or scheme == "https" or _is_loopback(host)


def _is_loopback(host: str) -> bool:
    return (
        host == "localhost"
        or host.endswith(".localhost")
        or host == "[::1]"
        or (host.startswith("127.") and host.replace(".", "").isdigit())
    )
