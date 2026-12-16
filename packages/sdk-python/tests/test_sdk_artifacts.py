"""Listing and downloading artifacts (T12, T13)."""

import hashlib
import logging
import traceback
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx2
import pytest
from browserfleet import (
    Artifact,
    ArtifactIntegrityError,
    NotFoundError,
    ServerError,
    TransportError,
)
from sdk_support import JOB_ID, KEY, Script, failure, make_client, ok

ARTIFACT_ID = UUID("66666666-6666-4666-8666-666666666666")
DATA = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 600
SIGNATURE = "0123456789abcdefSIGNATURE"
LINK = (
    "https://storage.example/browserfleet-artifacts/tenants/a/shot.png"
    f"?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature={SIGNATURE}"
)


def _listed(**changes: Any) -> dict[str, Any]:
    return {
        "id": str(ARTIFACT_ID),
        "attempt_id": None,
        "artifact_type": "screenshot",
        "content_type": "image/png",
        "size_bytes": len(DATA),
        "checksum": f"sha256:{hashlib.sha256(DATA).hexdigest()}",
        "created_at": "2026-12-16T10:00:00Z",
        **changes,
    }


def _artifact(**changes: Any) -> Artifact:
    return Artifact.model_validate(_listed(**changes))


class Body(httpx2.SyncByteStream):
    """A body that has not been read yet, as one from a socket has not."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    def __iter__(self) -> Iterator[bytes]:
        for start in range(0, len(self.data), 1000):
            yield self.data[start : start + 1000]


def _link(url: str = LINK) -> httpx2.Response:
    return ok({"url": url, "expires_in_seconds": 300})


def _stored(
    data: bytes = DATA, status: int = 200, headers: dict[str, str] | None = None
) -> httpx2.Response:
    return httpx2.Response(status, stream=Body(data), headers=headers)


def test_artifacts_are_listed_with_unknown_types_kept() -> None:
    script = Script(ok({"items": [_listed(), _listed(artifact_type="hologram")]}))

    items = make_client(script).artifacts.list(JOB_ID)

    assert script.calls() == [f"GET /api/v1/jobs/{JOB_ID}/artifacts"]
    assert [item.artifact_type for item in items] == ["screenshot", "hologram"]
    assert items[0].size_bytes == len(DATA)


def test_a_download_link_is_not_shown_in_its_repr() -> None:
    link = make_client(Script(_link())).artifacts.download_url(ARTIFACT_ID)

    assert link.url == LINK
    assert link.expires_in_seconds == 300
    assert SIGNATURE not in repr(link) + str(link)


def test_download_writes_the_checked_bytes_and_keeps_the_key_from_storage(
    tmp_path: Path,
) -> None:
    script = Script(_link(), _stored())
    target = tmp_path / "shot.png"
    target.write_bytes(b"old")

    written = make_client(script).artifacts.download(_artifact(), target)

    assert written == target
    assert target.read_bytes() == DATA
    assert list(tmp_path.iterdir()) == [target]
    api, storage = script.requests
    assert api.headers["Authorization"] == f"Bearer {KEY}"
    assert "Authorization" not in storage.headers
    assert KEY not in repr(dict(storage.headers)) + str(storage.url)
    assert str(storage.url) == LINK
    assert storage.headers["Accept-Encoding"] == "identity"


def test_the_stored_bytes_are_not_decompressed(tmp_path: Path) -> None:
    """A replaced object may claim an encoding; the checksum is of what is stored."""
    script = Script(_link(), _stored(headers={"Content-Encoding": "gzip"}))
    target = make_client(script).artifacts.download(_artifact(), tmp_path / "a")
    assert target.read_bytes() == DATA


@pytest.mark.parametrize(
    ("data", "artifact"),
    [
        (DATA[:-1], {}),
        (DATA + b"x", {}),
        (bytes(len(DATA)), {}),
        (DATA, {"checksum": "md5:abc"}),
    ],
)
def test_a_wrong_or_oversized_object_leaves_no_file(
    data: bytes, artifact: dict[str, str], tmp_path: Path
) -> None:
    client = make_client(Script(_link(), _stored(data)))

    with pytest.raises(ArtifactIntegrityError) as caught:
        client.artifacts.download(_artifact(**artifact), tmp_path / "shot.png")

    assert list(tmp_path.iterdir()) == []
    assert SIGNATURE not in str(caught.value)


def test_a_failed_download_keeps_the_file_that_was_there(tmp_path: Path) -> None:
    target = tmp_path / "shot.png"
    target.write_bytes(b"old")
    client = make_client(Script(_link(), _stored(bytes(len(DATA)))))

    with pytest.raises(ArtifactIntegrityError):
        client.artifacts.download(_artifact(), target)

    assert target.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize(
    "reply",
    [
        _stored(b"<Error/>", status=403),
        _stored(b"", status=302, headers={"Location": "https://elsewhere.example/"}),
        httpx2.ConnectError(f"refused {LINK}"),
        httpx2.ReadError(f"reset {LINK}"),
    ],
)
def test_a_storage_failure_names_storage_and_never_the_link(
    reply: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    script = Script(_link(), reply)

    with pytest.raises(TransportError) as caught:
        make_client(script).artifacts.download(_artifact(), tmp_path / "shot.png")

    error = caught.value
    visible = (
        "".join(traceback.format_exception(error)) + repr(error) + repr(vars(error))
    )
    assert "storage" in str(error)
    assert SIGNATURE not in visible + caplog.text
    assert error.__cause__ is None
    assert error.__context__ is None
    assert not error.outcome_unknown
    assert len(script.requests) == 2
    assert list(tmp_path.iterdir()) == []


def test_the_signed_query_is_not_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    client = make_client(Script(_link(), _stored()))

    client.artifacts.download(_artifact(), tmp_path / "shot.png")

    assert "storage.example" in caplog.text  # the request was logged
    assert SIGNATURE not in caplog.text
    assert "X-Amz" not in caplog.text


@pytest.mark.parametrize(
    "url",
    [
        f"http://storage.example/o?X-Amz-Signature={SIGNATURE}",
        f"ftp://storage.example/o?X-Amz-Signature={SIGNATURE}",
    ],
)
def test_an_unsafe_link_is_not_followed(url: str, tmp_path: Path) -> None:
    script = Script(_link(url))

    with pytest.raises(TransportError) as caught:
        make_client(script).artifacts.download(_artifact(), tmp_path / "a")

    assert len(script.requests) == 1
    assert SIGNATURE not in str(caught.value)


@pytest.mark.parametrize(
    ("url", "options"),
    [
        ("http://127.0.0.1:9000/o?s=1", {}),
        ("http://storage.internal:9000/o?s=1", {"allow_insecure_http": True}),
    ],
)
def test_plain_http_storage_follows_the_same_rule_as_the_api(
    url: str, options: dict[str, Any], tmp_path: Path
) -> None:
    client = make_client(Script(_link(url), _stored()), **options)
    client.artifacts.download(_artifact(), tmp_path / "a")


@pytest.mark.parametrize(
    ("reply", "kind"),
    [
        (failure(404, "ARTIFACT_NOT_FOUND"), NotFoundError),
        (failure(503, "ARTIFACT_STORAGE_UNAVAILABLE"), ServerError),
    ],
)
def test_a_missing_artifact_or_storage_is_not_retried(
    reply: httpx2.Response, kind: type[Exception]
) -> None:
    script = Script(reply)
    with pytest.raises(kind):
        make_client(script).artifacts.download_url(ARTIFACT_ID)
    assert len(script.requests) == 1
