from __future__ import annotations

import json
import logging
from contextvars import ContextVar, Token
from logging.handlers import RotatingFileHandler
from pathlib import Path

_run_ctx: ContextVar[tuple[str, str]] = ContextVar("swae_run", default=("-", "-"))


def set_run_context(workflow: str, run_id: str) -> Token:
    return _run_ctx.set((workflow, run_id))


def reset_run_context(token: Token) -> None:
    _run_ctx.reset(token)


class _CtxFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.workflow, record.run_id = _run_ctx.get()
        return True


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps({
            "ts": self.formatTime(record), "level": record.levelname, "logger": record.name,
            "workflow": record.workflow, "run_id": record.run_id, "msg": record.getMessage(),
        }, ensure_ascii=False)


def setup_logging(level: str = "INFO", log_file: str | None = "logs/swae.log", json_logs: bool = False) -> None:
    """Console + rotating file. run_id/workflow are injected per asyncio task via contextvars,
    so interleaved logs of concurrent workflows stay attributable."""
    logger = logging.getLogger("swae")
    logger.setLevel(level)
    for h in list(logger.handlers):
        logger.removeHandler(h)
    fmt = _JsonFormatter() if json_logs else logging.Formatter(
        "%(asctime)s %(levelname)-7s [%(workflow)s/%(run_id)s] %(name)s: %(message)s", "%H:%M:%S")
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(log_file, maxBytes=5_000_000, backupCount=3, encoding="utf-8"))
    for h in handlers:
        h.setFormatter(fmt)
        h.addFilter(_CtxFilter())
        logger.addHandler(h)
    logger.propagate = False
