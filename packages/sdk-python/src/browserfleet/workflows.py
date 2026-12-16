"""The workflow registry: what jobs may name.

Registering a workflow does not give a worker its code. A worker runs only what
it has approved itself, under the same name and version.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from browserfleet.jobs import page_params, resource_id
from browserfleet.models import Page, Workflow, WorkflowDetail, WorkflowVersion
from browserfleet.transport import Retry, Transport, encode_body, parse_body


def _version_body(
    version: str,
    package_ref: str,
    entrypoint: str,
    checksum: str,
    config_schema: Mapping[str, Any] | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "version": version,
        "package_ref": package_ref,
        "entrypoint": entrypoint,
        "checksum": checksum,
    }
    if config_schema is not None:
        body["config_schema"] = dict(config_schema)
    return body


class Workflows:
    """``client.workflows``.

    Creating is not repeated after an unclear outcome: a second one would answer
    with a conflict. Catch ``ConflictError`` to register only once.
    """

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def create(
        self,
        name: str,
        version: str,
        *,
        package_ref: str,
        entrypoint: str,
        checksum: str,
        config_schema: Mapping[str, Any] | None = None,
    ) -> WorkflowDetail:
        """Register a workflow family with its first version."""
        body = {
            "name": name,
            **_version_body(version, package_ref, entrypoint, checksum, config_schema),
        }
        response = self._transport.request(
            "POST", "api/v1/workflows", content=encode_body(body), retry=Retry.NOT_SENT
        )
        return parse_body(response, WorkflowDetail)

    def add_version(
        self,
        workflow_id: UUID | str,
        version: str,
        *,
        package_ref: str,
        entrypoint: str,
        checksum: str,
        config_schema: Mapping[str, Any] | None = None,
    ) -> WorkflowVersion:
        body = _version_body(version, package_ref, entrypoint, checksum, config_schema)
        response = self._transport.request(
            "POST",
            f"api/v1/workflows/{resource_id(workflow_id)}/versions",
            content=encode_body(body),
            retry=Retry.NOT_SENT,
        )
        return parse_body(response, WorkflowVersion)

    def list(
        self, *, limit: int | None = None, offset: int | None = None
    ) -> Page[Workflow]:
        response = self._transport.request(
            "GET", "api/v1/workflows", params=page_params(limit, offset)
        )
        return parse_body(response, Page[Workflow])

    def get(self, workflow_id: UUID | str) -> WorkflowDetail:
        path = f"api/v1/workflows/{resource_id(workflow_id)}"
        return parse_body(self._transport.request("GET", path), WorkflowDetail)
