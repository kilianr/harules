"""Per-entity rolling event log for the HArules entity detail page.

Records what the engine did to each managed entity: winning-rule changes,
status changes, manual overrides (created / ended / extended / cleared) and
the service calls issued to enforce rules.

Timestamps are wall-clock UTC ISO strings — the log is display-only and must
survive restarts, so monotonic time is not useful here.

The log is bounded per entity by both entry count and age so the persisted
store stays small.
"""
from __future__ import annotations

import datetime
from collections import deque
from typing import Any

MAX_EVENTS_PER_ENTITY = 300
MAX_AGE = datetime.timedelta(days=7)

# Event kinds
WINNER = "winner"            # data: from, to (rule ids or None), to_phantom
STATUS = "status"            # data: from, to
OVERRIDE_CREATED = "override_created"    # data: overridden_rule, properties, expires_at
OVERRIDE_ENDED = "override_ended"        # data: reason ("expired" | "ended")
OVERRIDE_CLEARED = "override_cleared"    # data: via ("panel" / "action")
OVERRIDE_EXTENDED = "override_extended"  # data: added_secs, expires_at
ENFORCED = "enforced"        # data: service, data, rule, ok


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def mono_to_iso(mono: float | None, now_mono: float, now_utc: datetime.datetime) -> str | None:
    """Convert a monotonic timestamp to a UTC ISO string."""
    if mono is None:
        return None
    return (now_utc + datetime.timedelta(seconds=mono - now_mono)).isoformat()


class EntityHistory:
    """Bounded per-entity event log."""

    def __init__(
        self,
        max_events: int = MAX_EVENTS_PER_ENTITY,
        max_age: datetime.timedelta = MAX_AGE,
    ) -> None:
        self._max_events = max_events
        self._max_age = max_age
        self._events: dict[str, deque[dict[str, Any]]] = {}
        self.dirty = False

    def record(
        self,
        entity_id: str,
        kind: str,
        ts: datetime.datetime | None = None,
        **data: Any,
    ) -> None:
        """Append an event for *entity_id*."""
        ts = ts or _utcnow()
        log = self._events.get(entity_id)
        if log is None:
            log = deque(maxlen=self._max_events)
            self._events[entity_id] = log
        log.append({"ts": ts.isoformat(), "kind": kind, **data})
        self.dirty = True

    def get(self, entity_id: str, now: datetime.datetime | None = None) -> list[dict[str, Any]]:
        """Return events for *entity_id*, oldest first, pruning expired ones."""
        self._prune(entity_id, now or _utcnow())
        return list(self._events.get(entity_id, ()))

    def _prune(self, entity_id: str, now: datetime.datetime) -> None:
        log = self._events.get(entity_id)
        if not log:
            return
        cutoff = now - self._max_age
        while log:
            try:
                ts = datetime.datetime.fromisoformat(log[0]["ts"])
            except (KeyError, ValueError, TypeError):
                log.popleft()
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=datetime.timezone.utc)
            if ts >= cutoff:
                break
            log.popleft()
            self.dirty = True

    def to_dict(self) -> dict[str, list[dict[str, Any]]]:
        """Serialise for HA Store (prunes old entries first)."""
        now = _utcnow()
        for eid in list(self._events):
            self._prune(eid, now)
            if not self._events[eid]:
                del self._events[eid]
        return {eid: list(log) for eid, log in self._events.items()}

    def load(self, raw: Any) -> None:
        """Restore from HA Store data; tolerates malformed input."""
        self._events = {}
        if not isinstance(raw, dict):
            return
        for eid, events in raw.items():
            if not isinstance(eid, str) or not isinstance(events, list):
                continue
            log: deque[dict[str, Any]] = deque(maxlen=self._max_events)
            for ev in events:
                if isinstance(ev, dict) and "ts" in ev and "kind" in ev:
                    log.append(ev)
            if log:
                self._events[eid] = log
        self.dirty = False
