# ruff: noqa: F811
# pyright: reportUnusedImport=false
"""Limits on how deep a request body nests, and on what a 422 repeats of it."""

import json
import re
from typing import Any
from uuid import uuid4

import pytest
from browserfleet_api.db.models import ApiKey
from browserfleet_api.main import app
from browserfleet_api.request_body import MAX_NESTING, nests_deeper_than
from browserfleet_api.scopes import SCOPES
from fastapi.routing import APIRoute
from sqlalchemy import update
from test_unstorable_input import (
    JOB,
    JOBS,
    VERSION,
    WORKFLOW,
    WORKFLOWS,
    Api,
    api,  # noqa: F401  (fixture)
    migrated_engine,  # noqa: F401  (fixture)
)

HIDDEN = "(unknown field)"


@pytest.fixture
def full_api(api: Api) -> Api:
    """The same client, with every scope: these tests also read, and reach all routes."""
    with api.factory.begin() as session:
        session.execute(update(ApiKey).values(scopes=list(SCOPES)))
    return api


def _nested(levels: int, kind: str = "object") -> dict[str, Any]:
    """An object holding ``levels`` containers, itself included."""
    value: Any = 1
    for _ in range(levels - 1):
        value = {"a": value} if kind == "object" else [value]
    return {"a": value}


def _errors(response: Any) -> list[dict[str, Any]]:
    assert response.status_code == 422, response.text[:300]
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    return error["details"]["errors"]


def _refused_as_too_deep(api: Api, path: str, body: Any, field: str) -> None:
    before = api.rows()
    assert _errors(api.post(path, body)) == [
        {"location": ["body", field], "code": "nesting_too_deep"}
    ]
    assert api.rows() == before


@pytest.mark.parametrize("kind", ["object", "array"])
def test_a_workflow_schema_is_stored_only_if_it_can_be_read(
    full_api: Api, kind: str
) -> None:
    api = full_api
    versions = f"{WORKFLOWS}/{api.family_id}/versions"
    for levels in (MAX_NESTING + 1, 100, 300, 2000):
        deep = _nested(levels, kind)
        _refused_as_too_deep(
            api, WORKFLOWS, {**WORKFLOW, "config_schema": deep}, "config_schema"
        )
        _refused_as_too_deep(
            api, versions, {**VERSION, "config_schema": deep}, "config_schema"
        )

    deepest = _nested(MAX_NESTING, kind)
    created = api.post(WORKFLOWS, {**WORKFLOW, "config_schema": deepest})
    assert created.status_code == 201, created.text
    assert api.post(versions, {**VERSION, "config_schema": deepest}).status_code == 201
    for family_id in (created.json()["id"], api.family_id):
        read = api.client.get(f"{WORKFLOWS}/{family_id}", headers=api.headers)
        assert read.status_code == 200
        assert read.json()["versions"][-1]["config_schema"] == deepest


@pytest.mark.parametrize("field", ["input", "execution", "artifacts"])
def test_job_json_is_stored_only_if_it_can_be_read(full_api: Api, field: str) -> None:
    api = full_api
    for levels in (MAX_NESTING + 1, 120, 300, 2000):
        _refused_as_too_deep(api, JOBS, {**JOB, field: _nested(levels)}, field)

    # For ``input`` this also shows that the message to a worker has room for it.
    deepest = _nested(MAX_NESTING)
    accepted = api.post(JOBS, {**JOB, field: deepest})
    assert accepted.status_code == 202, accepted.text
    read = api.client.get(f"{JOBS}/{accepted.json()['id']}", headers=api.headers)
    assert read.status_code == 200
    # The route adds the default ``timeout_seconds`` to ``execution``.
    assert read.json()[field]["a"] == deepest["a"]


def test_no_route_fails_on_a_deep_body(full_api: Api) -> None:
    api = full_api
    before = api.rows()
    checked = 0
    for route in app.routes:
        if not isinstance(route, APIRoute) or route.body_field is None:
            continue
        model: Any = route.body_field.field_info.annotation
        path = re.sub(r"\{[^}]+\}", str(uuid4()), route.path)
        (method,) = route.methods
        for name in [*model.model_fields, "unknown"]:
            for levels, status in ((300, 422), (100_000, 400)):
                text = '{"a":' * levels + "1" + "}" * levels
                response = api.client.request(
                    method,
                    path,
                    content=f'{{"{name}": {text}}}',
                    headers=api.headers,
                )
                assert response.status_code == status, (method, path, name, levels)
                assert response.json()["error"]["request_id"]
        checked += 1
    assert checked >= 8
    assert api.rows() == before


def test_the_nesting_check_counts_the_deepest_branch() -> None:
    wide: Any = {"flat": list(range(1000)), "deep": [{}, {"a": [1]}], "text": "[[[["}
    assert nests_deeper_than(wide, 3)
    assert not nests_deeper_than(wide, 4)
    assert not nests_deeper_than("text", 0)
    assert nests_deeper_than({}, 0)
    assert nests_deeper_than(_nested(100_000), MAX_NESTING)


def _names(api: Api, body: dict[str, Any]) -> list[str]:
    errors = _errors(api.post(WORKFLOWS, {**WORKFLOW, **body}))
    assert {error["code"] for error in errors} == {"extra_forbidden"}
    assert all(error["location"][0] == "body" for error in errors)
    return [error["location"][1] for error in errors]


def test_an_unknown_name_is_shown_only_if_short_and_plain(api: Api) -> None:
    for name in ("prioritty", "a" * 40, "x-y_z.9"):
        assert _names(api, {name: 1}) == [name]
    for name in (
        "a" * 41,
        "a" * 1_000_000,
        "",
        "two words",
        "line\nbreak",
        "plain\n",
        "\x1b[31m",
        "<script>",
        "\u202e",
        "\x00",
        "é",
        "٣",
    ):
        assert _names(api, {name: 1}) == [HIDDEN], ascii(name[:50])

    nested = {**JOB, "workflow": {**JOB["workflow"], "b" * 41: 1}}
    assert _errors(api.post(JOBS, nested)) == [
        {"location": ["body", "workflow", HIDDEN], "code": "extra_forbidden"}
    ]


def test_one_answer_holds_at_most_twenty_errors(api: Api) -> None:
    unknown = {f"u{number}": 1 for number in range(50_000)}
    assert len(_names(api, dict(list(unknown.items())[:20]))) == 20
    response = api.post(WORKFLOWS, {**unknown, **WORKFLOW, "version": 5})
    errors = _errors(response)
    assert len(errors) == 20
    # Fields that the schema knows come first, so unknown ones cannot hide them.
    assert errors[0] == {"location": ["body", "version"], "code": "string_type"}
    assert len(response.content) < 4000


def test_names_the_schema_knows_are_unchanged(api: Api) -> None:
    errors = _errors(api.post(JOBS, json.loads("{}")))
    assert [error["location"] for error in errors] == [
        ["body", name]
        for name in (
            "workflow",
            "execution",
            "requirements",
            "input",
            "retry_policy",
        )
    ]
