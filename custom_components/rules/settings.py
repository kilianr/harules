"""Integration settings: YAML ↔ config entry (pure helpers).

Settings (``rules_dir``, ``dry_run``, ``assume_override_on_startup``,
``more_info_status``) live in
the config entry.  Effective value = entry.options, falling back to
entry.data, falling back to the default.

When ``rules:`` exists in configuration.yaml, YAML is authoritative: on HA
start (import flow) and on ``rules.reload`` the YAML values are written to
entry.data and the same keys are removed from entry.options, so a stale UI
option can never shadow them.  The entry's update listener then reloads the
integration — no HA restart needed.
"""
from __future__ import annotations

from typing import Any

SETTING_KEYS = ("rules_dir", "dry_run", "assume_override_on_startup", "more_info_status")


def default_rules_dir(config_dir: str) -> str:
    return f"{config_dir}/rules"


def yaml_to_settings(conf: dict[str, Any] | None, config_dir: str) -> dict[str, Any]:
    """Normalise a ``rules:`` YAML block into a complete settings dict."""
    conf = conf or {}
    return {
        "rules_dir": str(conf.get("rules_dir") or default_rules_dir(config_dir)),
        "dry_run": bool(conf.get("dry_run", False)),
        "assume_override_on_startup": bool(conf.get("assume_override_on_startup", False)),
        "more_info_status": bool(conf.get("more_info_status", True)),
    }


def entry_settings(data: dict[str, Any], options: dict[str, Any], config_dir: str) -> dict[str, Any]:
    """Effective settings of a config entry (options override data)."""
    def pick(key: str, default: Any) -> Any:
        if options.get(key) not in (None, ""):
            return options[key]
        if data.get(key) not in (None, ""):
            return data[key]
        return default

    return {
        "rules_dir": str(pick("rules_dir", default_rules_dir(config_dir))),
        "dry_run": bool(pick("dry_run", False)),
        "assume_override_on_startup": bool(pick("assume_override_on_startup", False)),
        "more_info_status": bool(pick("more_info_status", True)),
    }


def yaml_update(
    data: dict[str, Any], options: dict[str, Any], yaml_settings: dict[str, Any], config_dir: str,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """New (data, options) that make YAML authoritative, or None if unchanged."""
    new_options = {k: v for k, v in options.items() if k not in SETTING_KEYS}
    new_data = {**data, **yaml_settings}
    if new_options == options and new_data == data:
        return None
    return new_data, new_options
