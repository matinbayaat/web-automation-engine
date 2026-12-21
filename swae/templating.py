from __future__ import annotations

import os
import re
from typing import Any

from .errors import ConfigError
from .models import StepSpec

_TPL = re.compile(r"\{\{\s*([\w.:\-]+)\s*\}\}")


def _lookup(key: str, variables: dict[str, Any]) -> str:
    if key.startswith("env:"):
        name = key[4:]
        if name not in os.environ:
            raise ConfigError(f"environment variable '{name}' is not set")
        return os.environ[name]
    if key not in variables:
        raise ConfigError(f"undefined variable '{key}'")
    return str(variables[key])


def render_value(v: Any, variables: dict[str, Any]) -> Any:
    if isinstance(v, str):
        return _TPL.sub(lambda m: _lookup(m.group(1), variables), v)
    if isinstance(v, list):
        return [render_value(x, variables) for x in v]
    if isinstance(v, dict):
        return {k: render_value(x, variables) for k, x in v.items()}
    return v


def render_step(step: StepSpec, variables: dict[str, Any]) -> StepSpec:
    """`{{name}}` -> workflow/extracted variable, `{{env:NAME}}` -> environment variable
    (use for passwords: they never touch the DB, the report or the logs)."""
    data = step.model_dump()
    keep = {k: data[k] for k in ("id", "action", "save_as", "handler")}
    data = render_value(data, variables)
    data.update(keep)
    return StepSpec.model_validate(data)
