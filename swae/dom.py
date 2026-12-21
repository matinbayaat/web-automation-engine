"""DOM resilience: multi-candidate selector resolution, self-healing fallbacks,
structural fingerprints for drift detection, and mutation-based "page is settled" waits."""
from __future__ import annotations

import asyncio
import logging
import re

from playwright.async_api import Error as PWError
from playwright.async_api import Locator, Page

from .errors import ElementNotFound

log = logging.getLogger("swae.dom")

# Structural skeleton: tag/id/role/form-field-name per node, digits in ids normalised
# (so generated ids like "item-123" do not look like drift). Text content is ignored.
SKELETON_JS = r"""
() => {
  const out = [], skip = new Set(['script','style','noscript','svg','path','link','meta']);
  const walk = (el, d) => {
    if (out.length >= 600 || d > 14) return;
    const tag = el.tagName.toLowerCase();
    if (skip.has(tag)) return;
    const id = el.id ? '#' + el.id.replace(/\d+/g, 'N') : '';
    const role = el.getAttribute('role') ? '[r=' + el.getAttribute('role') + ']' : '';
    const fld = ['input','select','textarea','button'].includes(tag)
      ? '[n=' + (el.getAttribute('name') || el.type || '') + ']' : '';
    out.push(d + ':' + tag + id + role + fld);
    for (const c of el.children) walk(c, d + 1);
  };
  if (document.body) walk(document.body, 0);
  return out;
}
"""

# Resolves once the DOM has had no mutations for `quiet` ms.
STABLE_JS = r"""
(quiet) => new Promise(resolve => {
  let t = setTimeout(done, quiet);
  const mo = new MutationObserver(() => { clearTimeout(t); t = setTimeout(done, quiet); });
  mo.observe(document.documentElement, {subtree: true, childList: true, attributes: true, characterData: true});
  function done() { mo.disconnect(); resolve(true); }
})
"""


def candidates(selectors: list[str], hint: str | None = None) -> list[str]:
    """Primary selectors first, then auto-derived fallbacks from a human-readable hint."""
    out = list(selectors)
    if hint:
        q = hint.replace('"', '\\"')
        rx = re.escape(hint)
        out += [f'role=button[name="{q}"i]', f'role=link[name="{q}"i]', f"text=/{rx}/i",
                f'[placeholder*="{q}" i]', f'[aria-label*="{q}" i]']
    return out


async def resolve(page: Page, cands: list[str], timeout_ms: int, state: str = "visible") -> tuple[Locator, int]:
    """Poll all candidates until one matches. Returns (locator, index_of_candidate_used).
    Polling instead of one long wait lets a fallback win while the primary is broken."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_ms / 1000
    while True:
        for i, sel in enumerate(cands):
            try:
                loc = page.locator(sel)
                if await loc.count() > 0 and (state == "attached" or await loc.first.is_visible()):
                    return loc, i
            except PWError:
                continue  # invalid selector or mid-navigation; try the next one
        if loop.time() >= deadline:
            raise ElementNotFound(f"none of {cands} became {state} within {timeout_ms}ms")
        await asyncio.sleep(0.15)


async def wait_stable(page: Page, quiet_ms: int = 300, timeout_ms: int = 4000) -> None:
    """Best-effort settle (never raises): DOM loaded + no mutations for quiet_ms."""
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
        await asyncio.wait_for(page.evaluate(STABLE_JS, quiet_ms), timeout_ms / 1000)
    except (PWError, asyncio.TimeoutError):
        pass


async def skeleton(page: Page) -> list[str]:
    try:
        return await page.evaluate(SKELETON_JS)
    except PWError:
        return []


def similarity(a: list[str], b: list[str]) -> float:
    """Jaccard similarity of structural tokens (1.0 = identical structure)."""
    sa, sb = set(a), set(b)
    if not sa and not sb:
        return 1.0
    return len(sa & sb) / len(sa | sb)
