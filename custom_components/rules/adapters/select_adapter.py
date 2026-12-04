"""Select / input_select adapter (shared logic).

Supported properties:
  option  → {domain}.select_option

Works for both the ``select`` and ``input_select`` HA domains.
"""
from __future__ import annotations

from typing import Any

from ..arbitrator import Intent
from ..evaluator import EntitySnapshot


def reconcile_select(
    intent: Intent, entity: EntitySnapshot | None, domain: str
) -> list[tuple[str, dict[str, Any]]]:
    props = intent.properties
    if "option" not in props:
        return []

    desired = str(props["option"].value)
    current = entity.state if entity else None
    if desired == current:
        return []

    return [(f"{domain}.select_option", {"entity_id": intent.entity_id, "option": desired})]
