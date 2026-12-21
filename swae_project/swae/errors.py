"""Error taxonomy: every failure is mapped to an ErrorKind so the retry/recovery
layer can decide *what* to do, not just *whether* to retry."""
from __future__ import annotations

import asyncio
from enum import Enum


class ErrorKind(str, Enum):
    TIMEOUT = "timeout"
    ELEMENT_NOT_FOUND = "element_not_found"
    DOM_CHANGED = "dom_changed"
    NAVIGATION = "navigation"
    NETWORK = "network"
    BROWSER_CRASH = "browser_crash"
    ASSERTION = "assertion"
    CONFIG = "config"
    UNKNOWN = "unknown"


class SWAEError(Exception):
    kind: ErrorKind = ErrorKind.UNKNOWN
    retryable: bool = True


class ConfigError(SWAEError):
    kind = ErrorKind.CONFIG
    retryable = False


class AssertionFailed(SWAEError):
    kind = ErrorKind.ASSERTION
    retryable = False


class ElementNotFound(SWAEError):
    kind = ErrorKind.ELEMENT_NOT_FOUND


class NetworkError(SWAEError):
    kind = ErrorKind.NETWORK


class DOMDriftError(SWAEError):
    """Raised only when EngineConfig.fail_on_drift is on. Retrying cannot fix it."""
    kind = ErrorKind.DOM_CHANGED
    retryable = False


class BrowserCrash(SWAEError):
    kind = ErrorKind.BROWSER_CRASH


class StepFailed(SWAEError):
    def __init__(self, step_id: str, kind: ErrorKind, message: str):
        super().__init__(f"step '{step_id}' failed [{kind.value}]: {message}")
        self.step_id, self.kind_, self.message = step_id, kind, message


NON_RETRYABLE = {ErrorKind.ASSERTION, ErrorKind.CONFIG}

_PATTERNS: list[tuple[ErrorKind, tuple[str, ...]]] = [
    (ErrorKind.BROWSER_CRASH, ("target closed", "browser has been closed", "page crashed",
                               "context or browser has been closed", "connection closed")),
    (ErrorKind.NETWORK, ("net::err_", "ns_error_", "err_connection", "econnrefused",
                         "err_name_not_resolved")),
    (ErrorKind.DOM_CHANGED, ("strict mode violation", "not attached", "detached from the dom",
                             "execution context was destroyed", "intercepts pointer events")),
    (ErrorKind.NAVIGATION, ("navigation", "frame was detached")),
    (ErrorKind.ELEMENT_NOT_FOUND, ("no node found", "element not found", "failed to find")),
]


def classify(exc: BaseException) -> ErrorKind:
    if isinstance(exc, SWAEError):
        return exc.kind
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or type(exc).__name__ == "TimeoutError":
        return ErrorKind.TIMEOUT
    msg = str(exc).lower()
    for kind, needles in _PATTERNS:
        if any(n in msg for n in needles):
            return kind
    return ErrorKind.UNKNOWN


def is_retryable(exc: BaseException) -> bool:
    return getattr(exc, "retryable", True) and classify(exc) not in NON_RETRYABLE
