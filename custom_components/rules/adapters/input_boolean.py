"""Input boolean adapter.

Supported properties:
  state  → input_boolean.turn_on / input_boolean.turn_off
"""
from __future__ import annotations

from typing import Any

from ..arbitrator import Intent
from ..evaluator import EntitySnapshot


def reconcile_input_boolean(
    intent: Intent, entity: EntitySnapshot | None
) -> list[tuple[str, dict[str, Any]]]:
    props = intent.properties
    if "state" not in props:
        return []

    desired = str(props["state"].value)
    current = entity.state if entity else None
    if desired == current:
        return []

    service_map = {"on": "input_boolean.turn_on", "off": "input_boolean.turn_off"}
    service = service_map.get(desired)
    if service is None:
        return []
    return [(service, {"entity_id": intent.entity_id})]
