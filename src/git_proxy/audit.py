"""Audit trail: one event per Git request, allowed or denied."""

import logging
from collections import OrderedDict, deque
from typing import Protocol

from .models import AuditEvent

logger = logging.getLogger("git_proxy.audit")


class AuditSink(Protocol):
    async def record(self, event: AuditEvent) -> None: ...

    async def events(self, session_id: str) -> list[AuditEvent]: ...


class LoggingAuditSink:
    """Writes each event as one JSON log line and keeps recent ones in memory.

    The log line is the durable record. The in-memory copy only backs the
    audit endpoint and is bounded per session and in number of sessions; it
    outlives revocation so a revoked session can still be inspected.
    """

    def __init__(self, events_per_session: int = 1000, max_sessions: int = 10_000) -> None:
        self._events_per_session = events_per_session
        self._max_sessions = max_sessions
        self._events: OrderedDict[str, deque[AuditEvent]] = OrderedDict()

    async def record(self, event: AuditEvent) -> None:
        logger.info(event.model_dump_json(exclude_none=True))
        if not event.session_id:
            return
        events = self._events.get(event.session_id)
        if events is None:
            events = self._events[event.session_id] = deque(maxlen=self._events_per_session)
            if len(self._events) > self._max_sessions:
                self._events.popitem(last=False)
        events.append(event)

    async def events(self, session_id: str) -> list[AuditEvent]:
        return list(self._events.get(session_id, ()))
