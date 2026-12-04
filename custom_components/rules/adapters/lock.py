"""Lock domain adapter.

Supported properties:
  state  → lock.lock / lock.unlock
"""
from __future__ import annotations

from typing import Any

from ..arbitrator import Intent
from ..evaluator import EntitySnapshot
from ..properties import state_satisfies


def reconcile_lock(intent: Intent, entity: EntitySnapshot | None) -> list[tuple[str, dict[str, Any]]]:
    props = intent.properties
    if "state" not in props:
        return []

    desired = str(props["state"].value)
    current = entity.state if entity else None
    if state_satisfies(desired, current):
        return []

    service_map = {"locked": "lock.lock", "unlocked": "lock.unlock"}
    service = service_map.get(desired)
    if service is None:
        return []
    return [(service, {"entity_id": intent.entity_id})]
