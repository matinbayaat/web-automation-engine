from __future__ import annotations

import random

from pydantic import BaseModel, Field

from .errors import NON_RETRYABLE, ErrorKind


class RetryPolicy(BaseModel):
    """Exponential backoff + jitter. `timeout_growth` makes each attempt wait
    longer for dynamic elements (slow server => more patience, not more hammering)."""
    max_attempts: int = Field(3, ge=1, le=10)
    base_delay: float = Field(0.5, ge=0)
    backoff: float = Field(2.0, ge=1)
    max_delay: float = Field(15.0, ge=0)
    jitter: float = Field(0.25, ge=0, le=1)
    timeout_growth: float = Field(1.5, ge=1)

    def delay(self, attempt: int) -> float:
        d = min(self.max_delay, self.base_delay * self.backoff ** (attempt - 1))
        return max(0.0, d * (1 + random.uniform(-self.jitter, self.jitter)))

    def timeout_for(self, base_ms: int, attempt: int) -> int:
        return int(base_ms * self.timeout_growth ** (attempt - 1))

    def should_retry(self, kind: ErrorKind, attempt: int, retryable: bool = True) -> bool:
        return retryable and attempt < self.max_attempts and kind not in NON_RETRYABLE
