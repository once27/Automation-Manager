import asyncio
import base64
import gzip
import json
import os
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_worker import session_snapshot as snapshots
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from playwright.async_api import Route, async_playwright

CANARY = "canary-7f3a91"
ORIGIN = "https://app.example.test"
KEY = bytes(range(32))
TENANT = UUID("11111111-1111-1111-1111-111111111111")
SESSION = UUID("22222222-2222-2222-2222-222222222222")


def bound(**changed: Any) -> bytes:
    values: dict[str, Any] = {
        "tenant_id": TENANT,
        "session_id": SESSION,
        "generation": 1,
        "version": 2,
    }
    values.update(changed)
    return snapshots.associated_data(**values)


def cookie(domain: str, *, secure: bool = True, name: str = "sid") -> dict[str, Any]:
    return {
        "name": name,
        "value": CANARY,
        "domain": domain,
        "path": "/",
        "expires": -1,
        "httpOnly": True,
        "secure": secure,
        "sameSite": "Lax",
    }


def state(value: str = CANARY) -> dict[str, Any]:
    return {
        "cookies": [cookie("app.example.test")],
        "origins": [
            {"origin": ORIGIN, "localStorage": [{"name": "t", "value": value}]}
        ],
    }


def seal(value: dict[str, Any] | None = None) -> bytes:
    return snapshots.seal_state(
        state() if value is None else value,
        browser="chromium",
        origins=[ORIGIN],
        key=KEY,
        associated=bound(),
    )


def open_(
    sealed: bytes,
    *,
    browser: str = "chromium",
    key: bytes = KEY,
    associated: bytes | None = None,
) -> Any:
    return snapshots.open_state(
        sealed,
        browser=browser,
        origins=[ORIGIN],
        key=key,
        associated=bound() if associated is None else associated,
    )


def made(plaintext: bytes) -> bytes:
    """A correctly encrypted object with any content, as a faulty writer makes."""
    nonce = os.urandom(12)
    return b"BFS1" + nonce + AESGCM(KEY).encrypt(nonce, plaintext, bound())


def refused(reason: str, call: Any) -> None:
    with pytest.raises(snapshots.SessionSnapshotError) as caught:
        call()
    error = caught.value
    assert error.reason == reason
    assert CANARY not in str(error) + repr(error)
    # A JSON or Unicode error would hold the whole state.
    assert error.__context__ is None and error.__cause__ is None


def test_a_snapshot_survives_seal_and_open() -> None:
    assert open_(seal()) == state()
    assert open_(seal(state("a\ud800b é"))) == state("a\ud800b é")


def test_the_format_and_the_associated_data_are_as_agreed() -> None:
    assert bound() == (
        b"browserfleet-session|v1|11111111-1111-1111-1111-111111111111|"
        b"22222222-2222-2222-2222-222222222222|1|2"
    )
    first, second = seal(), seal()
    assert first[:4] == b"BFS1"
    assert first[4:16] != second[4:16]
    packed = AESGCM(KEY).decrypt(first[4:16], first[16:], bound())
    payload = json.loads(gzip.decompress(packed))
    assert payload["format"] == 1 and payload["browser"] == "chromium"
    assert payload["playwright"] and payload["state"] == state()
    assert snapshots.checksum(b"") == "sha256:" + (
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    )


def test_the_sealed_bytes_do_not_hold_a_cookie_value() -> None:
    sealed = seal()
    assert CANARY.encode() not in sealed
    assert b"example" not in sealed


def test_a_changed_or_foreign_blob_is_refused() -> None:
    sealed = seal()
    changed = sealed[:-1] + bytes([sealed[-1] ^ 1])
    refused("not_openable", lambda: open_(changed))
    refused("not_openable", lambda: open_(sealed, key=bytes(32)))
    for other in (
        bound(tenant_id=uuid4()),
        bound(session_id=uuid4()),
        bound(generation=2),
        bound(version=3),
    ):
        refused("not_openable", lambda other=other: open_(sealed, associated=other))
    refused("unsupported_format", lambda: open_(b"BFS2" + sealed[4:]))
    refused("unsupported_format", lambda: open_(sealed[:31]))
    refused("wrong_browser", lambda: open_(sealed, browser="firefox"))


@pytest.mark.parametrize(
    ("reason", "plaintext"),
    [
        ("invalid_state", CANARY.encode()),
        ("invalid_state", gzip.compress(CANARY.encode())),
        ("invalid_state", gzip.compress(b"\xff" + CANARY.encode())),
        ("invalid_state", gzip.compress(b"[1]")),
        ("invalid_state", gzip.compress(b"[" * 100_000)),
        ("invalid_state", gzip.compress(b"{}")[:-4]),
        ("invalid_state", gzip.compress(b"{}") + b"more"),
        ("unsupported_format", gzip.compress(b'{"format": 2}')),
        (
            "invalid_state",
            gzip.compress(b'{"format": 1, "browser": "chromium", "state": {}}'),
        ),
        ("too_large", gzip.compress(bytes(snapshots.MAX_STATE_BYTES + 1))),
    ],
    # Named by hand: gzip puts the time into the bytes, and every xdist worker
    # has to collect the same names.
    ids=[
        "not-gzip",
        "not-json",
        "not-utf8",
        "not-an-object",
        "too-deep",
        "cut-short",
        "trailing-bytes",
        "unknown-format",
        "empty-state",
        "too-large",
    ],
)
def test_bad_content_is_refused_without_quoting_it(
    reason: str, plaintext: bytes
) -> None:
    sealed = made(plaintext)
    refused(reason, lambda: open_(sealed))


def test_the_limits_hold_on_both_sides() -> None:
    refused("too_large", lambda: seal(state("x" * snapshots.MAX_STATE_BYTES)))
    refused("too_large", lambda: open_(bytes(snapshots.MAX_SEALED_BYTES + 1)))
    assert open_(seal(state("x" * (snapshots.MAX_STATE_BYTES - 1000))))


def test_only_a_32_byte_key_is_used() -> None:
    assert snapshots.decode_key(base64.b64encode(KEY).decode()) == KEY
    for text in ("", CANARY, base64.b64encode(bytes(16)).decode()):
        refused("bad_key", lambda text=text: snapshots.decode_key(text))
    refused("bad_key", lambda: open_(seal(), key=bytes(16)))


def test_only_the_allowed_websites_are_kept() -> None:
    kept = [
        cookie("app.example.test", name="host"),
        cookie(".example.test", name="parent"),
        cookie(".app.example.test", name="own"),
        cookie("127.0.0.1", name="loopback"),
        cookie("plain.test", secure=False, name="plain"),
    ]
    dropped = [
        cookie("example.test"),  # host-only: not sent to app.example.test
        cookie("other.app.example.test"),
        cookie(".other.test"),
        cookie(".ample.test"),
        cookie("plain.test"),  # secure, and the website is http
    ]
    origins = [ORIGIN, "http://127.0.0.1:8080", "http://plain.test"]
    stored: list[dict[str, Any]] = [
        {"origin": origin, "localStorage": []} for origin in origins
    ]
    others: list[dict[str, Any]] = [
        {"origin": origin, "localStorage": []}
        for origin in (
            "http://app.example.test",
            "https://app.example.test:444",
            "https://login.example.test",
        )
    ]
    captured = {"cookies": kept + dropped, "origins": stored + others}
    assert snapshots.filter_state(captured, origins) == {
        "cookies": kept,
        "origins": stored,
    }
    sealed = snapshots.seal_state(
        captured, browser="chromium", origins=origins, key=KEY, associated=bound()
    )
    everything = origins + [entry["origin"] for entry in others]
    reopened: Any = snapshots.open_state(
        sealed, browser="chromium", origins=everything, key=KEY, associated=bound()
    )
    assert reopened == {"cookies": kept, "origins": stored}


def test_a_list_of_websites_must_be_exact_origins() -> None:
    for origin in (f"{ORIGIN}/", "app.example.test", "HTTPS://app.example.test"):
        refused(
            "bad_origins",
            lambda origin=origin: snapshots.filter_state(state(), [origin]),
        )


_WRITE = """async (canary) => {
  localStorage.setItem('token', canary);
  const db = await new Promise(done => {
    const open = indexedDB.open('login', 1);
    open.onupgradeneeded = () => open.result.createObjectStore('s');
    open.onsuccess = () => done(open.result);
  });
  const key = await crypto.subtle.generateKey(
    {name: 'AES-GCM', length: 256}, false, ['encrypt']);
  await new Promise(done => {
    const work = db.transaction('s', 'readwrite');
    const store = work.objectStore('s');
    store.put(canary, 'text');
    store.put(new Blob(['content']), 'blob');
    store.put(key, 'key');
    work.oncomplete = done;
  });
  db.close();
}"""

_READ = """async () => {
  const db = await new Promise(done => {
    const open = indexedDB.open('login');
    open.onsuccess = () => done(open.result);
  });
  const store = db.transaction('s').objectStore('s');
  const get = name => new Promise(done => {
    const request = store.get(name);
    request.onsuccess = () => done(request.result);
  });
  const [text, blob, key] = await Promise.all(['text', 'blob', 'key'].map(get));
  return {
    local: localStorage.getItem('token'),
    text,
    blob: blob instanceof Blob,
    key: key instanceof CryptoKey,
  };
}"""


async def _site(route: Route) -> None:
    await route.fulfill(status=200, content_type="text/html", body="<!doctype html>")


async def _round_trip() -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            first = await browser.new_context()
            await first.route("**/*", _site)
            page = await first.new_page()
            await page.goto(ORIGIN)
            await page.evaluate("document.cookie = 'sid=" + CANARY + "; Secure'")
            await page.evaluate(_WRITE, CANARY)
            sealed = seal(dict(await first.storage_state(indexed_db=True)))

            second = await browser.new_context(storage_state=open_(sealed))
            await second.route("**/*", _site)
            page = await second.new_page()
            await page.goto(ORIGIN)
            assert await page.evaluate("document.cookie") == f"sid={CANARY}"
            # A Blob and a CryptoKey are not kept, and nothing says so.
            assert await page.evaluate(_READ) == {
                "local": CANARY,
                "text": CANARY,
                "blob": False,
                "key": False,
            }
        finally:
            await browser.close()


def test_a_browser_gets_back_what_was_sealed() -> None:
    asyncio.run(_round_trip())
