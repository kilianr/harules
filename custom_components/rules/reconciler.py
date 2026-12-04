"""Reconciler: winning intents → HA service calls (via the domain adapters).

Pure function — it never executes calls; the engine does
(``HARulesEngine._execute_action``).  An adapter that fails on one entity
(e.g. a non-numeric attribute) is logged and skipped; it must not abort the
cycle for every other entity.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .adapters.alarm_control_panel import reconcile_alarm_control_panel
from .adapters.climate import reconcile_climate
from .adapters.cover import reconcile_cover
from .adapters.fan import reconcile_fan
from .adapters.humidifier import reconcile_humidifier
from .adapters.input_boolean import reconcile_input_boolean
from .adapters.light import reconcile_light
from .adapters.lock import reconcile_lock
from .adapters.media_player import reconcile_media_player
from .adapters.number_adapter import reconcile_number
from .adapters.select_adapter import reconcile_select
from .adapters.switch import reconcile_switch
from .adapters.valve import reconcile_valve
from .arbitrator import Intent
from .evaluator import Snapshot

_LOGGER = logging.getLogger(__name__)


@dataclass
class ServiceCallAction:
    """An HA service call synthesised by the reconciler from a winning intent."""
    service: str
    data: dict[str, Any]
    intent: Intent  # source intent — preserved for audit / lifecycle hooks
    dry_run: bool = False  # True → the HA executor must log but not call the service


def reconcile(
    intents: dict[str, Intent],
    snapshot: Snapshot,
    dry_run: bool = False,
) -> list[ServiceCallAction]:
    """Translate winning intents into a flat list of HA service calls.

    Args:
        intents:  entity_id → Intent from arbitrate().
        snapshot: Current entity states (used for no-op suppression).

    Returns:
        Ordered list of ServiceCallAction objects, one per service call
        needed to move each entity to its desired state. Empty when every
        entity is already in sync. When *dry_run* is True every action has
        ``dry_run=True``; the HA executor should log the intent without
        calling ``hass.services.async_call()``.
    """
    actions: list[ServiceCallAction] = []

    for entity_id, intent in intents.items():
        entity = snapshot.get(entity_id)
        domain = entity_id.split(".")[0]
        try:
            pairs = _reconcile_entity(domain, intent, entity)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.error("harules: cannot reconcile %s (skipped this cycle): %s", entity_id, exc)
            continue

        for service, data in pairs:
            actions.append(ServiceCallAction(service=service, data=data, intent=intent, dry_run=dry_run))

    return actions


def _reconcile_entity(domain: str, intent: Intent, entity: Any) -> list[tuple[str, dict[str, Any]]]:
    """Service calls that move one entity to its intent (adapter dispatch)."""
    match domain:
        case "light":
            return reconcile_light(intent, entity)
        case "switch":
            return reconcile_switch(intent, entity)
        case "cover":
            return reconcile_cover(intent, entity)
        case "climate":
            return reconcile_climate(intent, entity)
        case "fan":
            return reconcile_fan(intent, entity)
        case "lock":
            return reconcile_lock(intent, entity)
        case "valve":
            return reconcile_valve(intent, entity)
        case "humidifier":
            return reconcile_humidifier(intent, entity)
        case "media_player":
            return reconcile_media_player(intent, entity)
        case "alarm_control_panel":
            return reconcile_alarm_control_panel(intent, entity)
        case "input_boolean":
            return reconcile_input_boolean(intent, entity)
        case "input_select" | "select":
            return reconcile_select(intent, entity, domain)
        case "input_number" | "number":
            return reconcile_number(intent, entity, domain)
        case _:
            return []
