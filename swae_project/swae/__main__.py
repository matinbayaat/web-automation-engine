"""CLI:  python -m swae run wf1.json wf2.json [--concurrency 3] [--headed]
        python -m swae resume <run_id> wf.json
        python -m swae runs"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from .config import EngineConfig
from .engine import Engine
from .models import WorkflowSpec
from .storage import SQLiteStorage


def _load(path: str) -> WorkflowSpec:
    return WorkflowSpec.model_validate_json(Path(path).read_text(encoding="utf-8"))


async def _main() -> None:
    ap = argparse.ArgumentParser(prog="swae")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run"); r.add_argument("files", nargs="+")
    r.add_argument("--concurrency", type=int, default=3); r.add_argument("--headed", action="store_true")
    r.add_argument("--db", default="data/swae.db")
    rs = sub.add_parser("resume"); rs.add_argument("run_id"); rs.add_argument("file")
    rs.add_argument("--headed", action="store_true"); rs.add_argument("--db", default="data/swae.db")
    ls = sub.add_parser("runs"); ls.add_argument("--db", default="data/swae.db")
    a = ap.parse_args()

    if a.cmd == "runs":
        st = SQLiteStorage(a.db); await st.init()
        for row in await st.list_runs():
            print(f"{row['run_id']}  {row['status']:<11} {row['workflow']:<30} {row['updated_at']}")
        return
    cfg = EngineConfig(db_path=a.db, headless=not a.headed,
                       **({"max_concurrency": a.concurrency, "browser_pool_size": a.concurrency}
                          if a.cmd == "run" else {}))
    async with Engine(cfg) as eng:
        if a.cmd == "run":
            reports = await eng.run_many([_load(f) for f in a.files])
        else:
            reports = [await eng.run(_load(a.file), run_id=a.run_id, resume=True)]
    for rep in reports:
        print(json.dumps({"run_id": rep.run_id, "workflow": rep.workflow, "status": rep.status.value,
                          "duration_s": rep.duration_s, "retries": rep.retries, "error": rep.error}))


if __name__ == "__main__":
    asyncio.run(_main())
