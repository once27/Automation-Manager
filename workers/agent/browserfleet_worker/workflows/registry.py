"""Approved workflow registry ensuring only trusted workflows execute."""

from __future__ import annotations

from browserfleet_worker.workflows.base import (
    SecretWorkflow,
    Workflow,
    WorkflowNotFoundError,
    declared_secrets,
)
from browserfleet_worker.workflows.demo import DemoExtractionWorkflow
from browserfleet_worker.workflows.session_demo import SessionDemoWorkflow
from browserfleet_worker.workflows.side_effect import SideEffectDemoWorkflow


class WorkflowRegistry:
    """In-memory registry of approved workflow implementations."""

    def __init__(self) -> None:
        self._registry: dict[tuple[str, str], Workflow | SecretWorkflow] = {}

    def register(
        self, name: str, version: str, workflow: Workflow | SecretWorkflow
    ) -> None:
        """Register an approved workflow version. Raises TypeError or ValueError for a
        declaration of secrets that cannot be met."""
        declared_secrets(workflow)
        self._registry[(name.strip(), version.strip())] = workflow

    def get(self, name: str, version: str) -> Workflow | SecretWorkflow:
        """Retrieve an approved workflow or raise if unapproved/unrecognized."""
        key = (name.strip(), version.strip())
        workflow = self._registry.get(key)
        if workflow is None:
            raise WorkflowNotFoundError(
                f"workflow '{name}' version '{version}' is not approved for execution"
            )
        return workflow

    def approved(self) -> list[tuple[str, str]]:
        """Every approved ``(name, version)``, in a stable order."""
        return sorted(self._registry)

    def is_approved(self, name: str, version: str) -> bool:
        """Check if a given workflow and version is approved."""
        return (name.strip(), version.strip()) in self._registry


def default_registry() -> WorkflowRegistry:
    """Construct the standard approved registry with built-in workflows."""
    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", DemoExtractionWorkflow())
    registry.register("invoice_extraction", "1.0.0", DemoExtractionWorkflow())
    # One class, two versions: the API's retry_safe flag tells them apart (ADR-0010).
    registry.register("side_effect_demo", "1.0.0", SideEffectDemoWorkflow())
    registry.register("side_effect_demo", "1.1.0", SideEffectDemoWorkflow())
    # The one approved workflow that is given a saved login (ADR-0020).
    registry.register("session_demo", "1.0.0", SessionDemoWorkflow())
    return registry
