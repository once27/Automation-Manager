"""The workflow registry: what jobs may name.

Registering a workflow does not give a worker its code. A worker runs only what
it has approved itself, under the same name and version.
"""

from collections.abc import Mapping
from typing import Any, Literal
from uuid import UUID

from browserfleet.jobs import page_params, resource_id
from browserfleet.models import Page, Workflow, WorkflowDetail, WorkflowVersion
from browserfleet.transport import Retry, Transport, encode_body, parse_body

ResultAccess = Literal["job_readers", "restricted"]


def _version_body(
    version: str,
    package_ref: str,
    entrypoint: str,
    checksum: str,
    config_schema: Mapping[str, Any] | None,
    retry_safe: bool,
    result_access: ResultAccess | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "version": version,
        "package_ref": package_ref,
        "entrypoint": entrypoint,
        "checksum": checksum,
    }
    if config_schema is not None:
        body["config_schema"] = dict(config_schema)
    # Left out when not asked for: an older server refuses fields it does not know.
    if retry_safe:
        body["retry_safe"] = True
    if result_access is not None:
        body["result_access"] = result_access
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
        retry_safe: bool = False,
        result_access: ResultAccess | None = None,
    ) -> WorkflowDetail:
        """Register a workflow family with its first version.

        ``retry_safe=True`` lets the server run a failed job of this version again
        by itself. Say so only if it is safe even when an earlier run did all or
        part of its work, or is still running. It cannot be changed afterwards.

        ``result_access="restricted"`` keeps the job input, results and screenshots
        of this version from everybody without ``result:read``.
        """
        body = {
            "name": name,
            **_version_body(
                version,
                package_ref,
                entrypoint,
                checksum,
                config_schema,
                retry_safe,
                result_access,
            ),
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
        retry_safe: bool = False,
        result_access: ResultAccess | None = None,
    ) -> WorkflowVersion:
        """Add a version. ``retry_safe`` and ``result_access`` are as in ``create``.

        Without ``result_access``, it is restricted if another version of the workflow
        is.
        """
        body = _version_body(
            version,
            package_ref,
            entrypoint,
            checksum,
            config_schema,
            retry_safe,
            result_access,
        )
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
