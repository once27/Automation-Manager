"""What the example prints; ``test_sdk_end_to_end.py`` runs it against a real API."""

import runpy
from argparse import Namespace
from pathlib import Path
from typing import Any

import pytest
from sdk_support import Script, accepted, job, make_client, ok

EXAMPLE = Path(__file__).parents[1] / "examples" / "run_demo_job.py"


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
