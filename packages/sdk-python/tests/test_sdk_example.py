"""What the example prints; ``test_sdk_end_to_end.py`` runs it against a real API."""

import runpy
from argparse import Namespace
from pathlib import Path
from typing import Any

import pytest
from browserfleet_worker.workflows.checksum import workflow_checksum
from browserfleet_worker.workflows.registry import default_registry
from sdk_support import Script, accepted, failure, job, make_client, ok, sent_body

EXAMPLE = Path(__file__).parents[1] / "examples" / "run_demo_job.py"


def test_the_example_registers_the_checksum_of_the_shipped_code() -> None:
    """Anything else is refused, or never run, with checksums enforced (ADR-0016)."""
    example = runpy.run_path(str(EXAMPLE))
    # The answer for a workflow already known, which the example accepts.
    script = Script(failure(409, "WORKFLOW_NAME_CONFLICT"))

    example["register_workflow"](make_client(script))

    workflow = default_registry().get(example["WORKFLOW"], example["VERSION"])
    assert sent_body(script.requests[0])["checksum"] == workflow_checksum(workflow)


@pytest.mark.parametrize(
    ("finished", "expected"),
    [
        ({"result": {"title": "Hello"}}, "Result: {'title': 'Hello'}"),
        (
            {"result": None, "result_withheld": True},
            "Result: not shown, because this API key lacks the scope result:read",
        ),
    ],
)
def test_the_example_says_when_a_result_is_withheld(
    finished: dict[str, Any], expected: str, capsys: pytest.CaptureFixture[str]
) -> None:
    example = runpy.run_path(str(EXAMPLE))
    # The first call of the example, tried elsewhere.
    example["run"].__globals__["register_workflow"] = lambda client: None  # pyright: ignore[reportUnknownLambdaType]
    script = Script(ok(accepted(), 202), ok(job("SUCCEEDED", **finished)))
    arguments = Namespace(
        url="https://example.com/", screenshot=None, idempotency_key=None, timeout=5
    )

    assert example["run"](make_client(script), arguments) == 0

    assert capsys.readouterr().out.splitlines()[-1] == expected
