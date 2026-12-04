"""Number / input_number adapter (shared logic).

Supported properties:
  value  → {domain}.set_value  (float, optional tolerance)

Works for both the ``number`` and ``input_number`` HA domains.
"""
from __future__ import annotations

from typing import Any

from ..arbitrator import Intent
from ..evaluator import EntitySnapshot


def reconcile_number(
    intent: Intent, entity: EntitySnapshot | None, domain: str
) -> list[tuple[str, dict[str, Any]]]:
    props = intent.properties
    if "value" not in props:
        return []

    desired = float(props["value"].value)
    tolerance = props["value"].tolerance or 0.0
    current = entity.state if entity else None

    if current is not None:
        try:
            if abs(float(current) - desired) <= tolerance:
                return []
        except (TypeError, ValueError):
            pass

    return [(f"{domain}.set_value", {"entity_id": intent.entity_id, "value": desired})]
