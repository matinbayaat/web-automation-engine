"""Built-in step actions. Each is `async def handler(ctx: StepContext)`; they raise on
failure and leave retry/recovery to the engine, so they stay small and idempotent-ish."""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from playwright.async_api import Error as PWError
from playwright.async_api import Locator, Page

from .config import EngineConfig
from .dom import candidates, resolve, wait_stable
from .errors import AssertionFailed, ConfigError, NetworkError
from .models import FieldSpec, StepSpec

log = logging.getLogger("swae.actions")
Handler = Callable[["StepContext"], Awaitable[Any]]
ACTIONS: dict[str, Handler] = {}


def action(name: str):
    def deco(fn: Handler) -> Handler:
        ACTIONS[name] = fn
        return fn
    return deco


@dataclass
class PageRuntime:
    """Per-page observations used for smarter recovery and for the report."""
    js_errors: list[str] = field(default_factory=list)
    failed_requests: list[str] = field(default_factory=list)
    last_status: int = 0
    crashed: bool = False


@dataclass
class StepContext:
    page: Page
    step: StepSpec
    spec_vars: dict[str, str]
    state_vars: dict[str, Any]
    timeout_ms: int
    config: EngineConfig
    rt: PageRuntime
    artifact_dir: Path
    custom_handlers: dict[str, Handler]
    warnings: list[str] = field(default_factory=list)
    artifacts: list[str] = field(default_factory=list)
    drift_check: Callable[[], Awaitable[None]] | None = None

    @property
    def variables(self) -> dict[str, Any]:
        return {**self.spec_vars, **self.state_vars}

    def set_var(self, name: str, value: Any) -> None:
        self.state_vars[name] = value

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)
        log.warning("step '%s': %s", self.step.id, msg)

    async def locate(self, selectors: list[str] | None = None, state: str = "visible",
                     hint: bool = True, first: bool = True) -> Locator:
        sels = self.step.selectors if selectors is None else selectors
        cands = candidates(sels, self.step.text_hint if hint else None)
        loc, idx = await resolve(self.page, cands, self.timeout_ms, state)
        if idx > 0:
            self.warn(f"selector drift: primary '{cands[0]}' failed, healed with '{cands[idx]}'")
        return loc.first if first else loc

    async def settle(self) -> None:
        await wait_stable(self.page, self.config.stable_quiet_ms)

    async def check_dom(self) -> None:
        if self.drift_check:
            await self.drift_check()


# ------------------------------------------------------------------ navigation
@action("goto")
async def _goto(ctx: StepContext):
    url = ctx.step.url
    resp = await ctx.page.goto(url, wait_until=ctx.step.options.get("wait_until", "domcontentloaded"),
                               timeout=ctx.timeout_ms)
    if resp is not None and resp.status >= 500:
        raise NetworkError(f"HTTP {resp.status} for {url}")
    await ctx.settle()


@action("wait_url")
async def _wait_url(ctx: StepContext):
    pat: Any = re.compile(ctx.step.value) if ctx.step.options.get("regex") else ctx.step.value
    await ctx.page.wait_for_url(pat, timeout=ctx.timeout_ms)
    await ctx.settle()


@action("wait_for")
async def _wait_for(ctx: StepContext):
    state = ctx.step.options.get("state", "visible")
    if state in ("hidden", "detached"):
        await ctx.page.locator(ctx.step.selectors[0]).first.wait_for(state=state, timeout=ctx.timeout_ms)
    else:
        await ctx.locate(state=state)


# ----------------------------------------------------------------- interaction
@action("click")
async def _click(ctx: StepContext):
    loc = await ctx.locate()
    await loc.click(timeout=ctx.timeout_ms)
    await ctx.settle()


@action("fill")
async def _fill(ctx: StepContext):
    await (await ctx.locate()).fill(ctx.step.value, timeout=ctx.timeout_ms)


@action("select")
async def _select(ctx: StepContext):
    await _select_option(await ctx.locate(), ctx.step.value, ctx.timeout_ms)


@action("check")
async def _check(ctx: StepContext):
    checked = str(ctx.step.value).lower() not in ("false", "0", "no") if ctx.step.value is not None else True
    await (await ctx.locate()).set_checked(checked, timeout=ctx.timeout_ms)


@action("press")
async def _press(ctx: StepContext):
    await (await ctx.locate()).press(ctx.step.value, timeout=ctx.timeout_ms)
    await ctx.settle()


async def _select_option(loc: Locator, value: Any, timeout: int) -> None:
    vals = value if isinstance(value, list) else [str(value)]
    try:
        await loc.select_option(value=vals, timeout=min(timeout, 3000))
    except PWError:
        await loc.select_option(label=vals, timeout=timeout)  # fall back to visible label


async def apply_field(ctx: StepContext, f: FieldSpec) -> None:
    sels = [f.selector] if isinstance(f.selector, str) else list(f.selector)
    try:
        loc = await ctx.locate(sels, hint=False)
    except Exception:
        if f.optional:
            ctx.warn(f"optional field {sels[0]} not found, skipped")
            return
        raise
    kind = f.type
    if kind == "auto":
        info = await loc.evaluate("e => ({tag: e.tagName.toLowerCase(), type: (e.type || '').toLowerCase()})")
        kind = ("select" if info["tag"] == "select" else
                "check" if info["type"] == "checkbox" else
                "radio" if info["type"] == "radio" else
                "file" if info["type"] == "file" else "text")
    t = ctx.timeout_ms
    if kind == "text":
        await loc.fill("" if f.value is None else str(f.value), timeout=t)
    elif kind == "select":
        await _select_option(loc, f.value, t)
    elif kind == "check":
        await loc.set_checked(bool(f.value) if not isinstance(f.value, str)
                              else f.value.lower() not in ("false", "0", "no", ""), timeout=t)
    elif kind == "radio":
        await loc.check(timeout=t)
    elif kind == "file":
        await loc.set_input_files(f.value, timeout=t)


@action("form")
async def _form(ctx: StepContext):
    """One page of a multi-step form: fill all fields, DOM-drift check on the fully
    rendered page, then submit. Chain several `form` steps for a wizard; each is a checkpoint."""
    for f in ctx.step.fields:
        await apply_field(ctx, f)
    if ctx.step.check_dom is not False:
        await ctx.check_dom()
    if ctx.step.submit_selectors or ctx.step.text_hint:
        btn = await ctx.locate(ctx.step.submit_selectors)
        await btn.click(timeout=ctx.timeout_ms)
        await ctx.settle()


# ------------------------------------------------------------------ data / misc
@action("extract")
async def _extract(ctx: StepContext):
    attr = ctx.step.options.get("attr")
    if ctx.step.options.get("all"):
        loc = await ctx.locate(first=False)
        n = await loc.count()
        val: Any = [(await loc.nth(i).get_attribute(attr)) if attr else (await loc.nth(i).inner_text())
                    for i in range(n)]
    else:
        loc = await ctx.locate()
        val = (await loc.get_attribute(attr)) if attr else (await loc.inner_text())
        val = val.strip() if isinstance(val, str) else val
    ctx.set_var(ctx.step.save_as, val)


@action("assert_text")
async def _assert_text(ctx: StepContext):
    loc = await ctx.locate()
    want, ic = ctx.step.value, ctx.step.options.get("ignore_case", False)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ctx.timeout_ms / 1000
    while True:  # dynamic text: poll until it matches or time runs out
        text = await loc.inner_text()
        if (want.lower() in text.lower()) if ic else (want in text):
            return
        if loop.time() >= deadline:
            raise AssertionFailed(f"expected text {want!r} not found in {text[:120]!r}")
        await asyncio.sleep(0.2)


@action("screenshot")
async def _screenshot(ctx: StepContext):
    ctx.artifact_dir.mkdir(parents=True, exist_ok=True)
    path = ctx.artifact_dir / f"{ctx.step.id}.png"
    await ctx.page.screenshot(path=str(path), full_page=True)
    ctx.artifacts.append(str(path))


@action("set_var")
async def _set_var(ctx: StepContext):
    ctx.set_var(ctx.step.save_as, ctx.step.value)


@action("custom")
async def _custom(ctx: StepContext):
    fn = ctx.custom_handlers.get(ctx.step.handler)
    if fn is None:
        raise ConfigError(f"no custom handler registered as '{ctx.step.handler}'")
    return await fn(ctx)
