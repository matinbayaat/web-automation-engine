"""Runs 3 workflows concurrently against the local demo site:
  alice - normal run (also survives the 503 on step 3 via smart retry + reload)
  bob   - simulated browser crash right before the final step -> restart from checkpoint
  carol - runs afterwards on a redesigned layout (/v2): selectors self-heal, drift is reported

  pip install -r requirements.txt && playwright install chromium
  python -m examples.run_demo [--headed]
"""
from __future__ import annotations

import asyncio
import sys

from examples.demo_server import start_server
from swae import Engine, EngineConfig, FieldSpec, StepSpec, WorkflowSpec
from swae.errors import BrowserCrash


def build(user: str, base: str, prefix: str = "", chaos: bool = False) -> WorkflowSpec:
    steps = [
        StepSpec(id="open", action="goto", url="{{base}}%s/wizard/1" % prefix),
        StepSpec(id="details", action="form", text_hint="Next",
                 submit="#next1",   # primary; text_hint heals it on the /v2 layout
                 fields=[FieldSpec(selector=["#name", "input[name=name]"], value="{{user}}"),
                         FieldSpec(selector="#email", value="{{user}}@example.com")]),
        StepSpec(id="plan", action="form", submit="#next2",
                 fields=[FieldSpec(selector="#plan", value="pro"),
                         FieldSpec(selector="#terms", value=True)]),      # dynamic: appears after 800 ms
        StepSpec(id="wait-confirm", action="wait_for", selector="#summary"),  # retried through the 503
        StepSpec(id="grab-summary", action="extract", selector="#summary", save_as="summary"),
    ]
    if chaos:
        steps.append(StepSpec(id="chaos", action="custom", handler="crash_once"))
    steps += [
        StepSpec(id="confirm", action="click", selector="#confirm"),
        StepSpec(id="order", action="extract", selector="#order-id", save_as="order_id"),
        StepSpec(id="check", action="assert_text", selector="h1", value="ORD-"),
    ]
    # one workflow name => one DOM baseline shared by all users (needed for drift detection)
    spec = WorkflowSpec(name="order-wizard", steps=steps, session_id=f"sess-{user}",
                        variables={"base": base, "user": user})
    return spec


async def main() -> None:
    srv, base = start_server()
    cfg = EngineConfig(db_path="data/demo.db", headless="--headed" not in sys.argv,
                       max_concurrency=3, browser_pool_size=3)
    crashed: set[str] = set()
    async with Engine(cfg) as eng:
        @eng.register_handler("crash_once")
        async def crash_once(ctx):
            user = ctx.variables["user"]
            if user not in crashed:
                crashed.add(user)
                raise BrowserCrash("simulated browser crash")

        # phase 1: two users in parallel -> also stores the DOM baseline
        reports = await eng.run_many([build("alice", base), build("bob", base, chaos=True)])
        # phase 2: "the site was redesigned overnight"
        reports += [await eng.run(build("carol", base, prefix="/v2"))]
    for r, user in zip(reports, ("alice", "bob", "carol")):
        print(f"\n{user:<6} {r.run_id} {r.status.value:<10} {r.duration_s}s  attempts={r.total_attempts} "
              f"retries={r.retries} restarts={r.workflow_attempts - 1}  order={r.variables.get('order_id')}")
        for w in r.warnings:
            print("   warn:", w)
    print("\nreports/*.html written; inspect with: python -m swae runs --db data/demo.db")
    srv.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
