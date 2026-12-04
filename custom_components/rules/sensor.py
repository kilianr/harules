"""Diagnostic sensor entities for HArules (HA integration layer).

Two entity types are created per engine run:

HARulesDiagnosticSensor
    One per target entity of the engine (``sensor.harules_<entity_id>``).
    Created/removed automatically when rules are reloaded.
    Exposes the full DiagnosticRecord produced each cycle: winning rule,
    competing rules, override status, desired vs actual state, and an overall
    status string ("ok" / "diverged" / "overridden" / "no_rule" / "unavailable").

HARulesEngineSensor
    One per integration instance (``sensor.harules_engine``).
    Reports engine health and aggregate cycle statistics.
"""
from __future__ import annotations

import datetime
import functools
import logging
import time
from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo

from .const import DOMAIN
from .records import DiagnosticRecord

_LOGGER = logging.getLogger(__name__)

# Sensors are pushed by the engine; HA never updates them itself.
PARALLEL_UPDATES = 0


def service_device(entry_id: str) -> DeviceInfo:
    """The one HArules service device all its sensors belong to."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry_id)},
        name="HArules",
        manufacturer="HArules",
        entry_type=DeviceEntryType.SERVICE,
    )


async def async_setup_entry(hass: HomeAssistant, entry: Any, async_add_entities: Any) -> None:
    """Set up HArules sensor entities (the engine is the entry's runtime_data)."""
    engine = entry.runtime_data
    device = service_device(entry.entry_id)
    factory = functools.partial(HARulesDiagnosticSensor, device_info=device)

    engine_sensor = HARulesEngineSensor(device_info=device)
    # Only target entities get diagnostics; condition entities have no record.
    diagnostic_sensors: dict[str, HARulesDiagnosticSensor] = {
        entity_id: factory(entity_id)
        for entity_id in sorted(engine._target_entities)  # noqa: SLF001
    }

    entities = [engine_sensor, *diagnostic_sensors.values()]
    async_add_entities(entities, update_before_add=False)

    engine.register_sensors(
        diagnostic_sensors, engine_sensor,
        add_entities=async_add_entities, sensor_factory=factory,
    )
    _LOGGER.debug(
        "harules: registered %d diagnostic sensors + engine sensor",
        len(diagnostic_sensors),
    )


# ---------------------------------------------------------------------------
# Sensor entity implementations
# ---------------------------------------------------------------------------

class HARulesDiagnosticSensor(SensorEntity):
    """Diagnostic sensor for one entity managed by the HArules engine."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_translation_key = "target"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, tracked_entity_id: str, device_info: DeviceInfo | None = None) -> None:
        self._tracked_entity_id = tracked_entity_id
        self._record: DiagnosticRecord | None = None
        # Name "<tracked entity id>" on the HArules device → "HArules <entity id>".
        self._attr_translation_placeholders = {"entity": tracked_entity_id}
        self._attr_device_info = device_info

    @property
    def unique_id(self) -> str:
        safe = self._tracked_entity_id.replace(".", "_")
        return f"harules_{safe}"

    @property
    def native_value(self) -> str | None:
        if self._record is None:
            return None
        return self._record.status

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self._record is None:
            return {}
        r = self._record
        return {
            "tracked_entity": r.entity_id,
            "winner_rule": r.winner.rule_id if r.winner else None,
            "winner_priority": r.winner.priority if r.winner else None,
            "is_phantom_winner": r.is_phantom_winner,
            "also_active": [
                {"rule_id": x.rule_id, "priority": x.priority}
                for x in r.also_active
            ],
            "phantom_overrides": [
                {"rule_id": x.rule_id, "priority": x.priority}
                for x in r.phantom_overrides
            ],
            "override_status": r.override_status,
            "override_expires_at": _mono_to_iso_seconds(r.phantom_expires_at),
            "desired": r.desired,
            "actual": r.actual,
        }

    def update_record(self, record: DiagnosticRecord) -> None:
        """Push a new DiagnosticRecord and notify HA of the state change."""
        self._record = record
        self.async_write_ha_state()


def _mono_to_iso_seconds(mono: float | None) -> str | None:
    """Monotonic timestamp → UTC ISO string, rounded to whole seconds.

    Rounding keeps the attribute stable across cycles, so HA does not record a
    new state row every cycle for an unchanged override.
    """
    if mono is None:
        return None
    utc = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
        seconds=mono - time.monotonic()
    )
    return utc.replace(microsecond=0).isoformat()


class HARulesEngineSensor(SensorEntity):
    """Engine-health sensor for the HArules integration."""

    _attr_should_poll = False
    _attr_unique_id = "harules_engine"
    _attr_has_entity_name = True
    _attr_translation_key = "engine"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, device_info: DeviceInfo | None = None) -> None:
        self._attr_device_info = device_info
        self._status: str = "starting"
        self._rule_count: int = 0
        self._active_count: int = 0
        self._phantom_count: int = 0
        self._dry_run: bool = False

    @property
    def native_value(self) -> str:
        return self._status

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "rule_count": self._rule_count,
            "active_rule_count": self._active_count,
            "phantom_count": self._phantom_count,
            "dry_run": self._dry_run,
        }

    def update(
        self,
        *,
        status: str,
        rule_count: int,
        active_count: int,
        phantom_count: int,
        dry_run: bool = False,
    ) -> None:
        """Push fresh engine stats (HA only records a change when a value changed).

        No per-cycle values here (e.g. a cycle timestamp): each would be a new
        recorder row on every cycle.
        """
        self._status = status
        self._rule_count = rule_count
        self._active_count = active_count
        self._phantom_count = phantom_count
        self._dry_run = dry_run
        self.async_write_ha_state()
