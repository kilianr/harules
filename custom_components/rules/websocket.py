"""WebSocket API for the HArules integration (13 commands, admin only).

Overview — request/response shapes are documented in docs/websocket-api.md:

    rules/list_rules          rules with status, plus active overrides
    rules/list_entity_states  diagnostic record of every managed entity
    rules/entity_detail       everything the entity detail page needs
    rules/entity_status       compact status for HA's entity dialog
    rules/cancel_override     end an entity's manual override
    rules/extend_override     push back an override's expiry
    rules/disable_rule        enable / disable a rule (persisted)
    rules/get_rule            one rule as YAML text and as an object
    rules/save_rule           validate and write a rule, then reload
    rules/validate_rule       the save checks without writing
    rules/delete_rule         remove a rule from its file, then reload
    rules/editor_schema       settable properties per domain (properties.py)

After every evaluation cycle the engine fires ``harules_state_changed``; the
panel and the entity-dialog status line subscribe to it and re-fetch.

Handlers are plain coroutines (``_handle_*``) and are tested directly;
``async_setup`` registers them, called from ``async_setup_entry``.
"""
from __future__ import annotations

import datetime
import logging
import math
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant

if TYPE_CHECKING:
    from homeassistant.components.websocket_api import ActiveConnection


import yaml

from .config import load_yaml
from .const import DOMAIN
from .engine import set_rule_enabled

_LOGGER = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def get_engine(hass: HomeAssistant) -> Any:
    """The running engine: ``runtime_data`` of the loaded config entry, or None."""
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    return entries[0].runtime_data if entries else None


def async_setup(hass: HomeAssistant) -> None:
    """Register all HArules WebSocket commands with the HA WebSocket API."""
    import probatio as vol  # noqa: PLC0415
    from homeassistant.components import websocket_api  # noqa: PLC0415

    for cmd, handler in [
        ("rules/list_rules",         _handle_list_rules),
        ("rules/list_entity_states", _handle_list_entity_states),
        ("rules/cancel_override",    _handle_cancel_override),
        ("rules/disable_rule",       _handle_disable_rule),
        ("rules/get_rule",           _handle_get_rule),
        ("rules/save_rule",          _handle_save_rule),
        ("rules/validate_rule",      _handle_validate_rule),
        ("rules/editor_schema",      _handle_editor_schema),
        ("rules/delete_rule",        _handle_delete_rule),
        ("rules/entity_detail",      _handle_entity_detail),
        ("rules/entity_status",      _handle_entity_status),
        ("rules/extend_override",    _handle_extend_override),
    ]:
        schema = websocket_api.BASE_COMMAND_MESSAGE_SCHEMA.extend(
            {vol.Required("type"): cmd},
            extra=vol.ALLOW_EXTRA,
        )
        # The HArules panel is admin-only; so is its API (it edits files and
        # overrides devices).
        websocket_api.async_register_command(
            hass, cmd,
            websocket_api.require_admin(websocket_api.async_response(handler)),
            schema,
        )


# ---------------------------------------------------------------------------
# Handler implementations (pure logic — tested directly)
# ---------------------------------------------------------------------------

async def _handle_list_rules(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Return all configured rules with active status and target entity list, plus current phantom overrides."""
    engine = get_engine(hass)
    if engine is None:
        connection.send_error(msg["id"], "not_found", "HArules engine is not running")
        return

    active_ids: set[str] = engine._prev_active_rule_ids  # noqa: SLF001
    rule_status_since: dict[str, float] = engine._rule_status_since  # noqa: SLF001
    now_mono = time.monotonic()
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    rules_data = []

    for rule in sorted(engine._rules, key=lambda r: r.priority):  # noqa: SLF001
        target_entities = sorted(rule.explicit_target_entity_ids())
        since_mono = rule_status_since.get(rule.id)
        if since_mono is not None:
            status_since = (now_utc + datetime.timedelta(seconds=since_mono - now_mono)).isoformat()
        else:
            status_since = None
        rules_data.append({
            "id": rule.id,
            "name": rule.name,
            "priority": _priority_json(rule.priority),
            "enabled": rule.enabled,
            "is_safety": rule.is_safety,
            "is_infinity": rule.is_infinity,
            "active": rule.id in active_ids,
            "status_since": status_since,
            "target_count": len(target_entities),
            "target_entities": target_entities,
            "desired_by_entity": _desired_by_entity(rule),
            "has_condition": getattr(rule, "condition", None) is not None,
            "conflict": getattr(engine, "_rule_conflicts", {}).get(rule.id),
            "editable": _is_editable(engine, rule),
            "source_file": str(rule.source_file) if rule.source_file else None,
            "template_id": getattr(rule, "template_id", None),
            "template_item": getattr(rule, "template_item", None),
        })

    # Rule templates: the panel lists these, with
    # their instances (the entries above with this template_id) on demand.
    templates_data = []
    for tpl in _file_rules(engine):
        if getattr(tpl, "for_each", None) is None:
            continue
        instances = [r for r in rules_data if r["template_id"] == tpl.id]
        templates_data.append({
            "id": tpl.id,
            "name": tpl.name,
            "priority": _priority_json(tpl.priority),
            "is_safety": tpl.is_safety,
            "is_infinity": tpl.is_infinity,
            # Switched as a whole from the panel: on while any instance is on.
            "enabled": any(r["enabled"] for r in instances) if instances else tpl.enabled,
            "for_each": tpl.for_each.kind,
            "instance_ids": [r["id"] for r in instances],
            "active_count": sum(1 for r in instances if r["active"]),
            "target_count": sum(r["target_count"] for r in instances),
            "conflict": getattr(engine, "_rule_conflicts", {}).get(tpl.id),
            "editable": _is_editable(engine, tpl),
            "source_file": str(tpl.source_file) if tpl.source_file else None,
        })

    # Include active phantom overrides so the Rules tab can show them.
    phantoms_data = []
    for entity_id, phantom in engine._phantoms.items():  # noqa: SLF001
        expires_in = (
            max(0.0, phantom.expires_at - now_mono) if phantom.expires_at is not None else None
        )
        phantoms_data.append({
            "entity_id": entity_id,
            "overridden_rule_id": phantom.overridden_rule_id,
            "created_at": _mono_to_iso(phantom.created_at, now_mono, now_utc),
            "expires_at": _mono_to_iso(phantom.expires_at, now_mono, now_utc),
            "expires_in_secs": expires_in,
        })

    connection.send_result(msg["id"], {
        "rules": rules_data,
        "templates": templates_data,
        "phantoms": phantoms_data,
        # Rules not loaded because their id is already used in another file.
        "conflicts": list(getattr(engine, "_dropped_rules", [])),
        "rules_dir": str(engine._rules_dir),  # noqa: SLF001
    })


async def _handle_list_entity_states(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Return the latest DiagnosticRecord for every managed entity."""
    engine = get_engine(hass)
    if engine is None:
        connection.send_error(msg["id"], "not_found", "HArules engine is not running")
        return

    records = engine._last_diagnostic_records  # noqa: SLF001
    entity_status_since = engine._entity_status_since  # noqa: SLF001
    entity_winner_since = engine._entity_winner_since  # noqa: SLF001
    entities_data = []
    now_mono = time.monotonic()
    now_utc = datetime.datetime.now(datetime.timezone.utc)

    for r in records:
        entities_data.append(_record_to_dict(hass, r, entity_status_since, entity_winner_since, now_mono, now_utc))

    connection.send_result(msg["id"], {"entities": entities_data})


def _mono_to_iso(mono: float | None, now_mono: float, now_utc: datetime.datetime) -> str | None:
    if mono is None:
        return None
    return (now_utc + datetime.timedelta(seconds=mono - now_mono)).isoformat()


def _record_to_dict(
    hass: HomeAssistant,
    r: Any,
    entity_status_since: dict[str, float],
    entity_winner_since: dict[str, float],
    now_mono: float,
    now_utc: datetime.datetime,
) -> dict[str, Any]:
    """Serialise one DiagnosticRecord (plus live HA state) for the panel."""
    state = hass.states.get(r.entity_id)
    if state is not None:
        friendly_name = state.attributes.get("friendly_name") or r.entity_id
        # Only a user/integration-assigned icon; the frontend renders the
        # default HA icon itself via <state-badge>/<ha-state-icon>.
        icon = state.attributes.get("icon") or None
        entity_state = state.state
        lc = state.last_changed
        last_changed = lc.isoformat() if hasattr(lc, "isoformat") else (str(lc) if lc else None)
    else:
        friendly_name = r.entity_id
        icon = None
        entity_state = None
        last_changed = None

    expires_in = (
        max(0.0, r.phantom_expires_at - now_mono)
        if r.phantom_expires_at is not None
        else None
    )

    return {
        "entity_id": r.entity_id,
        "friendly_name": friendly_name,
        "icon": icon,
        "entity_state": entity_state,
        "last_changed": last_changed,
        "status_since": _mono_to_iso(entity_status_since.get(r.entity_id), now_mono, now_utc),
        "winner_since": _mono_to_iso(entity_winner_since.get(r.entity_id), now_mono, now_utc),
        "status": r.status,
        "winner_rule": r.winner.rule_id if r.winner else None,
        "winner_priority": _priority_json(r.winner.priority) if r.winner else None,
        "is_phantom_winner": r.is_phantom_winner,
        "also_active": [
            {"rule_id": x.rule_id, "priority": _priority_json(x.priority)}
            for x in r.also_active
        ],
        "phantom_overrides": [
            {"rule_id": x.rule_id, "priority": _priority_json(x.priority)}
            for x in r.phantom_overrides
        ],
        "override_status": r.override_status,
        "phantom_expires_at": _mono_to_iso(r.phantom_expires_at, now_mono, now_utc),
        "phantom_expires_in_secs": expires_in,
        "desired": r.desired,
        "actual": r.actual,
    }


def _desired_by_entity(rule: Any) -> dict[str, dict[str, Any]]:
    """Map entity_id → {property: value} for a rule's (expanded) entity targets."""
    from .models import EntityTarget  # noqa: PLC0415
    from .override import WRITE_ONLY_PROPERTIES  # noqa: PLC0415

    out: dict[str, dict[str, Any]] = {}
    desired = getattr(rule, "desired", None)
    if not isinstance(desired, list):
        return out
    for target in desired:
        if isinstance(target, EntityTarget):
            out.setdefault(target.entity_id, {}).update({
                k: ("***" if k in WRITE_ONLY_PROPERTIES else v.value)
                for k, v in target.properties.items()
            })
    return out


def _priority_json(priority: float) -> Any:
    if math.isinf(priority) and priority > 0:
        return "infinity"
    return priority


async def _handle_entity_detail(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Return all data for the per-entity detail page.

    Parameters in msg
    -----------------
    entity_id : str
    """
    engine = get_engine(hass)
    if engine is None:
        connection.send_error(msg["id"], "not_found", "HArules engine is not running")
        return

    entity_id = msg.get("entity_id")
    if not entity_id:
        connection.send_error(msg["id"], "invalid_format", "entity_id is required")
        return

    now_mono = time.monotonic()
    now_utc = datetime.datetime.now(datetime.timezone.utc)

    record = next(
        (r for r in engine._last_diagnostic_records if r.entity_id == entity_id),  # noqa: SLF001
        None,
    )
    winner_id = record.winner.rule_id if record is not None and record.winner else None
    active_ids: set[str] = engine._prev_active_rule_ids  # noqa: SLF001

    rules_data = []
    for rule in sorted(engine._rules, key=lambda r: r.priority):  # noqa: SLF001
        if entity_id not in rule.explicit_target_entity_ids():
            continue
        desired = _desired_by_entity(rule).get(entity_id, {})
        rules_data.append({
            "id": rule.id,
            "name": rule.name,
            "priority": _priority_json(rule.priority),
            "enabled": rule.enabled,
            "is_safety": rule.is_safety,
            "is_infinity": rule.is_infinity,
            "active": rule.id in active_ids,
            "is_winner": rule.id == winner_id,
            "has_condition": rule.condition is not None,
            "status_since": _mono_to_iso(
                engine._rule_status_since.get(rule.id), now_mono, now_utc  # noqa: SLF001
            ),
            "desired": desired,
            "parent": _parent_ref(engine, rule),
        })

    if record is None and not rules_data:
        connection.send_error(msg["id"], "not_found", f"entity '{entity_id}' is not managed by HArules")
        return

    phantom = engine._phantoms.get(entity_id)  # noqa: SLF001
    phantom_data = None
    if phantom is not None:
        phantom_data = {
            "overridden_rule_id": phantom.overridden_rule_id,
            "properties": {k: v.value for k, v in phantom.properties.items()},
            "created_at": _mono_to_iso(phantom.created_at, now_mono, now_utc),
            "expires_at": _mono_to_iso(phantom.expires_at, now_mono, now_utc),
            "expires_in_secs": (
                max(0.0, phantom.expires_at - now_mono) if phantom.expires_at is not None else None
            ),
            "confirmed": phantom.confirmed,
        }

    state = hass.states.get(entity_id)
    connection.send_result(msg["id"], {
        "entity_id": entity_id,
        "friendly_name": (state.attributes.get("friendly_name") if state is not None else None) or entity_id,
        "entity_state": state.state if state is not None else None,
        "record": (
            _record_to_dict(
                hass, record,
                engine._entity_status_since, engine._entity_winner_since,  # noqa: SLF001
                now_mono, now_utc,
            )
            if record is not None else None
        ),
        "rules": rules_data,
        "phantom": phantom_data,
        "history": engine._history.get(entity_id, now_utc),  # noqa: SLF001
    })


async def _handle_entity_status(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Compact status of one entity for the line in HA's entity dialog.

    Result: ``{"enabled": false}`` when the setting ``more_info_status`` is off;
    ``{"enabled": true, "managed": false}`` for entities HArules doesn't
    control; otherwise ``managed: true`` with ``status``, ``winner`` (the
    controlling user rule, or null) and ``override`` (active manual override
    with the overridden rule and its expiry, or null).
    """
    engine = get_engine(hass)
    if engine is None:
        connection.send_error(msg["id"], "not_found", "HArules engine is not running")
        return
    entity_id = msg.get("entity_id")
    if not entity_id:
        connection.send_error(msg["id"], "invalid_format", "entity_id is required")
        return
    if not getattr(engine, "more_info_status", True):
        connection.send_result(msg["id"], {"enabled": False})
        return

    record = next(
        (r for r in engine._last_diagnostic_records if r.entity_id == entity_id),  # noqa: SLF001
        None,
    )
    if record is None:
        connection.send_result(msg["id"], {"enabled": True, "managed": False})
        return

    rules_by_id = {r.id: r for r in engine._rules}  # noqa: SLF001

    def rule_ref(rule_id: str | None) -> dict[str, Any] | None:
        rule = rules_by_id.get(rule_id) if rule_id else None
        return _parent_ref(engine, rule) if rule is not None else None

    now_mono = time.monotonic()
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    phantom = engine._phantoms.get(entity_id)  # noqa: SLF001
    override = None
    if phantom is not None:
        override = {
            "rule": rule_ref(phantom.overridden_rule_id),
            "expires_at": _mono_to_iso(phantom.expires_at, now_mono, now_utc),
            "confirmed": phantom.confirmed,
        }
    winner = None
    if record.winner is not None and not record.is_phantom_winner:
        winner = rule_ref(record.winner.rule_id)

    connection.send_result(msg["id"], {
        "enabled": True,
        "managed": True,
        "status": record.status,
        "winner": winner,
        "override": override,
    })


# Upper bound for a single extension — guards against typos like 10000 h.
_MAX_EXTEND_SECS = 30 * 24 * 3600


async def _handle_extend_override(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Extend the expiry of an entity's active timed override.

    Parameters in msg
    -----------------
    entity_id : str
    seconds : float
        Added to the current expiry (or to now, if already expired).
    """
    engine = get_engine(hass)
    if engine is None:
        connection.send_error(msg["id"], "not_found", "HArules engine is not running")
        return

    entity_id = msg.get("entity_id")
    if not entity_id:
        connection.send_error(msg["id"], "invalid_format", "entity_id is required")
        return

    try:
        seconds = float(msg["seconds"])
    except (KeyError, TypeError, ValueError):
        connection.send_error(msg["id"], "invalid_format", "seconds must be a number")
        return
    if not (0 < seconds <= _MAX_EXTEND_SECS):  # also rejects NaN
        connection.send_error(
            msg["id"], "invalid_format", f"seconds must be > 0 and <= {_MAX_EXTEND_SECS}"
        )
        return

    phantom = engine._phantoms.get(entity_id)  # noqa: SLF001
    if phantom is None:
        connection.send_error(msg["id"], "not_found", f"no active override for '{entity_id}'")
        return
    if phantom.expires_at is None:
        connection.send_error(
            msg["id"], "invalid_format", "override is permanent — nothing to extend"
        )
        return

    import dataclasses  # noqa: PLC0415

    now_mono = time.monotonic()
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    new_expires = max(phantom.expires_at, now_mono) + seconds
    engine._phantoms[entity_id] = dataclasses.replace(phantom, expires_at=new_expires)  # noqa: SLF001
    expires_iso = _mono_to_iso(new_expires, now_mono, now_utc)
    engine._history.record(  # noqa: SLF001
        entity_id, "override_extended", added_secs=seconds, expires_at=expires_iso
    )
    # The cycle persists the phantom and reschedules the expiry timer.
    hass.async_create_task(engine._run_cycle())  # noqa: SLF001

    connection.send_result(msg["id"], {
        "success": True,
        "entity_id": entity_id,
        "expires_at": expires_iso,
        "expires_in_secs": new_expires - now_mono,
    })


async def _handle_cancel_override(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Remove the phantom for one entity, restoring rule control."""
    engine = get_engine(hass)
    if engine is None:
        connection.send_error(msg["id"], "not_found", "HArules engine is not running")
        return

    entity_id = msg.get("entity_id")
    if not entity_id:
        connection.send_error(msg["id"], "invalid_format", "entity_id is required")
        return

    removed = entity_id in engine._phantoms  # noqa: SLF001
    _LOGGER.debug("harules: cancel_override — entity_id=%s removed=%s", entity_id, removed)
    engine._phantoms.pop(entity_id, None)  # noqa: SLF001

    if removed:
        engine._history.record(entity_id, "override_cleared")  # noqa: SLF001
        hass.async_create_task(engine._run_cycle())  # noqa: SLF001

    connection.send_result(msg["id"], {"success": True, "removed": removed})


async def _handle_disable_rule(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Enable or disable a rule; persisted across restarts and reloads.

    Parameters in msg
    -----------------
    rule_id : str
    enabled : bool
    """
    engine = get_engine(hass)
    if engine is None:
        connection.send_error(msg["id"], "not_found", "HArules engine is not running")
        return

    rule_id = msg.get("rule_id")
    if not rule_id:
        connection.send_error(msg["id"], "invalid_format", "rule_id is required")
        return

    enabled = msg.get("enabled")
    if not isinstance(enabled, bool):
        connection.send_error(msg["id"], "invalid_format", "enabled must be true or false")
        return

    conflict = getattr(engine, "_rule_conflicts", {}).get(rule_id)
    if enabled and conflict:
        connection.send_error(msg["id"], "invalid_format", f"resolve the conflict first: {conflict}")
        return

    # A template id switches all its instances, also later ones.
    if not set_rule_enabled(engine, rule_id, enabled):
        connection.send_error(msg["id"], "not_found", f"rule '{rule_id}' not found")
        return

    hass.async_create_task(engine._save_disabled_rules())  # noqa: SLF001
    hass.async_create_task(engine._run_cycle())  # noqa: SLF001
    connection.send_result(msg["id"], {"success": True, "rule_id": rule_id, "enabled": enabled})


async def _handle_get_rule(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Return the raw YAML text of one rule for the editor.

    Parameters in msg
    -----------------
    rule_id : str
    """
    engine = get_engine(hass)
    if engine is None:
        connection.send_error(msg["id"], "not_found", "HArules engine is not running")
        return

    rule_id = msg.get("rule_id")
    if not rule_id:
        connection.send_error(msg["id"], "invalid_format", "rule_id is required")
        return

    rule = _stored_rule(engine, rule_id)
    if rule is None:
        connection.send_error(msg["id"], "not_found", f"rule '{rule_id}' not found")
        return
    rule_id = rule.id  # an instance opens its template

    if rule.source_file is None:
        connection.send_error(msg["id"], "not_found", f"rule '{rule_id}' has no source file")
        return

    try:
        text = await hass.async_add_executor_job(rule.source_file.read_text, "utf-8")
        raw_file = load_yaml(text) or {}
    except Exception as exc:  # noqa: BLE001
        _LOGGER.exception("harules: get_rule failed reading %s: %s", rule.source_file, exc)
        connection.send_error(msg["id"], "unknown_error", f"{type(exc).__name__}: {exc}")
        return

    rule_dict = next(
        (r for r in raw_file.get("rules", []) if isinstance(r, dict) and r.get("id") == rule_id),
        None,
    )
    if rule_dict is None:
        connection.send_error(msg["id"], "not_found", f"rule '{rule_id}' not found in {rule.source_file}")
        return

    connection.send_result(msg["id"], {
        "rule_id": rule_id,
        "yaml_content": yaml.dump(rule_dict, sort_keys=False, allow_unicode=True),
        "rule": _to_wire(rule_dict),
        "source_file": str(rule.source_file),
        "editable": _is_editable(engine, rule),
    })


class _SaveError(Exception):
    """A rule cannot be saved; ``code`` is the WebSocket error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _to_wire(value: Any) -> Any:
    """Make parsed YAML JSON-safe for the editor (``.inf`` priority, dates)."""
    if isinstance(value, dict):
        return {k: _to_wire(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_wire(v) for v in value]
    if isinstance(value, float) and math.isinf(value):
        return ".inf" if value > 0 else "-.inf"
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    return value


def _from_wire(rule: dict[str, Any]) -> dict[str, Any]:
    """Undo ``_to_wire`` for the fields where it matters (the priority)."""
    out = dict(rule)
    if isinstance(out.get("priority"), str) and out["priority"].strip().lower() in (
        ".inf", "inf", "+inf", "infinity",
    ):
        out["priority"] = float("inf")
    return out


def _rule_dict_from_msg(msg: dict[str, Any]) -> dict[str, Any]:
    """The edited rule: ``rule`` (object, visual editor) or ``yaml_content`` (text)."""
    if msg.get("rule") is not None:
        if not isinstance(msg["rule"], dict):
            raise _SaveError("invalid_format", "rule must be an object")
        return _from_wire(msg["rule"])
    yaml_content = msg.get("yaml_content")
    if not yaml_content:
        raise _SaveError("invalid_format", "rule or yaml_content is required")
    try:
        rule_dict = load_yaml(yaml_content)
    except yaml.YAMLError as exc:
        raise _SaveError("invalid_format", f"invalid YAML: {exc}") from exc
    if not isinstance(rule_dict, dict):
        raise _SaveError("invalid_format", "yaml_content must be a YAML mapping")
    return rule_dict


def _file_rules(engine: Any) -> list[Any]:
    """Rules as written in the files (templates instead of their instances)."""
    raw = getattr(engine, "_raw_rules", None)
    return raw if isinstance(raw, list) else list(engine._rules)  # noqa: SLF001


def _stored_rule(engine: Any, rule_id: str) -> Any:
    """The rule as stored in a file: itself, or the template of an instance."""
    by_id = {r.id: r for r in _file_rules(engine)}
    if rule_id in by_id:
        return by_id[rule_id]
    inst = next((r for r in engine._rules if r.id == rule_id), None)  # noqa: SLF001
    if inst is not None and getattr(inst, "template_id", None):
        return by_id.get(inst.template_id)
    return inst


def _all_rule_ids(engine: Any) -> set[str]:
    return {r.id for r in _file_rules(engine)} | {r.id for r in engine._rules}  # noqa: SLF001


def _parent_ref(engine: Any, rule: Any) -> dict[str, Any]:
    """UI reference to a rule — the template for an instance (with its item)."""
    tid = getattr(rule, "template_id", None)
    if tid:
        tpl = _stored_rule(engine, tid)
        name = tpl.name if tpl is not None else tid
        item = getattr(rule, "template_item", None) or ""
        return {"id": tid, "name": name, "instance_id": rule.id, "item": item,
                "priority": _priority_json(rule.priority)}
    return {"id": rule.id, "name": rule.name, "instance_id": None, "item": None,
            "priority": _priority_json(rule.priority)}


def _ui_rules_path(engine: Any) -> Path:
    """The rule file the editor manages (UI_RULES_FILE in the rules directory)."""
    from .const import UI_RULES_FILE  # noqa: PLC0415
    return Path(engine._rules_dir) / UI_RULES_FILE  # noqa: SLF001


def _is_editable(engine: Any, rule: Any) -> bool:
    """Like HA's automations: only rules stored in the UI-managed file are editable."""
    if rule.source_file is None:
        return False
    try:
        return Path(rule.source_file).resolve() == _ui_rules_path(engine).resolve()
    except OSError:
        return False


def _read_only_message(engine: Any, rule: Any) -> str:
    from .const import UI_RULES_FILE  # noqa: PLC0415
    return (
        f"rule '{rule.id}' is stored in {Path(rule.source_file).name}, which the editor doesn't "
        f"manage — only rules in {UI_RULES_FILE} can be edited or deleted in the UI. "
        "Duplicate it, or edit the file directly."
    )


async def _prepare_save(hass: HomeAssistant, engine: Any, msg: dict[str, Any]) -> tuple[str, Path, dict[str, Any]]:
    """Run every save check; return (rule_id, file path, complete new file data).

    Shared by ``save_rule`` (which then writes) and ``validate_rule`` (which
    only reports), so the editor's live check is exactly the save check.
    """
    rule_dict = _rule_dict_from_msg(msg)

    from .config import ConfigError, _parse_rule, parse_rule_file_data  # noqa: PLC0415
    try:
        validated = _parse_rule(rule_dict, "<editor>")
    except ConfigError as exc:
        raise _SaveError("invalid_format", str(exc)) from exc

    rule_id = validated.id
    all_ids = _all_rule_ids(engine)
    original_id = msg.get("original_rule_id")

    if original_id:
        existing_rule = _stored_rule(engine, original_id)  # instance → its template
        if existing_rule is None or existing_rule.source_file is None:
            raise _SaveError(
                "not_found",
                f"rule '{original_id}' no longer exists — it may have been renamed or deleted",
            )
        if not _is_editable(engine, existing_rule):
            raise _SaveError("read_only", _read_only_message(engine, existing_rule))
        replace_id = existing_rule.id
        if rule_id != replace_id and rule_id in all_ids:
            raise _SaveError("invalid_format", f"another rule already uses id '{rule_id}'")
        source_path = existing_rule.source_file
    else:
        # New rule — always into the UI-managed file (like HA's automations.yaml).
        if rule_id in all_ids:
            raise _SaveError(
                "invalid_format",
                f"a rule with id '{rule_id}' already exists — choose a different id",
            )
        source_path = _ui_rules_path(engine)
        replace_id = None

    # Priority must be unique across *all* loaded rules (the loader only checks
    # within a single file).
    if not validated.is_infinity:
        for other in _file_rules(engine):
            if other.id in (replace_id, rule_id) or other.is_infinity:
                continue
            if other.priority == validated.priority:
                raise _SaveError(
                    "invalid_format",
                    f"priority {validated.priority:g} is already used by rule "
                    f"'{other.id}' ({other.name})",
                )

    from .const import SCHEMA_VERSION  # noqa: PLC0415
    file_exists = await hass.async_add_executor_job(source_path.exists)
    if file_exists:
        try:
            text = await hass.async_add_executor_job(source_path.read_text, "utf-8")
            raw_file = load_yaml(text) or {}
        except Exception as exc:  # noqa: BLE001
            _LOGGER.exception("harules: save_rule failed reading %s: %s", source_path, exc)
            raise _SaveError("unknown_error", f"{type(exc).__name__}: {exc}") from exc
    else:
        raw_file = {"version": SCHEMA_VERSION, "rules": []}

    rules_list: list[Any] = list(raw_file.get("rules") or [])
    replaced = False
    if replace_id is not None:
        for i, entry in enumerate(rules_list):
            if isinstance(entry, dict) and entry.get("id") == replace_id:
                rules_list[i] = rule_dict
                replaced = True
                break
    if not replaced:
        rules_list.append(rule_dict)
    raw_file["rules"] = rules_list

    try:
        parse_rule_file_data(raw_file, source_path)
    except ConfigError as exc:
        raise _SaveError("invalid_format", str(exc)) from exc

    # Hooks are HA action sequences — validate them with HA's own schema so
    # the editor reports the same errors HA reports for automations.
    from .hook_runner import async_validate_rule_hooks  # noqa: PLC0415
    hook_errors = await async_validate_rule_hooks(hass, validated)
    if hook_errors:
        raise _SaveError("invalid_format", "invalid hook — " + "; ".join(hook_errors))

    # Conditions Home Assistant evaluates (sun, template, …): HA's own validation.
    from .ha_conditions import async_validate_rule_conditions  # noqa: PLC0415
    condition_errors = await async_validate_rule_conditions(hass, validated)
    if condition_errors:
        raise _SaveError("invalid_format", "invalid condition — " + "; ".join(condition_errors))

    return rule_id, source_path, raw_file


async def _handle_save_rule(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Write an updated (or new) rule to its YAML file, then reload the engine.

    Parameters in msg
    -----------------
    rule : dict | None
        The rule as an object (visual editor).  ``priority`` may be ``".inf"``.
    yaml_content : str | None
        YAML text of the rule mapping (not the full file) — used when ``rule``
        is not given.
    original_rule_id : str | None
        ID of the rule being edited (it must be stored in the UI-managed
        rules.yaml).  Lets the editor rename a rule without creating a
        duplicate.  Omit for new rules — they always go into rules.yaml.

    The complete resulting file is validated with the same code the loader uses
    *before* it is written, and the rule's id and priority are checked against
    all other loaded rules.  A save therefore cannot produce a file the loader
    would reject — which would silently drop every rule in that file.
    The reload is awaited so the client sees fresh data once the result arrives.
    """
    engine = get_engine(hass)
    if engine is None:
        connection.send_error(msg["id"], "not_found", "HArules engine is not running")
        return

    try:
        rule_id, source_path, raw_file = await _prepare_save(hass, engine, msg)
    except _SaveError as exc:
        connection.send_error(msg["id"], exc.code, str(exc))
        return

    content = yaml.dump(raw_file, sort_keys=False, allow_unicode=True)

    def _write_file() -> None:
        source_path.parent.mkdir(parents=True, exist_ok=True)
        source_path.write_text(content, encoding="utf-8")

    try:
        await hass.async_add_executor_job(_write_file)
    except OSError as exc:
        connection.send_error(msg["id"], "unknown_error", f"cannot write file: {exc}")
        return

    await _reload_after_edit(engine)
    connection.send_result(msg["id"], {"success": True, "rule_id": rule_id, "source_file": str(source_path)})


async def _handle_validate_rule(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Run all ``save_rule`` checks without writing anything.

    Same parameters as ``rules/save_rule``.  Result: ``{"valid": true,
    "rule_id": …}`` or ``{"valid": false, "error": "…"}`` — an invalid rule is
    a normal result, not a WebSocket error.
    """
    engine = get_engine(hass)
    if engine is None:
        connection.send_error(msg["id"], "not_found", "HArules engine is not running")
        return
    try:
        rule_id, _path, _raw = await _prepare_save(hass, engine, msg)
    except _SaveError as exc:
        connection.send_result(msg["id"], {"valid": False, "error": str(exc)})
        return
    connection.send_result(msg["id"], {"valid": True, "rule_id": rule_id})


async def _handle_editor_schema(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Static data for the visual editor: settable properties per domain."""
    engine = get_engine(hass)
    from .properties import DOMAIN_PROPERTIES  # noqa: PLC0415
    connection.send_result(msg["id"], {
        "domains": DOMAIN_PROPERTIES,
        "rules_dir": str(engine._rules_dir) if engine is not None else "",  # noqa: SLF001
    })


async def _reload_after_edit(engine: Any) -> None:
    """Reload rules after the editor changed a file; never raises."""
    try:
        await engine._handle_reload(None)  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001
        _LOGGER.exception("harules: reload after rule edit failed: %s", exc)


async def _handle_delete_rule(hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]) -> None:
    """Remove a rule from its YAML file, then reload the engine.

    Parameters in msg
    -----------------
    rule_id : str
    """
    engine = get_engine(hass)
    if engine is None:
        connection.send_error(msg["id"], "not_found", "HArules engine is not running")
        return

    rule_id = msg.get("rule_id")
    if not rule_id:
        connection.send_error(msg["id"], "invalid_format", "rule_id is required")
        return

    rule = _stored_rule(engine, rule_id)
    if rule is None:
        connection.send_error(msg["id"], "not_found", f"rule '{rule_id}' not found")
        return
    rule_id = rule.id  # deleting an instance deletes its template (all rooms)

    if rule.source_file is None:
        connection.send_error(msg["id"], "not_found", f"rule '{rule_id}' has no source file")
        return
    if not _is_editable(engine, rule):
        connection.send_error(msg["id"], "read_only", _read_only_message(engine, rule))
        return

    try:
        text = await hass.async_add_executor_job(rule.source_file.read_text, "utf-8")
        raw_file = load_yaml(text) or {}
    except Exception as exc:  # noqa: BLE001
        _LOGGER.exception("harules: delete_rule failed reading %s: %s", rule.source_file, exc)
        connection.send_error(msg["id"], "unknown_error", f"{type(exc).__name__}: {exc}")
        return

    rules_before: list[Any] = raw_file.get("rules") or []
    rules_after = [r for r in rules_before if not (isinstance(r, dict) and r.get("id") == rule_id)]

    if len(rules_after) == len(rules_before):
        connection.send_error(msg["id"], "not_found", f"rule '{rule_id}' not found in {rule.source_file}")
        return

    raw_file["rules"] = rules_after
    content = yaml.dump(raw_file, sort_keys=False, allow_unicode=True)

    try:
        await hass.async_add_executor_job(rule.source_file.write_text, content, "utf-8")
    except OSError as exc:
        connection.send_error(msg["id"], "unknown_error", f"cannot write file: {exc}")
        return

    await _reload_after_edit(engine)
    connection.send_result(msg["id"], {"success": True, "rule_id": rule_id})
