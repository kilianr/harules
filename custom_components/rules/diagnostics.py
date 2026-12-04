"""Diagnostics download for the HArules config entry (Settings → Devices & services).

Contains the effective settings, every rule file as written, the loaded rules
with their status and the winners and manual overrides per entity.  Desired
``code`` values (alarm panels, locks) are redacted.
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .config import load_yaml
from .override import phantom_to_dict

TO_REDACT = {"code"}


def _read_rule_files(rules_dir: Path) -> dict[str, Any]:
    """file name → parsed content (or the read error) of every rule file."""
    if not rules_dir.is_dir():
        return {}
    files: dict[str, Any] = {}
    for path in sorted(p for p in rules_dir.glob("*.yaml") if not p.name.startswith(".")):
        try:
            files[path.name] = load_yaml(path.read_text("utf-8"))
        except Exception as exc:  # noqa: BLE001 — a broken file is part of the report
            files[path.name] = {"error": f"{type(exc).__name__}: {exc}"}
    return files


def _priority(value: float) -> float | str:
    return ".inf" if math.isinf(value) else value


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return the diagnostics of the HArules entry."""
    engine = entry.runtime_data
    rules_dir: Path = engine._rules_dir  # noqa: SLF001
    active = engine._prev_active_rule_ids  # noqa: SLF001
    data = {
        "settings": {**entry.data, **entry.options},
        "dry_run": engine._dry_run,  # noqa: SLF001
        "rule_files": await hass.async_add_executor_job(_read_rule_files, rules_dir),
        "rules": [
            {
                "id": rule.id,
                "priority": _priority(rule.priority),
                "enabled": rule.enabled,
                "active": rule.id in active,
                "file": rule.source_file.name if rule.source_file else None,
                "template_id": rule.template_id,
            }
            for rule in engine._rules  # noqa: SLF001
        ],
        "problems": {
            "rule_conflicts": engine._rule_conflicts,  # noqa: SLF001
            "dropped_rules": engine._dropped_rules,  # noqa: SLF001
            "invalid_hooks": engine._hook_errors,  # noqa: SLF001
        },
        "winners": engine._prev_winners or {},  # noqa: SLF001
        "overrides": [phantom_to_dict(p) for p in engine._phantoms.values()],  # noqa: SLF001
        "tracked_entity_count": len(engine._tracked_entities),  # noqa: SLF001
    }
    return async_redact_data(data, TO_REDACT)
