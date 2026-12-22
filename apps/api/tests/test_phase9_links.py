"""Signed links to artifacts: which address, for how long and for what."""

import time
from datetime import timedelta
from urllib.parse import urlsplit

import httpx2
import pytest
from artifact_support import PNG, Bucket, bucket, put
from browserfleet_api.artifacts.storage import ArtifactStore, load_artifact_store

__all__ = ["bucket"]

KEY = "tenants/t/jobs/j/attempts/a/artifact"
LIFETIME = timedelta(minutes=5)
SETTINGS = "BROWSERFLEET_ARTIFACT_"


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ("WORKER_ENDPOINT", "PUBLIC_ENDPOINT", "REGION", "BUCKET"):
        monkeypatch.delenv(SETTINGS + name, raising=False)
    monkeypatch.setenv(SETTINGS + "ENDPOINT", "http://storage.internal:9000")
    monkeypatch.setenv(SETTINGS + "ACCESS_KEY", "access")
    monkeypatch.setenv(SETTINGS + "SECRET_KEY", "secret-key")
    return monkeypatch


def _loaded() -> ArtifactStore:
    store = load_artifact_store()
    assert store is not None
    return store


def test_download_link_uses_the_public_address(
    bucket: Bucket,
) -> None:
    store = bucket.store(public_endpoint="https://artifacts.example.test")
    assert put(store.upload_url(KEY, expires=LIFETIME), PNG) == 200
    assert store.inspect(KEY) is not None

    link = urlsplit(store.download_url(KEY, expires=LIFETIME))

    assert (link.scheme, link.netloc) == ("https", "artifacts.example.test")
    # What a proxy that keeps the Host header passes on to storage.
    inside = f"{bucket.endpoint}{link.path}?{link.query}"
    assert httpx2.get(inside, headers={"Host": link.netloc}).content == PNG
    assert httpx2.get(inside).status_code == 403
    # Workers and the API keep their own addresses.
    assert store.upload_url(KEY, expires=LIFETIME).startswith(bucket.endpoint)


def test_download_link_defaults_to_the_api_storage_address(
    configured: pytest.MonkeyPatch,
) -> None:
    link = _loaded().download_url(KEY, expires=LIFETIME)

    assert link.startswith("http://storage.internal:9000/")


def test_public_address_comes_from_its_setting(
    configured: pytest.MonkeyPatch,
) -> None:
    configured.setenv(SETTINGS + "PUBLIC_ENDPOINT", " https://files.example.test ")
    store = _loaded()

    assert store.download_url(KEY, expires=LIFETIME).startswith(
        "https://files.example.test/"
    )
    assert store.upload_url(KEY, expires=LIFETIME).startswith(
        "http://storage.internal:9000/"
    )


@pytest.mark.parametrize(
    "address",
    ["http://files.example.test", "http://10.0.0.5:9000", "http://localhost.example"],
)
def test_public_address_without_tls_is_refused(
    configured: pytest.MonkeyPatch, address: str
) -> None:
    configured.setenv(SETTINGS + "PUBLIC_ENDPOINT", address)

    with pytest.raises(RuntimeError, match="PUBLIC_ENDPOINT.*https"):
        load_artifact_store()


@pytest.mark.parametrize(
    "address", ["http://127.0.0.1:9000", "http://LOCALHOST:9000", "http://[::1]:9000"]
)
def test_public_address_on_this_machine_needs_no_tls(
    configured: pytest.MonkeyPatch, address: str
) -> None:
    configured.setenv(SETTINGS + "PUBLIC_ENDPOINT", address)

    assert load_artifact_store() is not None


@pytest.mark.parametrize(
    "address",
    [
        "files.example.test",
        "https://",
        "https://files.example.test/path",
        "https://files.example.test?token=abc",
        "https://files.example.test?",
        "https://files.example.test#part",
        "https://files.example.test#",
        "https://files example.test",
        "https://files.example\t.test",
        "https://files.example.test\u2003:9000",
        "https://files.example.test:9000 /",
    ],
)
def test_public_address_must_be_a_plain_address(
    configured: pytest.MonkeyPatch, address: str
) -> None:
    configured.setenv(SETTINGS + "PUBLIC_ENDPOINT", address)

    with pytest.raises(RuntimeError, match="must look like") as refused:
        load_artifact_store()
    assert address not in str(refused.value)


@pytest.mark.parametrize(
    ("region", "host"),
    [(None, "s3.us-east-1."), ("eu-west-1", "s3.eu-west-1.")],
)
def test_links_name_the_configured_region(
    configured: pytest.MonkeyPatch, region: str | None, host: str
) -> None:
    configured.setenv(SETTINGS + "ENDPOINT", "https://s3.amazonaws.com")
    if region is not None:
        configured.setenv(SETTINGS + "REGION", region)

    store = _loaded()

    for link in (
        store.download_url(KEY, expires=LIFETIME),
        store.upload_url(KEY, expires=LIFETIME),
    ):
        assert host in link
        assert f"%2F{region or 'us-east-1'}%2Fs3%2F" in link


def test_a_bad_region_stops_the_start(configured: pytest.MonkeyPatch) -> None:
    configured.setenv(SETTINGS + "REGION", "eu west 1")

    with pytest.raises(RuntimeError, match="REGION"):
        load_artifact_store()


def test_an_expired_link_is_refused(bucket: Bucket) -> None:
    store = bucket.store()
    assert put(store.upload_url(KEY, expires=LIFETIME), PNG) == 200
    assert store.inspect(KEY) is not None
    download = store.download_url(KEY, expires=timedelta(seconds=1))
    upload = store.upload_url(KEY, expires=timedelta(seconds=1))
    time.sleep(2.2)

    assert httpx2.get(download).status_code == 403
    assert put(upload, PNG) == 403


def test_a_download_link_cannot_upload(bucket: Bucket) -> None:
    store = bucket.store()
    assert put(store.upload_url(KEY, expires=LIFETIME), PNG) == 200
    assert store.inspect(KEY) is not None
    download = store.download_url(KEY, expires=LIFETIME)

    assert put(download, b"other") == 403
    assert httpx2.delete(download).status_code == 403
    assert httpx2.get(download).content == PNG
    # Nor does it open another object.
    assert httpx2.get(download.replace("/artifact?", "/another?")).status_code == 403


def test_no_access_without_a_link(bucket: Bucket) -> None:
    store = bucket.store()
    assert put(store.upload_url(KEY, expires=LIFETIME), PNG) == 200
    assert store.inspect(KEY) is not None

    unsigned = store.download_url(KEY, expires=LIFETIME).split("?")[0]
    assert httpx2.get(unsigned).status_code == 403
    assert put(unsigned, b"other") == 403
