"""Validated, provisioned worker-agent configuration."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

logger = logging.getLogger(__name__)


class ConfigError(ValueError):
    """An invalid worker.json, told by field name and error type only.

    One of the values is the credential, and pydantic's own error text quotes what it
    was given. So that error is never passed on, not even as this one's cause.
    """

    def __init__(self, path: Path, problems: list[tuple[str, str]]) -> None:
        self.problems = problems
        listed = ", ".join(f"{field} ({kind})" for field, kind in problems)
        super().__init__(f"invalid config file {path}: {listed}")


class WorkerCapabilities(BaseModel):
    """Capabilities advertised during registration, not scheduler authority."""

    model_config = ConfigDict(extra="forbid")

    browsers: list[str] = Field(min_length=1, max_length=8)
    execution_modes: list[Literal["headless", "headed"]] = Field(
        min_length=1, max_length=2
    )
    session_modes: list[Literal["ephemeral", "persistent"]] = Field(
        min_length=1, max_length=2
    )
    max_concurrency: int = Field(ge=1, le=256)
    workflow_tags: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("browsers", "workflow_tags")
    @classmethod
    def unique_nonempty_values(cls, values: list[str]) -> list[str]:
        normalized = [value.strip() for value in values]
        if any(not value for value in normalized) or len(normalized) != len(
            set(normalized)
        ):
            raise PydanticCustomError(
                "empty_or_repeated", "values must be non-empty and unique"
            )
        return normalized


class WorkerResources(BaseModel):
    """Static resource capacity advertised at registration."""

    model_config = ConfigDict(extra="forbid")

    cpu_cores: int = Field(ge=1, le=4096)
    memory_mb: int = Field(ge=128, le=16_777_216)


def _require_safe_for_sessions(
    capabilities: WorkerCapabilities, environment: object
) -> None:
    """A session is a login: only Chromium restores it, and never beside a renderer
    that runs without the sandbox. A Windows native worker always has the sandbox."""
    if capabilities.browsers != ["chromium"]:
        raise PydanticCustomError(
            "persistent_is_chromium_only",
            'session_modes "persistent" needs browsers to be "chromium" only',
        )
    if (
        environment != "windows_native"
        and os.environ.get("BROWSERFLEET_CHROMIUM_SANDBOX") != "1"
    ):
        raise PydanticCustomError(
            "persistent_needs_chromium_sandbox",
            'session_modes "persistent" needs BROWSERFLEET_CHROMIUM_SANDBOX=1',
        )


class WorkerConfig(BaseModel):
    """Machine-local configuration produced by worker provisioning."""

    model_config = ConfigDict(extra="forbid")

    endpoint: str = Field(min_length=1, max_length=2048)
    credential: SecretStr = Field(min_length=20, max_length=4096, repr=False)
    worker_id: UUID
    worker_name: str = Field(min_length=1, max_length=120)
    hostname: str | None = Field(default=None, min_length=1, max_length=255)
    platform: Literal["linux", "windows"]
    environment: Literal["docker", "linux_headed", "windows_native"]
    # Ignored: the worker reports its code's version. Older files still have it.
    worker_version: str | None = None
    protocol_version: Literal["v1"] = "v1"
    capabilities: WorkerCapabilities
    resources: WorkerResources

    @field_validator("endpoint")
    @classmethod
    def require_secure_websocket(cls, value: str) -> str:
        if not value.startswith("wss://"):
            raise PydanticCustomError("endpoint_needs_wss", "endpoint must use wss://")
        return value.rstrip("/")

    @field_validator("worker_name", "hostname")
    @classmethod
    def strip_required_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise PydanticCustomError("blank", "must not be blank")
        return normalized

    @field_validator("environment")
    @classmethod
    def require_matching_platform(cls, value: str, info: ValidationInfo) -> str:
        # The API's rule at provisioning, said here before anything connects.
        platform = info.data.get("platform")
        if platform is not None and (platform == "windows") != (
            value == "windows_native"
        ):
            raise PydanticCustomError(
                "platform_mismatch",
                "this environment cannot run on platform {platform}",
                {"platform": platform},
            )
        return value

    @field_validator("capabilities")
    @classmethod
    def require_display_for_headed(
        cls, value: WorkerCapabilities, info: ValidationInfo
    ) -> WorkerCapabilities:
        # A field validator, so that the error is named for the capabilities.
        environment = info.data.get("environment")
        if "headed" in value.execution_modes and environment == "docker":
            raise PydanticCustomError(
                "headed_needs_linux_headed",
                'execution_modes "headed" needs a worker provisioned with environment '
                '"linux_headed" or "windows_native": a "docker" worker has no display',
            )
        if environment == "windows_native":
            # They would share one desktop, and with it the focus and the clipboard.
            if "headed" in value.execution_modes and value.max_concurrency != 1:
                raise PydanticCustomError(
                    "windows_headed_needs_max_concurrency_1",
                    'a "windows_native" worker that offers "headed" runs one job at a '
                    "time: set max_concurrency to 1",
                )
            if value.browsers != ["chromium"]:
                raise PydanticCustomError(
                    "windows_native_is_chromium_only",
                    'a "windows_native" worker runs "chromium" only',
                )
        if "persistent" in value.session_modes:
            _require_safe_for_sessions(value, environment)
        return value

    @model_validator(mode="after")
    def require_concurrency_match(self) -> WorkerConfig:
        if self.capabilities.max_concurrency < 1:
            raise ValueError("capabilities.max_concurrency must be positive")
        return self


def load_config(path: Path) -> WorkerConfig:
    """Load a local JSON provisioned-worker configuration without logging it.

    Raises ConfigError, or ValueError for a file that cannot be read as JSON.
    """

    try:
        # Windows PowerShell 5.1 writes "utf8" with a byte order mark.
        raw = path.read_text(encoding="utf-8-sig")
        payload = json.loads(raw)
    except OSError as error:
        raise ValueError(f"unable to read config file: {path}") from error
    except UnicodeDecodeError as error:  # such as UTF-16, from a Windows editor
        raise ValueError(f"config file is not UTF-8 text: {path}") from error
    except json.JSONDecodeError as error:
        raise ValueError(f"config file is not valid JSON: {path}") from error
    try:
        config = WorkerConfig.model_validate(payload)
    except ValidationError as error:
        problems = [
            (
                ".".join(str(part) for part in problem["loc"]) or "the file",
                problem["type"],
            )
            for problem in error.errors(
                include_url=False, include_input=False, include_context=False
            )
        ]
        raise ConfigError(path, problems) from None
    if config.worker_version is not None:
        logger.warning(
            "worker_version in %s is ignored, the worker reports its own version: "
            "remove the key",
            path,
        )
    return config
