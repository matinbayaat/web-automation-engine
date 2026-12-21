from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from .retry import RetryPolicy


class EngineConfig(BaseModel):
    db_path: str = "data/swae.db"
    reports_dir: str = "reports"
    artifacts_dir: str = "artifacts"
    log_file: str | None = "logs/swae.log"

    browser: Literal["chromium", "firefox", "webkit"] = "chromium"
    headless: bool = True
    browser_pool_size: int = Field(3, ge=1)   # real browser processes, launched lazily
    max_concurrency: int = Field(3, ge=1)     # workflows running at once (each = isolated context)
    slow_mo_ms: int = 0
    viewport: tuple[int, int] = (1366, 850)
    user_agent: str | None = None
    launch_args: list[str] = Field(default_factory=list)

    default_timeout_ms: int = 15_000
    stable_quiet_ms: int = 300
    retry: RetryPolicy = Field(default_factory=RetryPolicy)
    workflow_max_attempts: int = 3            # whole-workflow restarts after browser crashes

    dom_drift_threshold: float = Field(0.75, ge=0, le=1)
    fail_on_drift: bool = False
    screenshot_on_failure: bool = True
    trace_on_failure: bool = True
    reload_on_retry: bool = True
