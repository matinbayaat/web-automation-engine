from __future__ import annotations

import logging
from datetime import timedelta

from playwright.async_api import BrowserContext

from .models import utcnow
from .storage import Storage

log = logging.getLogger("swae.session")


class SessionManager:
    """Persists Playwright `storage_state` (cookies + localStorage) per session_id so that
    separate runs, restarts and crash-recoveries reuse one authenticated identity."""

    def __init__(self, storage: Storage):
        self.storage = storage

    async def load(self, session_id: str | None) -> dict | None:
        if not session_id:
            return None
        row = await self.storage.load_session(session_id)
        if row is None:
            return None
        state, expires = row
        if expires < utcnow():
            log.info("session %s expired, dropping", session_id)
            await self.storage.delete_session(session_id)
            return None
        return state

    async def save(self, context: BrowserContext, session_id: str | None, ttl_s: int) -> None:
        if not session_id:
            return
        state = await context.storage_state()
        await self.storage.save_session(session_id, state, utcnow() + timedelta(seconds=ttl_s))
        log.debug("session %s saved (%d cookies)", session_id, len(state.get("cookies", [])))

    async def drop(self, session_id: str | None) -> None:
        if session_id:
            await self.storage.delete_session(session_id)
