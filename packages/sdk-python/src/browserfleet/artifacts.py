"""Artifacts: list them, and download one with its checksum checked."""

import builtins
import hashlib
import logging
import os
import tempfile
from contextvars import ContextVar
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

import httpx2

from browserfleet.errors import ArtifactIntegrityError, TransportError
from browserfleet.jobs import resource_id
from browserfleet.models import Artifact, ArtifactList, DownloadLink
from browserfleet.transport import Transport, check_url, parse_body

_CHUNK_BYTES = 64 * 1024

# httpx2 logs every request URL at INFO. A storage link's query is its signature.
_requesting_storage: ContextVar[bool] = ContextVar(
    "browserfleet_requesting_storage", default=False
)


class _HideSignedQuery(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if _requesting_storage.get() and isinstance(record.args, tuple):
            record.args = tuple(
                str(value).split("?", 1)[0] if isinstance(value, httpx2.URL) else value
                for value in record.args
            )
        return True


logging.getLogger("httpx2").addFilter(_HideSignedQuery())


class Artifacts:
    """``client.artifacts``."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def list(self, job_id: UUID | str) -> builtins.list[Artifact]:
        """All artifacts of a job.

        A screenshot, the job log and a trace are recorded shortly after the job
        finishes, so they can be missing just after ``jobs.wait`` returns.
        """
        path = f"api/v1/jobs/{resource_id(job_id)}/artifacts"
        return parse_body(self._transport.request("GET", path), ArtifactList).items

    def download_url(self, artifact_id: UUID | str) -> DownloadLink:
        """A short-lived link. It needs no API key, so treat it as a secret.

        For a trace, the client's API key must have ``trace:read`` as well as
        ``job:read``; otherwise this raises ``PermissionDeniedError``.
        """
        path = f"api/v1/artifacts/{resource_id(artifact_id)}/download-url"
        return parse_body(self._transport.request("GET", path), DownloadLink)

    def download(self, artifact: Artifact, path: str | os.PathLike[str]) -> Path:
        """Save an artifact to ``path``, replacing a file that is there.

        The file appears only once its size and SHA-256 match the recorded ones.
        The request to storage carries no API key. It is not retried: call again
        for a fresh link.
        """
        algorithm, _, expected = artifact.checksum.partition(":")
        if algorithm != "sha256" or not expected:
            raise ArtifactIntegrityError(
                f"Artifact {artifact.id} has a checksum this version cannot check."
            )
        link = self.download_url(artifact.id)
        target = Path(path)
        handle, name = tempfile.mkstemp(
            dir=target.parent, prefix=".browserfleet-", suffix=".part"
        )
        partial = Path(name)
        try:
            with os.fdopen(handle, "wb") as file:
                checksum = self._fetch(link.url, artifact, file)
            if checksum != expected:
                raise ArtifactIntegrityError(
                    f"Artifact {artifact.id} does not match its checksum."
                )
            os.replace(partial, target)
        finally:
            partial.unlink(missing_ok=True)
        return target

    def _fetch(self, url: str, artifact: Artifact, file: BinaryIO) -> str:
        """Stream the object into ``file`` and return the SHA-256 of what came."""
        try:
            trust_env = check_url(
                url,
                allow_insecure_http=self._transport.allow_insecure_http,
                what="the download link",
            )
        except ValueError as refusal:
            raise TransportError(
                f"Artifact storage was not contacted: {refusal}"
            ) from None
        digest = hashlib.sha256()
        size = 0
        token = _requesting_storage.set(True)
        try:
            # Its own client: no Authorization header, no redirects.
            with (
                httpx2.Client(
                    verify=self._transport.ssl_context or True,
                    timeout=self._transport.timeout,
                    trust_env=trust_env,
                    transport=self._transport.http_transport,
                ) as storage,
                storage.stream(
                    "GET", url, headers={"Accept-Encoding": "identity"}
                ) as response,
            ):
                if response.status_code != 200:
                    raise TransportError(
                        f"Artifact storage answered {response.status_code}."
                    )
                # Raw: the checksum is of the bytes as stored.
                for chunk in response.iter_raw(_CHUNK_BYTES):
                    size += len(chunk)
                    if size > artifact.size_bytes:
                        break
                    digest.update(chunk)
                    file.write(chunk)
        except (httpx2.RequestError, httpx2.InvalidURL) as failure:
            reason = type(failure).__name__
        else:
            if size != artifact.size_bytes:
                raise ArtifactIntegrityError(
                    f"Artifact {artifact.id} is not the recorded size."
                )
            return digest.hexdigest()
        finally:
            _requesting_storage.reset(token)
        # Raised outside the handler: the httpx2 error holds the signed URL.
        raise TransportError(f"No response from artifact storage ({reason}).")
