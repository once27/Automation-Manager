"""Approved workflow registry and execution protocols."""

from browserfleet_worker.workflows.base import Workflow, WorkflowError
from browserfleet_worker.workflows.demo import DemoExtractionWorkflow
from browserfleet_worker.workflows.registry import WorkflowRegistry, default_registry

__all__ = [
    "DemoExtractionWorkflow",
    "Workflow",
    "WorkflowError",
    "WorkflowRegistry",
    "default_registry",
]
