"""Browser-free tests. FakeBrowser lets us exercise the real Engine.run() loop
(retry, recovery, checkpointing, crash-restart, resume) without Playwright binaries."""
import asyncio
from contextlib import asynccontextmanager

import pytest

from swae import Engine, EngineConfig, RetryPolicy, RunStatus, StepSpec, WorkflowSpec
from swae.dom import similarity
from swae.errors import (AssertionFailed, BrowserCrash, ConfigError, ErrorKind, ElementNotFound, classify)
from swae.models import RunState
from swae.storage import SQLiteStorage
from swae.templating import render_step


# ------------------------------------------------------------------ fakes
class FakePage:
    url = "about:blank"
    main_frame = object()
    def __init__(self): self.reloads = 0; self._closed = False
    def on(self, *a): pass
    def is_closed(self): return self._closed
    async def goto(self, url, **k): self.url = url
    async def reload(self, **k): self.reloads += 1
    async def wait_for_load_state(self, *a, **k): pass
    async def evaluate(self, *a, **k): return True
    async def screenshot(self, **k): pass
    async def content(self): return "<html/>"
class _Tracing:
    async def start(self, **k): pass
    async def stop(self, **k): pass
class FakeContext:
    def __init__(self, page): self.page = page; self.tracing = _Tracing()
    async def new_page(self): return self.page
    async def storage_state(self): return {"cookies": [{"name": "sid"}], "origins": []}
    async def close(self): pass
class FakeBrowser:
    def __init__(self): self.pages = []
    async def new_context(self, **k):
        p = FakePage(); self.pages.append(p); return FakeContext(p)

def make_engine(tmp_path):
    cfg = EngineConfig(db_path=str(tmp_path / "t.db"), reports_dir=str(tmp_path / "r"),
                       artifacts_dir=str(tmp_path / "a"), log_file=None, max_concurrency=2,
                       retry=RetryPolicy(max_attempts=3, base_delay=0, jitter=0))
    eng = Engine(cfg)
    browser = FakeBrowser()

    @asynccontextmanager
    async def lease():
        yield browser
    eng.pool.lease = lease
    async def noop(): eng._sem = asyncio.Semaphore(2); eng._started = True
    eng.pool.start = lambda: asyncio.sleep(0)
    return eng, browser

async def boot(eng):
    await eng.storage.init(); eng._sem = asyncio.Semaphore(2); eng._started = True

def custom(i, handler, **kw): return StepSpec(id=i, action="custom", handler=handler, **kw)


# ------------------------------------------------------------------ unit tests
def test_classify():
    assert classify(TimeoutError()) == ErrorKind.TIMEOUT
    assert classify(Exception("net::ERR_CONNECTION_REFUSED at x")) == ErrorKind.NETWORK
    assert classify(Exception("Element is not attached to the DOM")) == ErrorKind.DOM_CHANGED
    assert classify(Exception("Target page, context or browser has been closed")) == ErrorKind.BROWSER_CRASH
    assert classify(AssertionFailed("x")) == ErrorKind.ASSERTION

def test_retry_policy():
    p = RetryPolicy(max_attempts=3, base_delay=1, backoff=2, jitter=0, max_delay=3)
    assert [p.delay(i) for i in (1, 2, 3)] == [1, 2, 3]
    assert p.timeout_for(1000, 3) == 2250
    assert p.should_retry(ErrorKind.TIMEOUT, 1) and not p.should_retry(ErrorKind.TIMEOUT, 3)
    assert not p.should_retry(ErrorKind.ASSERTION, 1)

def test_step_validation():
    with pytest.raises(ValueError): StepSpec(id="x", action="click")
    with pytest.raises(ValueError): StepSpec(id="x", action="goto")
    StepSpec(id="x", action="click", text_hint="Next")
    with pytest.raises(ValueError):
        WorkflowSpec(name="w", steps=[StepSpec(id="a", action="goto", url="u")] * 2)

def test_templating(monkeypatch):
    monkeypatch.setenv("PW", "s3cret")
    s = StepSpec(id="f", action="fill", selector="#a", value="{{u}}-{{env:PW}}")
    assert render_step(s, {"u": "bob"}).value == "bob-s3cret"
    with pytest.raises(ConfigError): render_step(s, {})

def test_similarity():
    assert similarity(["a", "b"], ["a", "b"]) == 1.0
    assert similarity(["a", "b"], ["c", "d"]) == 0.0

def test_storage_roundtrip(tmp_path):
    async def go():
        st = SQLiteStorage(str(tmp_path / "s.db")); await st.init()
        s = RunState(workflow="w", next_step=2, variables={"k": 1}); await st.save_run(s)
        got = await st.load_run(s.run_id); assert got.next_step == 2 and got.variables == {"k": 1}
        await st.save_fingerprint("k", ["a"]); assert await st.load_fingerprint("k") == ["a"]
        from datetime import datetime, timedelta, timezone
        await st.save_session("x", {"cookies": []}, datetime.now(timezone.utc) + timedelta(hours=1))
        assert (await st.load_session("x"))[0] == {"cookies": []}
        await st.close()
    asyncio.run(go())


# ------------------------------------------------------- engine-level (fake browser)
def test_retry_then_success_and_recovery(tmp_path):
    async def go():
        eng, browser = make_engine(tmp_path); await boot(eng)
        calls = {"n": 0}
        @eng.register_handler("flaky")
        async def flaky(ctx):
            calls["n"] += 1
            if calls["n"] < 3: raise ElementNotFound("nope")
        spec = WorkflowSpec(name="w", steps=[custom("s1", "flaky")])
        rep = await eng.run(spec)
        assert rep.status == RunStatus.SUCCEEDED and calls["n"] == 3 and rep.retries == 2
        assert rep.error_kinds == {"element_not_found": 2}
    asyncio.run(go())

def test_reload_only_for_safe_steps(tmp_path):
    async def go():
        eng, browser = make_engine(tmp_path); await boot(eng)
        n = {"i": 0}
        @eng.register_handler("flaky")
        async def flaky(ctx):
            n["i"] += 1
            if n["i"] < 3: raise TimeoutError()
        await eng.run(WorkflowSpec(name="w", steps=[custom("s1", "flaky")]))
        assert browser.pages[0].reloads == 0          # custom => not reload-safe
    asyncio.run(go())

def test_assertion_not_retried_and_fails(tmp_path):
    async def go():
        eng, _ = make_engine(tmp_path); await boot(eng)
        n = {"i": 0}
        @eng.register_handler("bad")
        async def bad(ctx): n["i"] += 1; raise AssertionFailed("wrong text")
        rep = await eng.run(WorkflowSpec(name="w", steps=[custom("s1", "bad")]))
        assert rep.status == RunStatus.FAILED and n["i"] == 1 and "assertion" in rep.error
    asyncio.run(go())

def test_optional_step_is_skipped(tmp_path):
    async def go():
        eng, _ = make_engine(tmp_path); await boot(eng)
        @eng.register_handler("bad")
        async def bad(ctx): raise ElementNotFound("cookie banner missing")
        @eng.register_handler("ok")
        async def ok(ctx): ctx.set_var("x", 1)
        rep = await eng.run(WorkflowSpec(name="w", steps=[custom("banner", "bad", optional=True), custom("s2", "ok")]))
        assert rep.status == RunStatus.SUCCEEDED and rep.variables == {"x": 1}
        assert any(r.status == "skipped" for r in rep.records)
    asyncio.run(go())

def test_crash_restarts_from_checkpoint(tmp_path):
    async def go():
        eng, browser = make_engine(tmp_path); await boot(eng)
        ran: list[str] = []
        crashed = {"done": False}
        def mk(name):
            @eng.register_handler(name)
            async def h(ctx):
                ran.append(name)
                if name == "s3" and not crashed["done"]:
                    crashed["done"] = True; raise BrowserCrash("boom")
        for n in ("s1", "s2", "s3", "s4"): mk(n)
        rep = await eng.run(WorkflowSpec(name="w", session_id="sess",
                                         steps=[custom(n, n) for n in ("s1", "s2", "s3", "s4")]))
        assert rep.status == RunStatus.SUCCEEDED and rep.workflow_attempts == 2
        assert ran == ["s1", "s2", "s3", "s3", "s4"]       # s1/s2 NOT re-executed
        assert len(browser.pages) == 2                      # fresh context after crash
    asyncio.run(go())

def test_resume_failed_run_by_id(tmp_path):
    async def go():
        eng, _ = make_engine(tmp_path); await boot(eng)
        ran: list[str] = []; fail = {"on": True}
        @eng.register_handler("a")
        async def a(ctx): ran.append("a"); ctx.set_var("token", "T1")
        @eng.register_handler("b")
        async def b(ctx):
            ran.append("b")
            if fail["on"]: raise AssertionFailed("site down")
            assert ctx.variables["token"] == "T1"           # state restored from DB
        spec = WorkflowSpec(name="w", steps=[custom("a", "a"), custom("b", "b")])
        r1 = await eng.run(spec, run_id="run1")
        assert r1.status == RunStatus.FAILED
        fail["on"] = False
        r2 = await eng.run(spec, run_id="run1")             # resume
        assert r2.status == RunStatus.SUCCEEDED and ran == ["a", "b", "b"]
    asyncio.run(go())

def test_concurrency_is_bounded(tmp_path):
    async def go():
        eng, _ = make_engine(tmp_path); await boot(eng)
        cur = {"n": 0, "max": 0}
        @eng.register_handler("work")
        async def work(ctx):
            cur["n"] += 1; cur["max"] = max(cur["max"], cur["n"])
            await asyncio.sleep(0.05); cur["n"] -= 1
        specs = [WorkflowSpec(name=f"w{i}", steps=[custom("s", "work")]) for i in range(6)]
        reps = await eng.run_many(specs)
        assert all(r.status == RunStatus.SUCCEEDED for r in reps) and cur["max"] == 2
    asyncio.run(go())
