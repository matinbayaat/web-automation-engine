from __future__ import annotations

import html
import re
from collections import Counter
from pathlib import Path

from .models import RunReport, RunState, StepRecord, utcnow

_SENSITIVE = re.compile(r"pass|secret|token|key|cookie|auth", re.I)


class Reporter:
    def __init__(self, run_id: str, workflow: str):
        self.run_id, self.workflow = run_id, workflow
        self.started = utcnow()
        self.records: list[StepRecord] = []
        self.warnings: list[str] = []
        self.artifacts: list[str] = []
        self.js_errors: list[str] = []
        self.failed_requests: list[str] = []

    def add(self, rec: StepRecord) -> None:
        self.records.append(rec)
        self.warnings += [f"{rec.step_id}: {w}" for w in rec.warnings]
        self.artifacts += rec.artifacts

    def build(self, state: RunState, steps_total: int) -> RunReport:
        end = utcnow()
        kinds = Counter(r.error_kind for r in self.records if r.error_kind)
        ok_steps = {(r.phase, r.step_id) for r in self.records if r.status in ("ok", "skipped")}
        return RunReport(
            run_id=self.run_id, workflow=self.workflow, status=state.status,
            started_at=self.started, finished_at=end, duration_s=round((end - self.started).total_seconds(), 2),
            workflow_attempts=state.workflow_attempts, steps_total=steps_total, steps_done=len(ok_steps),
            total_attempts=len(self.records), retries=sum(1 for r in self.records if r.status == "retry"),
            error_kinds=dict(kinds), error=state.error, records=self.records,
            warnings=list(dict.fromkeys(self.warnings)), js_errors=self.js_errors[:50],
            failed_requests=self.failed_requests[:50], artifacts=list(dict.fromkeys(self.artifacts)),
            variables={k: ("***" if _SENSITIVE.search(k) else v) for k, v in state.variables.items()})


def write_report(report: RunReport, directory: str) -> tuple[Path, Path]:
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    jp, hp = d / f"{report.run_id}.json", d / f"{report.run_id}.html"
    jp.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    hp.write_text(_html(report), encoding="utf-8")
    return jp, hp


def _html(r: RunReport) -> str:
    e = html.escape
    color = {"ok": "#1a7f37", "retry": "#9a6700", "failed": "#cf222e", "skipped": "#6e7781"}
    rows = "".join(
        f"<tr><td>{e(x.phase)}</td><td>{x.index}</td><td>{e(x.step_id)}</td><td>{x.attempt}</td>"
        f"<td style='color:{color[x.status]}'><b>{x.status}</b></td><td>{e(x.error_kind or '')}</td>"
        f"<td>{x.duration_ms} ms</td><td>{e(x.error or '')[:200]}</td></tr>" for x in r.records)
    li = lambda items: "".join(f"<li>{e(i)}</li>" for i in items) or "<li>—</li>"
    return f"""<!doctype html><meta charset=utf-8><title>{e(r.workflow)} · {r.run_id}</title>
<style>body{{font:14px system-ui;margin:2rem;max-width:1100px}}table{{border-collapse:collapse;width:100%}}
td,th{{border:1px solid #d0d7de;padding:4px 8px;text-align:left}}th{{background:#f6f8fa}}</style>
<h1>{e(r.workflow)} <small>({r.run_id})</small></h1>
<p><b>Status:</b> {r.status.value} · <b>Duration:</b> {r.duration_s}s · <b>Steps:</b> {r.steps_done}/{r.steps_total}
· <b>Attempts:</b> {r.total_attempts} ({r.retries} retries) · <b>Workflow restarts:</b> {max(0, r.workflow_attempts - 1)}</p>
{f'<p style="color:#cf222e"><b>Error:</b> {e(r.error)}</p>' if r.error else ''}
<table><tr><th>phase</th><th>#</th><th>step</th><th>attempt</th><th>status</th><th>error kind</th><th>time</th><th>error</th></tr>{rows}</table>
<h3>Warnings (DOM drift / healing)</h3><ul>{li(r.warnings)}</ul>
<h3>JavaScript errors</h3><ul>{li(r.js_errors)}</ul>
<h3>Failed requests</h3><ul>{li(r.failed_requests)}</ul>
<h3>Artifacts</h3><ul>{li(r.artifacts)}</ul>
<h3>Extracted variables</h3><pre>{e(str(r.variables))}</pre>"""
