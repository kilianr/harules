"""HArules integration for Home Assistant.

Two setup paths are supported:

1. **Config entry (preferred)** — add via Settings → Integrations → HArules.
   Options are stored in the config entry and can be changed from the UI.

2. **YAML** — configure via configuration.yaml::

       rules:
         rules_dir: /config/rules
         dry_run: false
         assume_override_on_startup: false

   The block is imported into the config entry.  While it exists it is
   authoritative: changes apply on HA start and on ``rules.reload``
   (Developer tools → YAML → HArules) without a restart — see settings.py.
   Remove the block to manage the settings in the UI instead.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

import functools
import logging
from pathlib import Path

import probatio as vol
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.exceptions import ServiceValidationError
from homeassistant.config_entries import ConfigEntry, SOURCE_IMPORT

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.util.json import JsonValueType
from .engine import HARulesEngine
from .issues import async_clear_issues
from .settings import entry_settings, yaml_to_settings, yaml_update

_LOGGER = logging.getLogger(__name__)

_FRONTEND_DIR = Path(__file__).parent / "frontend"
_PANEL_URL_PATH = "harules_static"
_PANEL_VERSION = "20261204a"

_PLATFORMS = ["sensor"]


# ---------------------------------------------------------------------------
# YAML setup — the optional `rules:` block is authoritative (see settings.py)
# ---------------------------------------------------------------------------

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Any(
            None,
            vol.Schema({
                vol.Optional("rules_dir"): str,
                vol.Optional("dry_run"): vol.Boolean(),
                vol.Optional("assume_override_on_startup"): vol.Boolean(),
                vol.Optional("more_info_status"): vol.Boolean(),
            }),
        )
    },
    extra=vol.ALLOW_EXTRA,
)

async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Apply the ``rules:`` block of configuration.yaml, if there is one.

    With an entry (HArules allows one, ``single_config_entry``) the YAML
    values are written to it before it loads; HA would abort an import flow
    for a second entry.  Without one an import flow creates it.
    """
    hass.services.async_register(DOMAIN, "reload", functools.partial(_async_reload, hass))
    hass.services.async_register(
        DOMAIN, "cancel_override", functools.partial(_async_cancel_override, hass),
        schema=cv.make_entity_service_schema({}),
        supports_response=SupportsResponse.OPTIONAL,
    )

    conf = config.get(DOMAIN)
    if conf is None:
        return True  # No YAML block — driven entirely by config entries

    _LOGGER.info(
        "harules: applying settings from the 'rules:' block in configuration.yaml "
        "(it overrides the integration's Configure dialog; remove the block to "
        "manage the settings in the UI instead)"
    )
    entries = hass.config_entries.async_entries(DOMAIN)
    if entries:
        _apply_yaml_settings(hass, entries[0], conf)
        return True
    hass.async_create_task(
        hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_IMPORT},
            data=yaml_to_settings(conf, hass.config.config_dir),
        )
    )
    return True


# ---------------------------------------------------------------------------
# Config-entry setup (preferred path)
# ---------------------------------------------------------------------------

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up HArules from a config entry."""
    # Options take precedence over the initial data (see settings.py).
    settings = entry_settings(dict(entry.data), dict(entry.options), hass.config.config_dir)
    rules_dir = Path(settings["rules_dir"])
    dry_run = settings["dry_run"]
    assume_override_on_startup = settings["assume_override_on_startup"]

    if dry_run:
        _LOGGER.warning("harules: dry-run mode enabled — no HA service calls will be executed")
    if assume_override_on_startup:
        _LOGGER.info(
            "harules: assume_override_on_startup enabled — diverged entities at startup "
            "will be treated as user overrides rather than enforced"
        )

    engine = HARulesEngine(
        hass, rules_dir, dry_run=dry_run,
        assume_override_on_startup=assume_override_on_startup,
    )
    engine.more_info_status = settings["more_info_status"]
    entry.runtime_data = engine
    # rules.reload also re-reads the rules: block of configuration.yaml.
    engine.settings_reloader = lambda: async_reload_yaml_settings(hass, entry)

    await engine.async_start()

    await hass.config_entries.async_forward_entry_setups(entry, _PLATFORMS)

    from .websocket import async_setup as ws_setup  # noqa: PLC0415
    ws_setup(hass)

    await _register_frontend(hass)
    _set_more_info_module(hass, settings["more_info_status"])

    # Reload the entry when the user saves new options
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry — stop the engine and unload platforms."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, _PLATFORMS)
    _set_more_info_module(hass, False)

    engine: HARulesEngine | None = getattr(entry, "runtime_data", None)
    if engine is not None:
        await engine.async_shutdown()

    return unloaded


async def _async_reload(hass: HomeAssistant, call: ServiceCall) -> None:
    """rules.reload — registered once in async_setup, served by the loaded entry."""
    from .websocket import get_engine  # noqa: PLC0415

    engine: HARulesEngine | None = get_engine(hass)
    if engine is None:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_loaded")
    await engine._handle_reload(call)  # noqa: SLF001


async def _async_cancel_override(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    """rules.cancel_override — hand the targeted entities back to their rules.

    Same as the panel's Clear override: the next cycle clears the overrides
    (``on_resume`` with reason ``cleared``) and enforces the winning rules; the
    action returns once that cycle has finished.  Entities without an override
    are ignored.  Response: ``{"removed": [entity ids that had an override]}``.
    """
    from homeassistant.helpers.target import (  # noqa: PLC0415
        TargetSelection,
        async_extract_referenced_entity_ids,
    )

    from .websocket import get_engine  # noqa: PLC0415

    engine: HARulesEngine | None = get_engine(hass)
    if engine is None:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_loaded")
    selected = async_extract_referenced_entity_ids(hass, TargetSelection(call.data))
    removed = await engine.async_cancel_overrides(
        selected.referenced | selected.indirectly_referenced, via="action",
    )
    if not call.return_response:
        return None
    ids: list[JsonValueType] = list(removed)
    return {"removed": ids}


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """The integration was removed — drop its repair issues."""
    async_clear_issues(hass)


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the integration when its settings change (UI options or YAML)."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_reload_yaml_settings(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Apply changed ``rules:`` YAML settings to the entry.

    Returns True when the entry was updated — its update listener then reloads
    the whole integration, so the caller must not continue its own reload.
    """
    from homeassistant.helpers.reload import async_integration_yaml_config  # noqa: PLC0415

    try:
        conf = await async_integration_yaml_config(hass, DOMAIN)
    except Exception as exc:  # noqa: BLE001 — broken YAML must not break rule reload
        _LOGGER.error("harules: could not re-read configuration.yaml: %s", exc)
        return False
    if not conf or DOMAIN not in conf:
        return False  # no YAML block → settings are managed in the UI
    return _apply_yaml_settings(hass, entry, conf[DOMAIN])


def _apply_yaml_settings(hass: HomeAssistant, entry: ConfigEntry, conf: dict[str, Any] | None) -> bool:
    """Write changed YAML values to *entry* (data; same keys dropped from options).

    Returns True when the entry changed.  A loaded entry's update listener
    then reloads the integration.
    """
    update = yaml_update(
        dict(entry.data), dict(entry.options),
        yaml_to_settings(conf, hass.config.config_dir), hass.config.config_dir,
    )
    if update is None:
        return False
    data, options = update
    _LOGGER.info("harules: configuration.yaml settings changed")
    hass.config_entries.async_update_entry(entry, data=data, options=options)
    return True


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

_FRONTEND_REGISTERED = f"{DOMAIN}_frontend_registered"
_MORE_INFO_URL = f"{DOMAIN}_more_info_url"


def _set_more_info_module(hass: HomeAssistant, enabled: bool) -> None:
    """Load (or stop loading) the entity-dialog status module in HA's frontend.

    The module (frontend/harules-more-info.js) adds one HArules status line to
    HA's own entity dialog.  Browsers that already loaded it
    hide the line once the setting is off (rules/entity_status reports it).
    """
    from homeassistant.components import frontend  # noqa: PLC0415

    url = hass.data.pop(_MORE_INFO_URL, None)
    if url:
        frontend.remove_extra_js_url(hass, url)
    if enabled:
        url = f"/{_PANEL_URL_PATH}/harules-more-info.js?v={_PANEL_VERSION}"
        frontend.add_extra_js_url(hass, url)
        hass.data[_MORE_INFO_URL] = url


async def _register_frontend(hass: HomeAssistant) -> None:
    """Register the HArules custom panel and its static assets (once per HA run).

    An integration reload (settings change) must not register them again:
    HA rejects a second panel with the same URL.
    """
    if hass.data.get(_FRONTEND_REGISTERED):
        return
    hass.data[_FRONTEND_REGISTERED] = True
    from homeassistant.components import panel_custom  # noqa: PLC0415
    from homeassistant.components.http import StaticPathConfig  # noqa: PLC0415

    await hass.http.async_register_static_paths([
        StaticPathConfig(f"/{_PANEL_URL_PATH}", str(_FRONTEND_DIR), cache_headers=False)
    ])

    await panel_custom.async_register_panel(
        hass,
        webcomponent_name="harules-panel",
        sidebar_title="Rules",
        sidebar_icon="mdi:cog-transfer-outline",
        frontend_url_path="harules",
        module_url=f"/{_PANEL_URL_PATH}/harules-panel.js?v={_PANEL_VERSION}",
        embed_iframe=False,
        require_admin=True,
    )
