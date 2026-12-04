"""Config flow for HArules — UI-based setup and options.

Initial setup
-------------
User provides a ``rules_dir`` path.  The directory is created if it does not
already exist.  Only one instance of HArules may be installed at a time.

Options flow
------------
After setup, the user can change ``rules_dir``, ``dry_run``, and
``assume_override_on_startup`` and ``more_info_status`` via Settings → Integrations →
HArules → Options.
Saving options triggers an automatic reload of the integration.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant

import probatio as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import callback

from .const import DOMAIN
from .settings import entry_settings

_LOGGER = logging.getLogger(__name__)

DEFAULT_RULES_DIR = "/config/rules"

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required("rules_dir", default=DEFAULT_RULES_DIR): str,
    }
)


def _options_schema(current: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                "rules_dir",
                default=current.get("rules_dir", DEFAULT_RULES_DIR),
            ): str,
            vol.Required(
                "dry_run",
                default=current.get("dry_run", False),
            ): bool,
            vol.Required(
                "assume_override_on_startup",
                default=current.get("assume_override_on_startup", False),
            ): bool,
            vol.Required(
                "more_info_status",
                default=current.get("more_info_status", True),
            ): bool,
        }
    )


async def _mkdir(hass: HomeAssistant, path: str) -> str | None:
    """Create *path* (and parents) in an executor.  Return an error key or None."""
    try:
        await hass.async_add_executor_job(
            lambda: Path(path).mkdir(parents=True, exist_ok=True)
        )
        return None
    except OSError as exc:
        _LOGGER.warning("harules: cannot create rules directory %s: %s", path, exc)
        return "cannot_create_dir"


class HarulesConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle the initial HArules setup flow."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            err = await _mkdir(self.hass, user_input["rules_dir"])
            if err:
                errors["rules_dir"] = err
            else:
                await self.async_set_unique_id(DOMAIN)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title="HArules",
                    data={"rules_dir": user_input["rules_dir"]},
                )

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_SCHEMA,
            errors=errors,
        )

    async def async_step_import(self, import_data: dict[str, Any]) -> ConfigFlowResult:
        """Create the entry from the ``rules:`` block of configuration.yaml.

        Started by async_setup only while there is no entry; later YAML
        changes are written to the entry by async_setup and rules.reload.
        """
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()

        rules_dir = import_data.get("rules_dir", DEFAULT_RULES_DIR)
        err = await _mkdir(self.hass, rules_dir)
        if err:
            _LOGGER.warning(
                "harules: YAML import aborted — cannot create rules_dir %r", rules_dir
            )
            return self.async_abort(reason="cannot_create_dir")

        return self.async_create_entry(
            title="HArules",
            data={
                "rules_dir": rules_dir,
                "dry_run": import_data.get("dry_run", False),
                "assume_override_on_startup": import_data.get(
                    "assume_override_on_startup", False
                ),
                "more_info_status": import_data.get("more_info_status", True),
            },
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> "HarulesOptionsFlow":
        return HarulesOptionsFlow()


class HarulesOptionsFlow(config_entries.OptionsFlow):
    """Handle HArules options (accessible via Settings → Integrations → Options)."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        # Effective current values: options override the initial data
        # (dry_run / assume_override_on_startup may come from a YAML import).
        # config_dir "/config" makes the default rules_dir == DEFAULT_RULES_DIR.
        current = entry_settings(
            dict(self.config_entry.data), dict(self.config_entry.options), "/config",
        )

        if user_input is not None:
            err = await _mkdir(self.hass, user_input["rules_dir"])
            if err:
                errors["rules_dir"] = err
            else:
                return self.async_create_entry(title="", data=user_input)

        return self.async_show_form(
            step_id="init",
            data_schema=_options_schema(current),
            errors=errors,
        )
