from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID

Payload = dict[str, Any]
Report = Callable[[str, Payload], Awaitable[None]]


class AttemptFailure(Exception):
    def __init__(self, code: str, *, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True)
class Artifact:
    ref: str
    digest: str

    @classmethod
    def from_row(cls, row: Mapping[str, Any], prefix: str) -> "Artifact":
        return cls(row[f"{prefix}_ref"], row[f"{prefix}_digest"])


@dataclass(frozen=True)
class Claim:
    run_id: UUID
    request_id: UUID
    attempt_id: UUID
    role: str
    task_type: str
    phase: str
    deadline_at: datetime
    profile: Payload
    input_file: Artifact
    pinned_config: Payload
    attempt_number: int


@dataclass(frozen=True)
class Attempt:
    run_id: UUID
    request_id: UUID
    attempt_id: UUID
    role: str
    task_type: str
    phase: str
    deadline_at: datetime
    profile: Payload
    input: Payload
    guidance: str
    schema: Payload | None
    staging: Path
    working_directory: Path | None = None


@dataclass(frozen=True)
class ToolBinding:
    description: str
    schema: Payload
    call: Callable[[Payload], Awaitable[Payload]]


class Adapter(Protocol):
    async def run(
        self, attempt: Attempt, tools: Mapping[str, ToolBinding], report: Report
    ) -> Payload | None: ...
