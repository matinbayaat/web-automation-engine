"""Pydantic models: workflow definition (input), run state (persisted), report (output)."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from .retry import RetryPolicy


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_run_id() -> str:
    return uuid.uuid4().hex[:12]


def _as_list(v: str | list[str] | None) -> list[str]:
    if v is None:
        return []
    return [v] if isinstance(v, str) else list(v)


# ----------------------------------------------------------------- definition
class FieldSpec(BaseModel):
    selector: str | list[str]
    value: str | bool | list[str] | None = None
    type: Literal["auto", "text", "select", "check", "radio", "file"] = "auto"
    optional: bool = False


ActionName = Literal["goto", "click", "fill", "select", "check", "press", "wait_for", "wait_url",
                     "extract", "assert_text", "screenshot", "set_var", "form", "custom"]

# "a|b" means "a or b"
_REQUIRES: dict[str, tuple[str, ...]] = {
    "goto": ("url",), "click": ("selector|text_hint",), "fill": ("selector|text_hint", "value"),
    "select": ("selector", "value"), "check": ("selector",), "press": ("selector", "value"),
    "wait_for": ("selector",), "wait_url": ("value",), "extract": ("selector", "save_as"),
    "assert_text": ("selector", "value"), "screenshot": (), "set_var": ("save_as", "value"),
    "form": ("fields",), "custom": ("handler",),
}


class StepSpec(BaseModel):
    id: str
    action: ActionName
    selector: str | list[str] | None = None   # ordered fallbacks: first = primary
    text_hint: str | None = None              # self-healing: derive role/text/aria fallbacks
    url: str | None = None
    value: str | None = None
    fields: list[FieldSpec] = Field(default_factory=list)
    submit: str | list[str] | None = None     # for action="form"
    save_as: str | None = None
    handler: str | None = None
    timeout_ms: int | None = Field(None, gt=0)
    retry: RetryPolicy | None = None
    optional: bool = False                    # failure => warning, workflow continues
    check_dom: bool | None = None             # DOM-drift check (default: goto/form only)
    checkpoint: bool = True
    options: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_required(self) -> "StepSpec":
        for req in _REQUIRES[self.action]:
            if not any(getattr(self, alt) for alt in req.split("|")):
                raise ValueError(f"step '{self.id}': action '{self.action}' requires {req.replace('|', ' or ')}")
        return self

    @property
    def selectors(self) -> list[str]:
        return _as_list(self.selector)

    @property
    def submit_selectors(self) -> list[str]:
        return _as_list(self.submit)


class AuthCheck(BaseModel):
    url: str
    selector: str  # present only when logged in


class WorkflowSpec(BaseModel):
    name: str
    description: str = ""
    steps: list[StepSpec] = Field(min_length=1)
    variables: dict[str, str] = Field(default_factory=dict)  # inputs; never persisted
    session_id: str | None = None
    login_steps: list[StepSpec] = Field(default_factory=list)
    auth_check: AuthCheck | None = None
    session_ttl_s: int = 24 * 3600
    step_timeout_ms: int | None = None
    retry: RetryPolicy | None = None
    max_workflow_attempts: int | None = None
    locale: str | None = None

    @field_validator("steps", "login_steps")
    @classmethod
    def _unique_ids(cls, v: list[StepSpec]) -> list[StepSpec]:
        ids = [s.id for s in v]
        if len(ids) != len(set(ids)):
            raise ValueError("step ids must be unique")
        return v


# ------------------------------------------------------------------ run state
class RunStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class RunState(BaseModel):
    """Everything needed to resume a run. Contains only runtime-produced data
    (extracted values), never input variables/secrets."""
    run_id: str = Field(default_factory=new_run_id)
    workflow: str
    status: RunStatus = RunStatus.PENDING
    next_step: int = 0
    variables: dict[str, Any] = Field(default_factory=dict)
    last_url: str | None = None
    session_id: str | None = None
    workflow_attempts: int = 0
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


# --------------------------------------------------------------------- report
class StepRecord(BaseModel):
    step_id: str
    index: int
    phase: Literal["login", "main"] = "main"
    attempt: int
    status: Literal["ok", "retry", "failed", "skipped"]
    error_kind: str | None = None
    error: str | None = None
    duration_ms: int
    url: str | None = None
    warnings: list[str] = Field(default_factory=list)
    artifacts: list[str] = Field(default_factory=list)
    ts: datetime = Field(default_factory=utcnow)


class RunReport(BaseModel):
    run_id: str
    workflow: str
    status: RunStatus
    started_at: datetime
    finished_at: datetime
    duration_s: float
    workflow_attempts: int
    steps_total: int
    steps_done: int
    total_attempts: int
    retries: int
    error_kinds: dict[str, int]
    error: str | None
    records: list[StepRecord]
    warnings: list[str]
    js_errors: list[str]
    failed_requests: list[str]
    artifacts: list[str]
    variables: dict[str, Any]
