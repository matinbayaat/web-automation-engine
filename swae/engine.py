"""Orchestrator: browser pool, concurrency, step execution with retry/recovery,
checkpointing, session persistence, drift detection and reporting."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Awaitable, Callable

from playwright.async_api import Browser, BrowserContext, Page, async_playwright
from playwright.async_api import Error as PWError

from . import dom
from .actions import ACTIONS, Handler, PageRuntime, StepContext
from .config import EngineConfig
from .errors import (BrowserCrash, DOMDriftError, ErrorKind, StepFailed, classify, is_retryable)
from .logging_setup import reset_run_context, set_run_context, setup_logging
from .models import RunReport, RunState, RunStatus, StepRecord, StepSpec, WorkflowSpec, new_run_id
from .reporting import Reporter, write_report
from .session import SessionManager
from .storage import SQLiteStorage, Storage
from .templating import render_step

log = logging.getLogger("swae.engine")

# Reloading is only safe where the step does not itself submit/mutate anything.
_RELOAD_SAFE = {"wait_for", "wait_url", "extract", "assert_text"}


class BrowserPool:
    """N real browser processes (lazy), leased exclusively; each run gets its own isolated context."""

    def __init__(self, cfg: EngineConfig):
        self.cfg = cfg
        self._pw = None
        self._launcher = None
        self._queue: asyncio.Queue[Browser | None] = asyncio.Queue()

    async def start(self) -> None:
        self._pw = await async_playwright().start()
        self._launcher = getattr(self._pw, self.cfg.browser)
        for _ in range(self.cfg.browser_pool_size):
            self._queue.put_nowait(None)

    async def _launch(self) -> Browser:
        log.info("launching %s (headless=%s)", self.cfg.browser, self.cfg.headless)
        return await self._launcher.launch(headless=self.cfg.headless, slow_mo=self.cfg.slow_mo_ms,
                                           args=self.cfg.launch_args or None)

    @asynccontextmanager
    async def lease(self):
        browser = await self._queue.get()
        try:
            if browser is None or not browser.is_connected():
                browser = await self._launch()
        except BaseException:
            self._queue.put_nowait(None)  # never lose a slot
            raise
        try:
            yield browser
        finally:
            self._queue.put_nowait(browser if browser.is_connected() else None)

    async def close(self) -> None:
        while not self._queue.empty():
            b = self._queue.get_nowait()
            if b is not None:
                with contextlib.suppress(Exception):
                    await b.close()
        if self._pw:
            await self._pw.stop()


class Engine:
    def __init__(self, config: EngineConfig | None = None, storage: Storage | None = None):
        self.config = config or EngineConfig()
        self.storage: Storage = storage or SQLiteStorage(self.config.db_path)
        self.sessions = SessionManager(self.storage)
        self.pool = BrowserPool(self.config)
        self._handlers: dict[str, Handler] = {}
        self._sem: asyncio.Semaphore | None = None
        self._started = False

    # ---------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        if self._started:
            return
        setup_logging(log_file=self.config.log_file)
        await self.storage.init()
        await self.pool.start()
        self._sem = asyncio.Semaphore(self.config.max_concurrency)
        self._started = True

    async def close(self) -> None:
        if self._started:
            await self.pool.close()
            await self.storage.close()
            self._started = False

    async def __aenter__(self) -> "Engine":
        await self.start()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    def register_handler(self, name: str) -> Callable[[Handler], Handler]:
        def deco(fn: Handler) -> Handler:
            self._handlers[name] = fn
            return fn
        return deco

    # ---------------------------------------------------------------- public API
    async def run_many(self, specs: list[WorkflowSpec], resume: bool = True) -> list[RunReport]:
        """All workflows start together; `max_concurrency` bounds how many execute at once."""
        return list(await asyncio.gather(*(self.run(s, resume=resume) for s in specs)))

    async def run(self, spec: WorkflowSpec, run_id: str | None = None, resume: bool = True) -> RunReport:
        await self.start()
        state = await self.storage.load_run(run_id) if (run_id and resume) else None
        if state is not None and state.status == RunStatus.SUCCEEDED:
            log.info("run %s already succeeded; starting a fresh run instead", run_id)
            state, run_id = None, None
        resumed = state is not None
        if state is None:
            state = RunState(run_id=run_id or new_run_id(), workflow=spec.name, session_id=spec.session_id)
        rep = Reporter(state.run_id, spec.name)
        token = set_run_context(spec.name, state.run_id)
        max_attempts = spec.max_workflow_attempts or self.config.workflow_max_attempts
        try:
            assert self._sem is not None
            async with self._sem:
                if resumed:
                    log.info("resuming from step %d (url=%s)", state.next_step, state.last_url)
                for attempt in range(1, max_attempts + 1):
                    state.workflow_attempts += 1
                    state.status, state.error = RunStatus.RUNNING, None
                    await self.storage.save_run(state)
                    try:
                        await self._execute(spec, state, rep)
                        state.status = RunStatus.SUCCEEDED
                        break
                    except StepFailed as e:
                        state.status, state.error = RunStatus.FAILED, str(e)
                        break
                    except asyncio.CancelledError:
                        state.status = RunStatus.INTERRUPTED
                        await asyncio.shield(self.storage.save_run(state))
                        raise
                    except Exception as e:  # noqa: BLE001
                        kind = classify(e)
                        state.error = f"{kind.value}: {e}"
                        if kind == ErrorKind.BROWSER_CRASH and attempt < max_attempts:
                            log.warning("browser crashed (attempt %d/%d); restarting from checkpoint %d",
                                        attempt, max_attempts, state.next_step)
                            continue
                        state.status = RunStatus.FAILED
                        log.exception("workflow aborted")
                        break
                else:
                    state.status = RunStatus.FAILED
        finally:
            reset_run_context(token)
        report = rep.build(state, len(spec.steps))
        write_report(report, self.config.reports_dir)
        await asyncio.shield(self.storage.save_run(state))
        log.info("finished: %s in %.1fs (%d attempts, %d retries)", state.status.value,
                 report.duration_s, report.total_attempts, report.retries)
        return report

    # ---------------------------------------------------------------- execution
    async def _execute(self, spec: WorkflowSpec, state: RunState, rep: Reporter) -> None:
        cfg = self.config
        async with self.pool.lease() as browser:
            storage_state = await self.sessions.load(spec.session_id)
            context = await browser.new_context(
                storage_state=storage_state, viewport={"width": cfg.viewport[0], "height": cfg.viewport[1]},
                user_agent=cfg.user_agent, locale=spec.locale)
            traced = False
            if cfg.trace_on_failure:
                await context.tracing.start(screenshots=True, snapshots=True)
                traced = True
            page = await context.new_page()
            rt = self._attach(page)
            ok = False
            try:
                await self._ensure_login(spec, state, rep, page, rt, storage_state is not None)
                if state.next_step > 0 and state.last_url and spec.steps[state.next_step].action != "goto":
                    log.info("restoring location %s", state.last_url)
                    await page.goto(state.last_url, wait_until="domcontentloaded", timeout=cfg.default_timeout_ms)
                    await dom.wait_stable(page, cfg.stable_quiet_ms)
                for i in range(state.next_step, len(spec.steps)):
                    await self._run_step(spec, state, rep, page, rt, spec.steps[i], i, "main")
                    if spec.steps[i].checkpoint:
                        state.next_step, state.last_url = i + 1, page.url
                        await self.sessions.save(context, spec.session_id, spec.session_ttl_s)
                        await self.storage.save_run(state)
                state.next_step = len(spec.steps)
                ok = True
            finally:
                rep.js_errors += rt.js_errors
                rep.failed_requests += rt.failed_requests
                with contextlib.suppress(Exception):
                    if not rt.crashed:
                        await self.sessions.save(context, spec.session_id, spec.session_ttl_s)
                if traced:
                    with contextlib.suppress(Exception):
                        if ok:
                            await context.tracing.stop()
                        else:
                            p = Path(cfg.artifacts_dir) / state.run_id / "trace.zip"
                            p.parent.mkdir(parents=True, exist_ok=True)
                            await context.tracing.stop(path=str(p))
                            rep.artifacts.append(str(p))
                with contextlib.suppress(Exception):
                    await context.close()

    def _attach(self, page: Page) -> PageRuntime:
        rt = PageRuntime()
        page.on("pageerror", lambda e: rt.js_errors.append(str(e)[:300]))
        page.on("crash", lambda *_: setattr(rt, "crashed", True))

        def on_failed(r):
            if len(rt.failed_requests) < 50:
                rt.failed_requests.append(f"{r.method} {r.url[:150]} {r.failure}")

        def on_response(resp):
            try:
                if resp.request.is_navigation_request() and resp.frame == page.main_frame:
                    rt.last_status = resp.status
            except Exception:  # noqa: BLE001
                pass

        page.on("requestfailed", on_failed)
        page.on("response", on_response)
        return rt

    async def _ensure_login(self, spec: WorkflowSpec, state: RunState, rep: Reporter, page: Page,
                            rt: PageRuntime, had_session: bool) -> None:
        if not spec.login_steps:
            return
        valid = had_session and spec.auth_check is None
        if had_session and spec.auth_check:
            try:
                await page.goto(spec.auth_check.url, wait_until="domcontentloaded",
                                timeout=self.config.default_timeout_ms)
                await dom.wait_stable(page, self.config.stable_quiet_ms)
                valid = await page.locator(spec.auth_check.selector).count() > 0
            except PWError:
                valid = False
        if valid:
            log.info("stored session '%s' is valid; skipping login", spec.session_id)
            return
        if had_session:
            log.info("stored session '%s' no longer valid; logging in again", spec.session_id)
            await self.sessions.drop(spec.session_id)
        for j, step in enumerate(spec.login_steps):
            await self._run_step(spec, state, rep, page, rt, step, j, "login")

    # ------------------------------------------------------------- step runner
    async def _run_step(self, spec: WorkflowSpec, state: RunState, rep: Reporter, page: Page,
                        rt: PageRuntime, raw: StepSpec, index: int, phase: str) -> None:
        cfg = self.config
        policy = raw.retry or spec.retry or cfg.retry
        base_timeout = raw.timeout_ms or spec.step_timeout_ms or cfg.default_timeout_ms
        last_exc: BaseException | None = None
        kind = ErrorKind.UNKNOWN

        for attempt in range(1, policy.max_attempts + 1):
            t0 = time.perf_counter()
            timeout = policy.timeout_for(base_timeout, attempt)
            ctx: StepContext | None = None
            try:
                step = render_step(raw, {**spec.variables, **state.variables})
                ctx = StepContext(
                    page=page, step=step, spec_vars=spec.variables, state_vars=state.variables,
                    timeout_ms=timeout, config=cfg, rt=rt,
                    artifact_dir=Path(cfg.artifacts_dir) / state.run_id, custom_handlers=self._handlers)
                ctx.drift_check = lambda c=ctx: self._check_drift(spec, c)
                fn = ACTIONS[step.action]
                hard = timeout / 1000 * (2 + len(step.fields)) + 10  # absolute cap: a hung step cannot hang the run
                await asyncio.wait_for(fn(ctx), hard)
                if step.action == "goto" and step.check_dom is not False or (
                        step.check_dom and step.action not in ("form", "goto")):
                    await ctx.check_dom()
                await self._record(rep, StepRecord(
                    step_id=raw.id, index=index, phase=phase, attempt=attempt, status="ok",
                    duration_ms=int((time.perf_counter() - t0) * 1000), url=page.url,
                    warnings=ctx.warnings, artifacts=ctx.artifacts), state)
                log.info("[%s] %s ok (attempt %d, %d ms)", phase, raw.id, attempt, int((time.perf_counter() - t0) * 1000))
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_exc, kind = exc, classify(exc)
                if kind == ErrorKind.BROWSER_CRASH or page.is_closed() or rt.crashed:
                    await self._record(rep, StepRecord(
                        step_id=raw.id, index=index, phase=phase, attempt=attempt, status="failed",
                        error_kind=ErrorKind.BROWSER_CRASH.value, error=str(exc)[:300],
                        duration_ms=int((time.perf_counter() - t0) * 1000)), state)
                    raise BrowserCrash(str(exc)) from exc
                will_retry = policy.should_retry(kind, attempt, is_retryable(exc))
                arts = await self._capture_failure(page, state.run_id, raw.id, attempt) if (
                    not will_retry and cfg.screenshot_on_failure) else []
                await self._record(rep, StepRecord(
                    step_id=raw.id, index=index, phase=phase, attempt=attempt,
                    status="retry" if will_retry else "failed", error_kind=kind.value,
                    error=str(exc).splitlines()[0][:400] if str(exc) else type(exc).__name__,
                    duration_ms=int((time.perf_counter() - t0) * 1000), url=page.url,
                    warnings=ctx.warnings if ctx else [], artifacts=arts), state)
                if not will_retry:
                    break
                delay = policy.delay(attempt)
                log.warning("[%s] %s failed (%s) attempt %d/%d; retrying in %.1fs", phase, raw.id,
                            kind.value, attempt, policy.max_attempts, delay)
                await asyncio.sleep(delay)
                await self._recover(page, rt, raw, kind, attempt)

        if raw.optional:
            log.warning("optional step '%s' skipped after failure: %s", raw.id, last_exc)
            await self._record(rep, StepRecord(
                step_id=raw.id, index=index, phase=phase, attempt=policy.max_attempts, status="skipped",
                error_kind=kind.value, error=str(last_exc)[:300], duration_ms=0, url=page.url), state)
            return
        raise StepFailed(raw.id, kind, str(last_exc).splitlines()[0][:300] if str(last_exc) else "unknown")

    async def _record(self, rep: Reporter, rec: StepRecord, state: RunState) -> None:
        rep.add(rec)
        await self.storage.log_step(state.run_id, rec)

    async def _recover(self, page: Page, rt: PageRuntime, step: StepSpec, kind: ErrorKind, attempt: int) -> None:
        """Smart recovery between attempts: pick the least destructive action that could help."""
        try:
            server_error = rt.last_status >= 500
            slow_or_missing = kind in (ErrorKind.TIMEOUT, ErrorKind.ELEMENT_NOT_FOUND, ErrorKind.DOM_CHANGED)
            should_reload = (self.config.reload_on_retry and step.action in _RELOAD_SAFE
                             and step.options.get("reload_on_retry", True)
                             and (kind in (ErrorKind.NETWORK, ErrorKind.NAVIGATION) or server_error
                                  or (slow_or_missing and attempt >= 2)))
            if should_reload:
                log.info("recovery: reloading page (kind=%s, last_status=%s)", kind.value, rt.last_status)
                rt.last_status = 0
                await page.reload(wait_until="domcontentloaded", timeout=self.config.default_timeout_ms)
            await dom.wait_stable(page, self.config.stable_quiet_ms)
        except PWError as e:
            log.debug("recovery step failed: %s", e)

    async def _capture_failure(self, page: Page, run_id: str, step_id: str, attempt: int) -> list[str]:
        out: list[str] = []
        d = Path(self.config.artifacts_dir) / run_id
        d.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(Exception):
            p = d / f"{step_id}-attempt{attempt}.png"
            await page.screenshot(path=str(p), full_page=True)
            out.append(str(p))
        with contextlib.suppress(Exception):
            p = d / f"{step_id}-attempt{attempt}.html"
            p.write_text(await page.content(), encoding="utf-8")
            out.append(str(p))
        return out

    async def _check_drift(self, spec: WorkflowSpec, ctx: StepContext) -> None:
        """Compare the page's structural skeleton against the stored baseline for this step.
        Low similarity => the site changed; flagged in the report (and optionally fatal)."""
        await dom.wait_stable(ctx.page, self.config.stable_quiet_ms)
        tokens = await dom.skeleton(ctx.page)
        if not tokens:
            return
        key = f"{spec.name}:{ctx.step.id}"
        base = await self.storage.load_fingerprint(key)
        if base is None:
            await self.storage.save_fingerprint(key, tokens)
            log.info("DOM baseline stored for %s (%d nodes)", key, len(tokens))
            return
        sim = dom.similarity(base, tokens)
        if sim < self.config.dom_drift_threshold:
            ctx.warn(f"DOM structure drift on '{ctx.step.id}': similarity {sim:.2f} < {self.config.dom_drift_threshold}")
            if self.config.fail_on_drift:
                raise DOMDriftError(f"page structure changed (similarity {sim:.2f})")
