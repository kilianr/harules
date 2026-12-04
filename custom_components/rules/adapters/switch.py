"""Switch domain adapter.

Supported properties:
  state  → switch.turn_on / switch.turn_off
"""
from __future__ import annotations

from typing import Any

from ..arbitrator import Intent
from ..evaluator import EntitySnapshot


def reconcile_switch(
    intent: Intent,
    entity: EntitySnapshot | None,
) -> list[tuple[str, dict[str, Any]]]:
    props = intent.properties
    if "state" not in props:
        return []

    desired = str(props["state"].value)
    current = entity.state if entity else None

    if desired == current:
        return []

    service_map = {"on": "switch.turn_on", "off": "switch.turn_off"}
    service = service_map.get(desired)
    if service is None:
        return []
    return [(service, {"entity_id": intent.entity_id})]
