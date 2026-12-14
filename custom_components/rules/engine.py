"""Central evaluation engine coordinator (HA integration layer).

This module owns all mutable engine state and wires the pure-Python core
modules (arbitrate, process_overrides, reconcile, diagnostics, hooks) to the
Home Assistant runtime.

Lifecycle
---------
1. async_start()  — load rules, expand labels, subscribe to state changes,
                     restore persisted phantoms, run initial cycle.
2. _run_cycle()   — triggered by every relevant state change; runs the full
                     evaluation pipeline and dispatches HA service calls.
3. async_stop()   — cancel all subscriptions.

The engine is created by async_setup_entry in __init__.py and stored in
hass.data[DOMAIN].  The sensor platform registers its entities via
register_sensors().  Cycles never overlap: _run_cycle coalesces requests that
arrive while one is running, and reloads hold the same lock.
"""
from __future__ import annotations

import asyncio
import copy
import datetime
import logging
import time
from collections import deque
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from homeassistant.exceptions import HomeAssistantError

from .arbitrator import evaluate_rules, select_winners, volatile_rule_ids
from .config import ConfigWarning, load_rule_file_full
from .const import DOMAIN
from .ha_conditions import HAConditionManager
from .issues import async_update_issues
from .records import build_all_diagnostics
from .evaluator import EntitySnapshot, HysteresisState
from .expander import EntityEntry, drop_readonly_overlap, expand_rules, expand_templates
from .templates import attribute_watch
from .history import (
    ENFORCED,
    OVERRIDE_CLEARED,
    OVERRIDE_CREATED,
    OVERRIDE_ENDED,
    STATUS,
    WINNER,
    EntityHistory,
    mono_to_iso,
)
from .hook_runner import HookRunner
from .hooks import detect_hook_events
from .models import EntityCondition, LabelTarget, Rule
from .override import (
    WRITE_ONLY_PROPERTIES,
    PhantomState,
    make_phantom_rule,
    matches_intent,
    phantom_from_dict,
    phantom_to_dict,
    process_overrides,
)
from .reconciler import ServiceCallAction, reconcile

from homeassistant.core import callback

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = "harules.phantoms"
STORAGE_VERSION = 1
HISTORY_STORAGE_KEY = "harules.entity_history"
# Delay before the per-entity history log is flushed to disk (batches writes).
_HISTORY_SAVE_DELAY = 30

# Capacity of the deque of context ids of engine-issued service calls.
# One cycle can issue many sequential calls (label targets, several properties
# per entity); a late state echo must still be recognised as self-caused.
_OWN_CONTEXT_QUEUE_SIZE = 2000

# A command identical to the last one sent to an entity is not sent again within
# this time while the entity has not changed: a slow device (a Thread blind that
# reports only when it has finished moving) is still carrying it out, and some
# covers stop or restart on a repeated command.  Real drift is corrected by a
# later cycle (the heartbeat runs every 5 min).
_RESEND_HOLDOFF_SECONDS = 60.0

# Period between heartbeat reconciliation passes (catches silent device drift).
_HEARTBEAT_INTERVAL = datetime.timedelta(minutes=5)


class HARulesEngine:
    """Wires the HArules pure-Python core to the Home Assistant runtime."""

    def __init__(
        self,
        hass: "HomeAssistant",
        rules_dir: Path,
        dry_run: bool = False,
        assume_override_on_startup: bool = False,
    ) -> None:
        self._hass = hass
        self._rules_dir = rules_dir
        self._dry_run = dry_run
        self._assume_override_on_startup = assume_override_on_startup

        # Mutable engine state — replaced wholesale each cycle
        self._rules: list[Rule] = []
        self._raw_rules: list[Rule] = []  # before label expansion
        # Cross-file conflicts found at load (see _resolve_cross_file_conflicts):
        # rule id → message for rules disabled by a duplicate priority, and the
        # rules not loaded because their id is already used in another file.
        self._rule_conflicts: dict[str, str] = {}
        self._area_groups: dict[str, Any] = {}
        self._has_templates = False
        # State attributes some template's expansion depends on (e.g. a window
        # sensor's "cover"); a change re-expands the templates (debounced).
        self._template_attributes: dict[str, set[str] | None] = {}  # name → domains (None: any)
        # Templates whose expansion reads HA states (attributes, entity names):
        # expanded again once HA has started.
        self._templates_need_states = False
        self._regroup_unsub: Callable[[], None] | None = None
        # Incremental evaluation (see _rules_to_evaluate): last result per rule,
        # entity → rules whose conditions read it, always-evaluated rules.
        self._rule_results: dict[str, bool] = {}
        self._rules_by_entity: dict[str, set[str]] = {}
        self._volatile_rule_ids: set[str] = set()
        self._changed_entities: set[str] = set()
        self._full_eval_next = True
        self._dropped_rules: list[dict[str, str]] = []
        self._add_sensor_entities: Callable[..., Any] | None = None  # set by register_sensors
        self._sensor_factory: Callable[..., Any] | None = None
        self._phantoms: dict[str, PhantomState] = {}
        self._hysteresis_state: HysteresisState = {}
        self._prev_active_rule_ids: set[str] = set()
        # Rules active before a restart that stay active while their result is
        # unknown (see arbitrator.evaluate_rules); emptied as results become known.
        self._keep_while_unknown: set[str] = set()
        self._rule_status_since: dict[str, float] = {}   # rule_id → mono time of last status change
        self._entity_status_since: dict[str, float] = {} # entity_id → mono time of last HArules status change
        self._entity_winner_since: dict[str, float] = {} # entity_id → mono time of last winning-rule change
        self._tracked_entities: set[str] = set()

        # Sensor entities registered by sensor.py
        self._diagnostic_sensors: dict[str, Any] = {}  # entity_id → HARulesDiagnosticSensor
        self._engine_sensor: Any = None                # HARulesEngineSensor

        # Subscriptions — each entry is a callable that cancels one subscription
        self._unsubscribers: list[Callable[[], None]] = []

        # Rules the user switched off / on in the UI, against the file's `enabled:`
        # — persisted across restarts and reloads.
        self._disabled_rule_ids: set[str] = set()
        self._enabled_rule_ids: set[str] = set()
        # rule id → `enabled` as loaded from the rule files (before UI toggles)
        self._default_enabled: dict[str, bool] = {}

        # Storage and Store — created lazily in async_start
        self._store: Any = None
        self._disabled_store: Any = None
        self._since_store: Any = None
        self._history_store: Any = None

        # Per-entity rolling event log for the entity detail page.
        self._history = EntityHistory()

        # Lifecycle hooks run through HA's script engine (hook_runner.py).
        # Context ids of running hook scripts count as self-caused for their
        # whole lifetime — a hook may change a device after a long delay.
        self._hook_context_ids: set[str] = set()
        # Conditions evaluated by Home Assistant itself (sun, zone, template, …).
        self._ha_conditions = HAConditionManager(hass)
        self._hook_runner = HookRunner(
            hass,
            dry_run=dry_run,
            own_contexts=self._hook_context_ids,
            record=self._record_hook_history,
        )
        self._hook_errors: list[str] = []
        # Problems of the last rule load, per repair-issue category (issues.py).
        self._load_problems: dict[str, list[str]] = {}
        # Cycle serialisation (see _run_cycle); reloads take the lock too.
        self._cycle_lock = asyncio.Lock()
        # Last persisted content (skip identical writes).
        self._saved_phantoms_key: Any = None
        self._saved_since_key: Any = None
        self._cycle_running = False
        self._cycle_pending = False
        # Set while no cycle runs — async_cancel_overrides waits on it.
        self._cycle_idle = asyncio.Event()
        self._cycle_idle.set()
        # Overrides to clear (entity → "panel" / "action"), applied by the next
        # cycle under the lock — never by editing _phantoms from outside, which
        # a running cycle would overwrite with its stale set.
        self._cancel_requests: dict[str, str] = {}
        # Unsubscribe for the deferred "homeassistant_started" start (None once run).
        self._started_unsub: Callable[[], None] | None = None
        # Like HA's automations, HArules stops when HA starts shutting down:
        # integrations disconnecting then flip entities (a template sensor
        # built on a disconnected device turns "off"), which must not deactivate rules, fire
        # hooks, send commands or be saved as the state to resume from.
        self._stop_unsub: Callable[[], None] | None = None
        self._stopping = False
        # Setting more_info_status (set by __init__.py): status line in HA's entity dialog.
        self.more_info_status: bool = True
        # Set by __init__.py: async () -> bool.  Re-reads the harules: YAML
        # settings on the rules.reload service; True = entry is reloading.
        self.settings_reloader: Callable[[], Any] | None = None
        # entity_id → monotonic end of its override confirmation window
        # (override.confirm_within).  In memory only — windows are short.
        self._confirm_until: dict[str, float] = {}
        # entity_id → winning rule id of the last cycle (for on_win / on_lose).
        # None until a baseline exists (restored from storage or first cycle),
        # so a restart or upgrade never fires on_win for every entity.
        self._prev_winners: dict[str, str] | None = None

        # Last-cycle snapshots — read by WebSocket handlers
        self._last_diagnostic_records: list[Any] = []
        self._last_final_intents: dict[str, Any] = {}

        # LRU deque of context IDs for service calls the engine itself issued.
        # Used to skip self-caused state_changed events (prevents phantom storms).
        self._own_context_ids: deque[str] = deque(maxlen=_OWN_CONTEXT_QUEUE_SIZE)

        # Entities whose most recent enforcement service call failed.  Used to
        # suppress phantom creation — a failed call means the device didn't
        # change because the engine couldn't reach it, not because the user
        # manually overrode it.  Cleared when a subsequent call succeeds or a
        # cycle sees the entity at its desired state (e.g. it came back from
        # unavailable by itself) — a stale mark would swallow every later
        # manual override.
        self._enforcement_failed: set[str] = set()

        # Target entity → ``last_updated`` of its state as the last cycle saw
        # it.  A cycle treats a target whose state is newer (and not caused by
        # HArules) as touched — independent of whether its state_changed
        # callback has run yet (see _freshly_touched_targets).
        self._seen_updated: dict[str, datetime.datetime] = {}

        # entity_id → (service, data, monotonic send time, entity fingerprint at
        # send time) of the last successful command; see _RESEND_HOLDOFF_SECONDS.
        self._recent_commands: dict[str, tuple[str, str, float, str]] = {}

        # Cancellable timer that fires _run_cycle at the soonest phantom expiry.
        # Replaced each cycle; cancelled on stop and reload.
        self._phantom_expiry_unsub: Callable[[], None] | None = None

        # Cancellable timer that fires _run_cycle at the next time-condition boundary.
        # Ensures rule deactivations are processed at the exact boundary minute
        # with allow_new_phantoms=False, before any device keepalive can race it.
        self._time_boundary_unsub: Callable[[], None] | None = None

        # Set to True when _on_state_change fires (non-self-caused); cleared at
        # the start of each _run_cycle.  New phantoms are only created in cycles
        # triggered by a state change — not during heartbeat or startup passes —
        # because a phantom means "the user actively resisted the engine", which
        # can only be known by observing a device change the engine didn't make.
        # New phantoms (manual overrides) may only be created for targets that a
        # change not made by HArules actually touched since the last cycle.
        # _state_change_triggered allows them for *every* diverged target —
        # only for assume_override_on_startup (and tests).
        self._changed_targets: set[str] = set()
        self._state_change_triggered: bool = False

        # Target entity IDs only (desired: blocks) — used to gate phantom
        # creation: only a change on a target entity can be a manual override.
        # A condition-entity change (e.g. window sensor opening) must never
        # trigger override detection on unrelated target entities.
        self._target_entities: set[str] = set()

    # -------------------------------------------------------------------------
    # Public lifecycle
    # -------------------------------------------------------------------------

    async def async_start(self) -> None:
        """Load rules, restore state, subscribe to HA events, run first cycle."""
        from homeassistant.helpers.storage import Store  # noqa: PLC0415

        self._store = Store(self._hass, STORAGE_VERSION, STORAGE_KEY)
        self._disabled_store = Store(self._hass, STORAGE_VERSION, "harules.disabled_rules")
        self._since_store = Store(self._hass, STORAGE_VERSION, "harules.since_timestamps")
        self._history_store = Store(self._hass, STORAGE_VERSION, HISTORY_STORAGE_KEY)

        await self._load_rules()
        await self._restore_disabled_rules()
        await self._restore_phantoms()
        await self._restore_since_timestamps()
        await self._restore_history()
        self._stop_unsub = self._hass.bus.async_listen_once(
            "homeassistant_stop", self._on_ha_stop
        )

        if self._hass.is_running:
            # HA already fully started (e.g., triggered by rules.reload).
            self._subscribe_state_changes()
            if self._assume_override_on_startup:
                self._state_change_triggered = True
            await self._run_cycle()
        else:
            # HA is still loading entity platforms.  Running the cycle now
            # would read "unavailable" states and skip enforcement.  Defer
            # state-change subscriptions and the first cycle until all
            # platforms have finished loading.
            @callback
            def _on_ha_started(_event: Any) -> None:
                self._started_unsub = None
                if self._assume_override_on_startup:
                    self._state_change_triggered = True
                if self._templates_need_states:
                    # Templates reading attributes / entity names were expanded
                    # before the entities had states: expand them again.
                    self._hass.async_create_task(self._reload_rules_only())
                    return
                self._subscribe_state_changes()
                self._hass.async_create_task(self._run_cycle())

            self._started_unsub = self._hass.bus.async_listen_once(
                "homeassistant_started", _on_ha_started
            )
            _LOGGER.debug("harules: deferring first cycle until HA is fully started")

    @callback
    def _on_ha_stop(self, _event: Any) -> None:
        """HA is shutting down: run no more cycles (see ``_stopping``)."""
        self._stop_unsub = None
        self._stopping = True
        _LOGGER.debug("harules: Home Assistant is stopping — no further evaluation")

    def _is_stopping(self) -> bool:
        return self._stopping or getattr(self._hass, "is_stopping", False) is True

    async def async_stop(self) -> None:
        """Cancel all HA event subscriptions."""
        self._cancel_phantom_expiry_timer()
        self._cancel_time_boundary_timer()
        for unsub in self._unsubscribers:
            unsub()
        self._unsubscribers.clear()
        self._ha_conditions.async_untrack()

    async def async_shutdown(self) -> None:
        """Integration unload: cancel subscriptions, the reload service and hooks."""
        await self.async_stop()
        # A pending template re-expansion survives reloads (async_stop) — it may
        # stem from a change after the reload's expansion — but not an unload.
        if self._regroup_unsub is not None:
            self._regroup_unsub()
            self._regroup_unsub = None
        if self._started_unsub is not None:
            self._started_unsub()
            self._started_unsub = None
        if self._stop_unsub is not None:
            self._stop_unsub()
            self._stop_unsub = None
        self._ha_conditions.async_unload()
        await self._hook_runner.async_stop_all()

    def _record_hook_history(self, entity_ids: list[str], **data: Any) -> None:
        """HookRunner callback: log hook runs into the entity event log."""
        for eid in entity_ids:
            self._history.record(eid, "hook", **data)
        self._schedule_history_save()

    def register_sensors(
        self,
        diagnostic_sensors: dict[str, Any],
        engine_sensor: Any,
        add_entities: Callable[[list[Any]], Any] | None = None,
        sensor_factory: Callable[[str], Any] | None = None,
    ) -> None:
        """Called by sensor.py after async_add_entities so the engine can push updates.

        ``add_entities`` / ``sensor_factory`` let the engine create sensors for
        entities that become targets after a reload (_sync_diagnostic_sensors).
        """
        self._diagnostic_sensors = diagnostic_sensors
        self._engine_sensor = engine_sensor
        self._add_sensor_entities = add_entities
        self._sensor_factory = sensor_factory

    def _sync_diagnostic_sensors(self) -> None:
        """Add sensors for new target entities, remove those no longer targeted."""
        add = self._add_sensor_entities
        factory = self._sensor_factory
        if add is None or factory is None:
            return  # sensor platform not set up (yet)
        new_ids = sorted(self._target_entities - set(self._diagnostic_sensors))
        if new_ids:
            new_sensors = {eid: factory(eid) for eid in new_ids}
            self._diagnostic_sensors.update(new_sensors)
            add(list(new_sensors.values()))
        for eid in sorted(set(self._diagnostic_sensors) - self._target_entities):
            sensor = self._diagnostic_sensors.pop(eid)
            remove = getattr(sensor, "async_remove", None)
            if remove is not None:
                self._hass.async_create_task(remove())

    # -------------------------------------------------------------------------
    # Rule loading and label expansion
    # -------------------------------------------------------------------------

    async def _load_rules(self) -> None:
        """Load every *.yaml file from rules_dir and expand label targets."""
        from homeassistant.helpers.entity_registry import async_get as async_get_er  # noqa: PLC0415

        raw_rules: list[Rule] = []
        warnings: list[ConfigWarning] = []
        area_groups: dict[str, Any] = {}
        # Repair issues: category → problems (issues.py)
        problems: dict[str, list[str]] = {}

        if not await self._hass.async_add_executor_job(self._rules_dir.is_dir):
            _LOGGER.warning("harules: rules directory %s does not exist", self._rules_dir)
            problems["rules_dir_missing"] = [str(self._rules_dir)]
        else:
            # Hidden files (editor temp files, macOS "._" metadata) are not rules.
            paths = await self._hass.async_add_executor_job(
                lambda: sorted(p for p in self._rules_dir.glob("*.yaml") if not p.name.startswith("."))
            )
            for path in paths:
                try:
                    file_rules, file_warnings, file_groups = await self._hass.async_add_executor_job(
                        load_rule_file_full, path
                    )
                    raw_rules.extend(file_rules)
                    warnings.extend(file_warnings)
                    area_groups = _merge_area_groups(area_groups, file_groups, path)
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.error("harules: error loading %s: %s", path, exc)
                    problems.setdefault("files_not_loaded", []).append(f"{path.name}: {exc}")

        for warning in warnings:
            _LOGGER.warning("harules: %s", warning.message)
        problems["rule_warnings"] = [w.message for w in warnings]

        raw_rules, self._rule_conflicts, self._dropped_rules = _resolve_cross_file_conflicts(
            raw_rules, self._rules_dir,
        )
        conflicts = [*self._rule_conflicts.values(), *(d["message"] for d in self._dropped_rules)]
        for message in conflicts:
            _LOGGER.warning("harules: %s", message)
        problems["rule_conflicts"] = conflicts
        invalid = problems.setdefault("invalid_rules", [])

        # Rule templates → one rule per room / device / entity / …
        self._area_groups = area_groups
        self._has_templates = any(r.for_each is not None for r in raw_rules)
        watch: dict[str, set[str] | None] = {}
        for r in raw_rules:
            if r.for_each is None:
                continue
            for name, domains in attribute_watch(r.for_each, r.template).items():
                watch[name] = None if (name in watch and watch[name] is None) or domains is None \
                    else (watch.get(name) or set()) | domains
        self._template_attributes = watch
        self._templates_need_states = bool(watch) or any(
            r.for_each is not None and r.for_each.kind == "entity" for r in raw_rules)
        if self._has_templates:
            try:
                expanded, template_errors = expand_templates(raw_rules, area_groups, self._registry_view())
            except Exception as exc:  # noqa: BLE001 — one bad template must not stop the engine
                _LOGGER.exception("harules: expanding rule templates failed: %s", exc)
                expanded = [r for r in raw_rules if r.for_each is None]
                template_errors = []
            # Before HA has started, entities have no states yet: templates that
            # read them are expanded again then (see async_start).
            early = self._templates_need_states and not self._hass.is_running
            for err in template_errors:
                _LOGGER.log(logging.DEBUG if early else logging.ERROR, "harules: %s", err)
            if not early:
                invalid.extend(str(err) for err in template_errors)
            for inst in expanded:  # a template's conflict applies to all its instances
                if inst.template_id in self._rule_conflicts:
                    self._rule_conflicts[inst.id] = self._rule_conflicts[inst.template_id]
        else:
            expanded = raw_rules

        # Expand label targets using HA entity registry
        entity_registry = async_get_er(self._hass)
        entity_entries = [
            EntityEntry(
                entity_id=entry.entity_id,
                labels=frozenset(entry.labels),
            )
            for entry in entity_registry.entities.values()
        ]
        self._raw_rules = raw_rules
        self._rules, overlap_errors = drop_readonly_overlap(expand_rules(expanded, entity_entries))
        for err in overlap_errors:
            _LOGGER.error("harules: %s", err)
        invalid.extend(str(err) for err in overlap_errors)

        self._build_dependency_index()

        # Recompute tracked entity sets
        tracked: set[str] = set()
        target: set[str] = set()
        for rule in self._rules:
            tracked |= rule.condition_entities()
            target_ids = rule.explicit_target_entity_ids()
            tracked |= target_ids
            target |= target_ids
        self._tracked_entities = tracked
        self._target_entities = target

        # Re-apply the persisted UI toggles so rule.enabled is correct after every load.
        self._default_enabled = {r.id: r.enabled for r in self._rules}
        self._apply_disabled_rules()

        # Validate hooks with HA's action schema; stop hooks of removed rules.
        self._hook_errors = await self._hook_runner.async_prepare(self._rules)
        for err in self._hook_errors:
            _LOGGER.error("harules: invalid hook skipped — %s", err)
        invalid.extend(f"invalid hook skipped — {err}" for err in self._hook_errors)

        # Build HA checkers for conditions Home Assistant evaluates (sun, template, …).
        for err in await self._ha_conditions.async_prepare(self._rules):
            _LOGGER.error("harules: %s", err)
            invalid.append(str(err))

        self._load_problems = problems
        async_update_issues(self._hass, problems)

        _LOGGER.debug(
            "harules: loaded %d rules, tracking %d entities",
            len(self._rules),
            len(self._tracked_entities),
        )

    # -------------------------------------------------------------------------
    # Phantom persistence
    # -------------------------------------------------------------------------

    async def _restore_phantoms(self) -> None:
        """Load saved phantoms from HA storage, discarding any that have expired."""
        raw = await self._store.async_load()
        if not raw:
            return
        now = time.monotonic()
        restored: dict[str, PhantomState] = {}
        for entity_id, data in raw.items():
            try:
                phantom = phantom_from_dict(data)
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning("harules: could not restore phantom for %s: %s", entity_id, exc)
                continue
            if phantom.expires_at is not None and phantom.expires_at <= now:
                _LOGGER.debug("harules: discarding expired phantom for %s", entity_id)
                continue
            restored[entity_id] = phantom
        self._phantoms = restored
        _LOGGER.debug("harules: restored %d phantoms from storage", len(self._phantoms))

    async def _save_phantoms(self) -> None:
        """Persist phantom state to HA storage — only when it changed.

        Called every cycle; writing unconditionally meant a disk write per
        condition-sensor update.
        """
        key = copy.deepcopy(self._phantoms)
        if key == self._saved_phantoms_key:
            return
        data = {eid: phantom_to_dict(p) for eid, p in self._phantoms.items()}
        await self._store.async_save(data)
        self._saved_phantoms_key = key

    async def _restore_since_timestamps(self) -> None:
        """Load persisted since-timestamps from HA storage.

        Also restores _prev_active_rule_ids so the first cycle after a restart
        only marks rules as newly-activating/deactivating if they genuinely
        transitioned during the downtime — not every active rule at startup.
        """
        raw = await self._since_store.async_load()
        if not raw:
            return
        now_mono = time.monotonic()
        now_utc = datetime.datetime.now(datetime.timezone.utc)

        def _utc_to_mono(iso: str | None) -> float | None:
            if iso is None:
                return None
            try:
                utc = datetime.datetime.fromisoformat(iso)
                if utc.tzinfo is None:
                    utc = utc.replace(tzinfo=datetime.timezone.utc)
                return now_mono + (utc - now_utc).total_seconds()
            except (ValueError, TypeError):
                return None

        for rule_id, iso in (raw.get("rule_status") or {}).items():
            mono = _utc_to_mono(iso)
            if mono is not None:
                self._rule_status_since[rule_id] = mono

        for entity_id, iso in (raw.get("entity_status") or {}).items():
            mono = _utc_to_mono(iso)
            if mono is not None:
                self._entity_status_since[entity_id] = mono

        for entity_id, iso in (raw.get("entity_winner") or {}).items():
            mono = _utc_to_mono(iso)
            if mono is not None:
                self._entity_winner_since[entity_id] = mono

        prev_active = raw.get("prev_active_rule_ids")
        if isinstance(prev_active, list):
            self._prev_active_rule_ids = set(prev_active)
            # Condition state isn't persisted: until a condition entity is back
            # after the start, these rules keep their pre-restart activity
            # instead of deactivating (and re-activating, hooks included).
            self._keep_while_unknown = set(prev_active)

        prev_winners = raw.get("prev_winners")
        if isinstance(prev_winners, dict):
            self._prev_winners = {
                str(k): str(v) for k, v in prev_winners.items() if isinstance(v, str)
            }

        _LOGGER.debug("harules: restored since-timestamps from storage")

    async def _save_since_timestamps(self) -> None:
        """Persist since-timestamps and transition baselines — only when changed."""
        key = (
            dict(self._rule_status_since), dict(self._entity_status_since),
            dict(self._entity_winner_since), frozenset(self._prev_active_rule_ids),
            dict(self._prev_winners or {}),
        )
        if key == self._saved_since_key:
            return
        self._saved_since_key = key
        now_mono = time.monotonic()
        now_utc = datetime.datetime.now(datetime.timezone.utc)

        def _mono_to_iso(mono: float) -> str:
            return (now_utc + datetime.timedelta(seconds=mono - now_mono)).isoformat()

        await self._since_store.async_save({
            "rule_status": {k: _mono_to_iso(v) for k, v in self._rule_status_since.items()},
            "entity_status": {k: _mono_to_iso(v) for k, v in self._entity_status_since.items()},
            "entity_winner": {k: _mono_to_iso(v) for k, v in self._entity_winner_since.items()},
            "prev_active_rule_ids": sorted(self._prev_active_rule_ids),
            "prev_winners": dict(self._prev_winners or {}),
        })

    async def _restore_history(self) -> None:
        """Load the per-entity event log from HA storage."""
        if self._history_store is None:
            return
        try:
            raw = await self._history_store.async_load()
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("harules: could not restore entity history: %s", exc)
            return
        self._history.load(raw)

    def _schedule_history_save(self) -> None:
        """Schedule a delayed write of the event log if anything changed."""
        if not self._history.dirty or self._history_store is None:
            return
        self._history.dirty = False
        try:
            self._history_store.async_delay_save(self._history.to_dict, _HISTORY_SAVE_DELAY)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("harules: history save scheduling failed: %s", exc)

    def _cancel_phantom_expiry_timer(self) -> None:
        if self._phantom_expiry_unsub is not None:
            self._phantom_expiry_unsub()
            self._phantom_expiry_unsub = None

    def _schedule_phantom_expiry_timer(self, phantoms: dict[str, "PhantomState"]) -> None:
        """Schedule a _run_cycle call at the soonest phantom expires_at.

        Without this, an expired phantom is only processed when the next cycle
        fires (state change or 5-min heartbeat), leaving the override active in
        the UI long after its countdown hits zero.
        """
        from homeassistant.helpers.event import async_call_later  # noqa: PLC0415

        self._cancel_phantom_expiry_timer()
        now = time.monotonic()
        soonest = min(
            (p.expires_at for p in phantoms.values() if p.expires_at is not None),
            default=None,
        )
        if soonest is None:
            return
        delay = max(0.0, soonest - now)

        @callback
        def _expiry_callback(_now: Any) -> None:
            self._hass.async_create_task(self._run_cycle())

        self._phantom_expiry_unsub = async_call_later(self._hass, delay, _expiry_callback)

    def _cancel_time_boundary_timer(self) -> None:
        if self._time_boundary_unsub is not None:
            self._time_boundary_unsub()
            self._time_boundary_unsub = None

    def _schedule_time_boundary_timer(
        self,
        rules: list["Rule"],
        local_dt: "datetime.datetime | None",
    ) -> None:
        """Schedule a _run_cycle call at the next time-condition boundary minute.

        This ensures that when a time-based rule condition crosses its after/before
        boundary, the engine processes the change immediately (with
        allow_new_phantoms=False) rather than waiting for the next device event or
        heartbeat — which could race with a device keepalive and create a spurious
        phantom.
        """
        from homeassistant.helpers.event import async_call_later  # noqa: PLC0415

        self._cancel_time_boundary_timer()
        if local_dt is None:
            return

        soonest: float | None = None
        for rule in rules:
            if rule.condition is None or not rule.enabled:
                continue
            for tc in _collect_time_conditions(rule.condition):
                times = [tc.after, tc.before]
                if tc.weekday or tc.days_of_month:
                    times.append("00:00")  # the day changes at midnight
                for time_str in times:
                    if time_str is None:
                        continue
                    t = datetime.time.fromisoformat(time_str)
                    secs = _secs_until_time_boundary(t, local_dt)
                    if soonest is None or secs < soonest:
                        soonest = secs

        if soonest is None:
            return

        @callback
        def _boundary_callback(_now: Any) -> None:
            self._hass.async_create_task(self._run_cycle())

        self._time_boundary_unsub = async_call_later(self._hass, soonest, _boundary_callback)

    async def _restore_disabled_rules(self) -> None:
        """Load the persisted UI toggles and apply them to the current rule list."""
        raw = await self._disabled_store.async_load() or {}
        self._disabled_rule_ids = set(raw.get("disabled", []))
        self._enabled_rule_ids = set(raw.get("enabled", []))
        self._apply_disabled_rules()

    def _apply_disabled_rules(self) -> None:
        """Apply the UI toggles over the files' `enabled:`; conflicting rules stay off."""
        apply_rule_toggles(self)

    async def _save_disabled_rules(self) -> None:
        """Persist the UI toggles (kept by ``set_rule_enabled``)."""
        await self._disabled_store.async_save({
            "disabled": sorted(self._disabled_rule_ids),
            "enabled": sorted(self._enabled_rule_ids),
        })

    # -------------------------------------------------------------------------
    # HA subscriptions
    # -------------------------------------------------------------------------

    def _subscribe_state_changes(self) -> None:
        """Subscribe to state/registry changes and arm the heartbeat timer."""
        from homeassistant.helpers.event import (  # noqa: PLC0415
            async_track_state_change_event,
            async_track_time_interval,
        )
        _LOGGER.debug(
            "harules: setting up state-change subscriptions for %d entities: %s",
            len(self._tracked_entities),
            sorted(self._tracked_entities),
        )

        if self._tracked_entities:
            # async_track_state_change_event is the current recommended HA API
            # (replacing the deprecated async_track_state_change).  It filters
            # events by entity ID inside HA so _on_state_change only fires for
            # entities we care about.
            unsub = async_track_state_change_event(
                self._hass, list(self._tracked_entities), self._on_state_change
            )
            self._unsubscribers.append(unsub)
            _LOGGER.debug("harules: state-change subscription registered")

        # Periodic heartbeat to recover from silent device drift / missed events
        unsub_hb = async_track_time_interval(
            self._hass, self._on_heartbeat, _HEARTBEAT_INTERVAL
        )
        self._unsubscribers.append(unsub_hb)

        # Conditions evaluated by HA: their own change tracking, templates, polling.
        if self._ha_conditions.active:
            self._hass.async_create_task(
                self._ha_conditions.async_track(self._on_ha_condition_change)
            )

        # Re-expand label targets when entities appear/disappear or labels change.
        # (async_track_entity_registry_updated_event needs entity ids — with
        # None it silently subscribes to nothing.)
        has_labels = any(isinstance(t, LabelTarget) for r in self._raw_rules for t in r.desired)
        if has_labels or self._has_templates:
            self._unsubscribers.append(self._hass.bus.async_listen(
                "entity_registry_updated", self._on_registry_update,
                event_filter=_label_relevant_registry_event,
            ))
        if self._has_templates:
            # Rooms of devices, area labels/floors, device / floor / label
            # names and labels decide template instances.
            for event in ("device_registry_updated", "area_registry_updated",
                          "floor_registry_updated", "label_registry_updated"):
                self._unsubscribers.append(self._hass.bus.async_listen(
                    event, self._on_registry_update, event_filter=_room_relevant_registry_event,
                ))
        if self._template_attributes:
            self._unsubscribers.append(self._hass.bus.async_listen(
                "state_changed", self._on_template_attribute_change,
                event_filter=_attribute_change_filter(
                    self._template_attributes, self._own_context_ids, self._hook_context_ids),
            ))

    def _registry_view(self) -> Any:
        """Areas, floors, labels, devices and entities from HA, for template expansion."""
        from homeassistant.helpers import area_registry as ar  # noqa: PLC0415
        from homeassistant.helpers import device_registry as dr  # noqa: PLC0415
        from homeassistant.helpers import entity_registry as er  # noqa: PLC0415
        from homeassistant.helpers import floor_registry as fr  # noqa: PLC0415
        from homeassistant.helpers import label_registry as lr  # noqa: PLC0415
        from .templates import AreaInfo, DeviceInfo, EntityInfo, RegistryView  # noqa: PLC0415

        areas = {
            a.id: AreaInfo(id=a.id, name=a.name, floor_id=getattr(a, "floor_id", None),
                           labels=frozenset(getattr(a, "labels", ()) or ()))
            for a in ar.async_get(self._hass).async_list_areas()
        }
        floors = {f.floor_id: f.name for f in fr.async_get(self._hass).async_list_floors()}
        labels = {lb.label_id: lb.name for lb in lr.async_get(self._hass).async_list_labels()}
        # Lookups via async_get: mapping access to .devices is deprecated
        # (HA 2027.9).  Devices without enabled entities don't matter here.
        dev_reg = dr.async_get(self._hass)
        devices: dict[str, Any] = {}
        entities = []
        for e in er.async_get(self._hass).entities.values():
            if getattr(e, "disabled_by", None):
                continue
            device_id: str | None = getattr(e, "device_id", None)
            device = dev_reg.async_get(device_id) if device_id else None
            if device_id and device is not None and device_id not in devices:
                devices[device_id] = DeviceInfo(
                    id=device_id,
                    name=getattr(device, "name_by_user", None) or getattr(device, "name", None) or device_id,
                    area_id=getattr(device, "area_id", None),
                    labels=frozenset(getattr(device, "labels", ()) or ()),
                    **_device_make(dev_reg, device),
                )
            entities.append(EntityInfo(
                entity_id=e.entity_id,
                area_id=e.area_id or (device.area_id if device is not None else None),
                device_class=getattr(e, "device_class", None) or getattr(e, "original_device_class", None),
                platform=getattr(e, "platform", None),
                labels=frozenset(getattr(e, "labels", ()) or ()),
                device_id=device_id if device is not None else None,
                name=getattr(e, "name", None) or getattr(e, "original_name", None),
                hidden=bool(getattr(e, "hidden_by", None) or getattr(e, "entity_category", None)),
            ))

        def attributes(entity_id: str) -> Any:
            state = self._hass.states.get(entity_id)
            return getattr(state, "attributes", None) or {}

        return RegistryView(areas=areas, entities=entities, floors=floors, devices=devices,
                            labels=labels, attributes=attributes)

    def _build_dependency_index(self) -> None:
        """entity → rules whose conditions read it; always-evaluated rules."""
        self._rules_by_entity = {}
        for rule in self._rules:
            for entity_id in rule.condition_entities():
                self._rules_by_entity.setdefault(entity_id, set()).add(rule.id)
        self._volatile_rule_ids = volatile_rule_ids(self._rules)
        self._full_eval_next = True

    def _rules_to_evaluate(self) -> set[str]:
        """Rules whose result may have changed since the last evaluation."""
        ids = set(self._volatile_rule_ids)
        for entity_id in self._changed_entities:
            ids |= self._rules_by_entity.get(entity_id, set())
        return ids

    @callback
    def _on_state_change(self, event: Any) -> None:
        """Handle HA state change events — schedules a new evaluation cycle.

        Called by async_track_state_change_event only for tracked entities.
        Skips events caused by the engine's own service calls to prevent phantom
        rule storms (self-caused change detection via context ID LRU deque).
        """
        entity_id = event.data["entity_id"]
        # Every change counts for incremental evaluation — also self-caused
        # ones: another rule's condition may read this entity.
        self._changed_entities.add(entity_id)

        ctx = getattr(event, "context", None)
        if self._is_own_context(ctx):
            _LOGGER.debug(
                "harules: state_changed SKIPPED (self-caused) — entity=%s ctx=%s parent=%s",
                entity_id, getattr(ctx, "id", None), getattr(ctx, "parent_id", None),
            )
            # Not an override — but rules whose conditions read this entity
            # (chained rules) must not wait for the next unrelated event.
            if entity_id in self._rules_by_entity:
                self._hass.async_create_task(self._run_cycle())
            return
        # Only a target-entity change can be a manual override.  A condition-
        # entity change (e.g. window sensor) must not arm phantom creation for
        # unrelated target entities that haven't moved yet.
        if entity_id in self._target_entities:
            _LOGGER.debug(
                "harules: state_changed — entity=%s (target, not self-caused → override candidate)",
                entity_id,
            )
            self._changed_targets.add(entity_id)
        else:
            _LOGGER.debug(
                "harules: state_changed — entity=%s (condition, not self-caused → cycle only, no phantom flag)",
                entity_id,
            )
        self._hass.async_create_task(self._run_cycle())

    def _is_own_context(self, ctx: Any) -> bool:
        """True when a change was caused by HArules (a command or a hook run)."""
        if ctx is None:
            return False
        ids = (getattr(ctx, "id", None), getattr(ctx, "parent_id", None))
        return any(
            i is not None and (i in self._own_context_ids or i in self._hook_context_ids)
            for i in ids
        )

    def _freshly_touched_targets(self) -> set[str]:
        """Targets whose state changed since the last cycle, not by HArules.

        Home Assistant starts tasks eagerly, so a cycle can run inside the
        dispatch of another entity's state change — after a target's new state
        is written but before that target's own callback has marked it as
        changed (several template entities updating in one burst).  Reading
        ``last_updated`` makes override detection independent of callback
        order: the cycle that first sees the new state also sees it as a
        change, instead of enforcing it back as drift.
        """
        touched: set[str] = set()
        for entity_id in self._target_entities:
            state = self._hass.states.get(entity_id)
            updated = getattr(state, "last_updated", None) if state is not None else None
            if not isinstance(updated, datetime.datetime):
                continue
            seen = self._seen_updated.get(entity_id)
            self._seen_updated[entity_id] = updated
            if (
                seen is not None
                and updated != seen
                and not self._is_own_context(getattr(state, "context", None))
            ):
                touched.add(entity_id)
        return touched

    @callback
    def _on_ha_condition_change(self) -> None:
        """A condition evaluated by HA may have changed: run a cycle if it did.

        Like time boundaries, this is not a device event, so the cycle runs with
        allow_new_phantoms=False.
        """
        if self._ha_conditions.refresh():
            self._hass.async_create_task(self._run_cycle())

    @callback
    def _on_heartbeat(self, _now: Any) -> None:
        """Periodic reconciliation pass to catch silent device drift.

        Also evaluates every rule (safety net for incremental evaluation).
        """
        self._full_eval_next = True
        self._hass.async_create_task(self._run_cycle())

    @callback
    def _on_template_attribute_change(self, _event: Any) -> None:
        """A state attribute a template groups by changed: re-expand (debounced).

        Reloading template entities in HA changes every attribute at once —
        one re-expansion a second later covers them all.
        """
        if self._regroup_unsub is not None:
            return
        from homeassistant.helpers.event import async_call_later  # noqa: PLC0415

        @callback
        def _fire(_now: Any) -> None:
            self._regroup_unsub = None
            self._hass.async_create_task(self._reload_rules_only())

        self._regroup_unsub = async_call_later(self._hass, _REGROUP_DELAY, _fire)

    @callback
    def _on_registry_update(self, event: Any) -> None:
        """Re-expand label rules when entity labels or areas change."""
        self._hass.async_create_task(self._reload_rules_only())

    async def _handle_reload(self, call: Any) -> None:
        """Service handler for rules.reload — re-loads rules and re-subscribes.

        Called as a service (``call`` set) it first re-reads the integration
        settings from configuration.yaml; if they changed, the whole
        integration reloads instead (new engine) and this reload stops.
        The editor calls it with ``call=None`` (rules only).
        """
        if call is not None and self.settings_reloader is not None:
            try:
                if await self.settings_reloader():
                    return
            except Exception as exc:  # noqa: BLE001
                _LOGGER.error("harules: settings reload failed: %s", exc)
        _LOGGER.info("harules: reloading rules")
        async with self._cycle_lock:
            # Load new rules before cancelling subscriptions to minimise the gap
            # where state changes could be missed.
            await self._load_rules()
            await self.async_stop()
            self._after_rules_replaced()
        await self._run_cycle()
        if call is not None:
            _raise_on_unloaded_files(self._load_problems)

    async def _reload_rules_only(self) -> None:
        """Triggered by registry / attribute changes — re-expands, re-subscribes.

        Always re-subscribes: after HA has started this is the first
        subscription for engines with state-reading templates.
        """
        _LOGGER.debug("harules: registry or template attribute changed, re-expanding rules")
        async with self._cycle_lock:
            try:
                await self._load_rules()
            except Exception as exc:  # noqa: BLE001 — keep the previous rules
                _LOGGER.exception("harules: re-expanding rules failed: %s", exc)
            await self.async_stop()
            self._after_rules_replaced()
        await self._run_cycle()

    def _after_rules_replaced(self) -> None:
        """Reset/prune per-rule state after _load_rules, then re-subscribe.

        Hysteresis/timer state is kept for conditions that still exist unchanged
        (stable keys, see EntityCondition.key) — otherwise every Save in the
        editor ended "stay on 5 min after motion" holds at once.  Transition
        state of rules/entities that still exist is kept too: resetting it made every
        reload (e.g. each Save in the editor) re-fire on_activation for all active
        rules, re-run cancel_overrides_on_activate, and reset every "since"
        timestamp in the panel.
        """
        live_keys = {node.state_key() for r in self._rules for node in _iter_entity_conditions(r.condition)}
        self._hysteresis_state = {
            k: v for k, v in self._hysteresis_state.items() if k in live_keys
        }
        rule_ids = {r.id for r in self._rules}
        self._prev_active_rule_ids &= rule_ids
        self._rule_status_since = {
            k: v for k, v in self._rule_status_since.items() if k in rule_ids
        }
        self._entity_status_since = {
            k: v for k, v in self._entity_status_since.items() if k in self._target_entities
        }
        self._entity_winner_since = {
            k: v for k, v in self._entity_winner_since.items() if k in self._target_entities
        }
        self._seen_updated = {
            k: v for k, v in self._seen_updated.items() if k in self._target_entities
        }
        self._enforcement_failed &= self._target_entities
        self._sync_diagnostic_sensors()
        self._subscribe_state_changes()

    # -------------------------------------------------------------------------
    # Core evaluation cycle
    # -------------------------------------------------------------------------

    async def _run_cycle(self) -> None:
        """Run an evaluation cycle; never two at once.

        A cycle awaits service calls, so callbacks can request new cycles
        while one runs.  Running them in parallel lost overrides (a cycle that
        started earlier committed its stale phantom set last) and fired hooks
        twice.  Requests arriving during a cycle are coalesced into exactly one
        follow-up cycle.
        """
        if self._is_stopping():
            return
        if self._cycle_running:
            self._cycle_pending = True
            return
        self._cycle_running = True
        self._cycle_idle.clear()
        try:
            while not self._is_stopping():
                self._cycle_pending = False
                async with self._cycle_lock:
                    await self._run_cycle_once()
                if not self._cycle_pending:
                    break
        finally:
            self._cycle_running = False
            self._cycle_idle.set()

    async def async_cancel_overrides(self, entity_ids: Any, via: str) -> list[str]:
        """Hand entities back to their rules; return those that had an override.

        The overrides are cleared by the next cycle (fires ``on_resume`` with
        reason ``cleared``).  Returns once that cycle has finished, so the
        winning rule's commands have been sent.  Entities without an override
        are ignored.
        """
        removed = sorted({e for e in entity_ids if e in self._phantoms})
        if not removed:
            return []
        for entity_id in removed:
            self._cancel_requests[entity_id] = via
        _LOGGER.debug("harules: clearing overrides of %s (%s)", removed, via)
        await self._run_cycle()          # runs it, or queues a follow-up …
        await self._cycle_idle.wait()    # … that has finished once idle
        return removed

    async def _run_cycle_once(self) -> None:
        """Run one full evaluation pipeline against the current HA state."""
        from homeassistant.util import dt as dt_util  # noqa: PLC0415

        now = time.monotonic()
        local_dt: datetime.datetime | None = None
        try:
            local_dt = dt_util.now()
        except Exception:  # noqa: BLE001
            pass

        # --- 1. Snapshot current entity states ----------------------------------
        # Consume the state-change flag before any await so it stays consistent
        # even if multiple cycles run back-to-back.
        allow_all_new_phantoms = self._state_change_triggered
        self._state_change_triggered = False
        changed_targets = self._changed_targets | self._freshly_touched_targets()
        self._changed_targets = set()
        # Cleared overrides: only a change *after* the clear may create a new
        # one — not the change that led to it (a script's previous step).
        cleared = self._cancel_requests
        self._cancel_requests = {}
        changed_targets -= set(cleared)
        for eid in cleared:
            self._confirm_until.pop(eid, None)

        snapshot, condition_snapshot = self._build_snapshots()
        self._ha_conditions.refresh()  # results of conditions evaluated by HA
        _LOGGER.debug(
            "harules: cycle — override candidates=%s phantoms=%s snapshot=%s",
            "all" if allow_all_new_phantoms else sorted(changed_targets),
            list(self._phantoms.keys()),
            {eid: s.state for eid, s in snapshot.items()},
        )

        # --- 2. Arbitrate user rules only ---------------------------------------
        all_rule_priorities = [r.priority for r in self._rules]

        # Conditions are evaluated once per cycle — and only for rules that can
        # have changed: those reading an entity that changed, plus every
        # time-dependent rule.  Heartbeats and reloads evaluate everything.
        only = None if self._full_eval_next else self._rules_to_evaluate()
        self._full_eval_next = False
        self._changed_entities = set()
        self._rule_results, self._hysteresis_state = evaluate_rules(
            self._rules, condition_snapshot, self._hysteresis_state, now, local_dt,
            previous=self._rule_results, only=only,
            keep_while_unknown=self._keep_while_unknown,
        )
        all_active_rules = [r for r in self._rules if self._rule_results.get(r.id)]
        curr_active_rule_ids = {r.id for r in all_active_rules}
        base_intents = select_winners(all_active_rules)

        # --- 3b. Clear phantoms for rules with cancel_overrides_on_activate ----
        # When a rule newly activates and declares cancel_overrides_on_activate,
        # remove any existing phantom for each of its targets so the rule takes
        # effect immediately rather than being blocked by the phantom.
        newly_activating = curr_active_rule_ids - self._prev_active_rule_ids
        if newly_activating or cleared:
            working_phantoms = dict(self._phantoms)
            for eid in cleared:
                working_phantoms.pop(eid, None)
            for rule in self._rules:
                if rule.id in newly_activating and rule.cancel_overrides_on_activate:
                    for eid in rule.explicit_target_entity_ids():
                        working_phantoms.pop(eid, None)
        else:
            working_phantoms = self._phantoms

        # --- 4. Detect and advance phantom (override) state ---------------------
        new_phantoms = process_overrides(
            base_intents,
            snapshot,
            working_phantoms,
            now,
            all_rule_priorities=all_rule_priorities,
            confirm_until=self._confirm_until,
        )

        # Filter newly-created phantoms: only allow them when the cycle was
        # triggered by a non-self-caused state change.  Heartbeat, startup, and
        # reload cycles should enforce but must not invent new phantoms — a
        # phantom means "the user actively resisted the engine", which can only
        # be known by observing a device change the engine didn't make.
        # Existing and updated phantoms always pass through unchanged.
        _newly_created = set(new_phantoms) - set(working_phantoms)
        _not_touched = set() if allow_all_new_phantoms else _newly_created - changed_targets
        if _not_touched:
            # Only a device someone actually changed can be a manual override —
            # not every target that happens to differ (e.g. one whose last
            # command didn't take) when some *other* device was switched.
            _LOGGER.debug(
                "harules: deferring phantom creation for %s — no state change of its own",
                sorted(_not_touched),
            )
            new_phantoms = {eid: p for eid, p in new_phantoms.items() if eid not in _not_touched}
            _newly_created -= _not_touched

        # Even when allow_new_phantoms=True, suppress a new phantom if the entity
        # is still at the state the engine last intended for it.  This prevents
        # spurious overrides when a higher-priority rule deactivates and a device
        # keepalive races the enforcement cycle: the state has not changed since
        # the engine last set it, so it is a rule transition, not a manual override.
        if _newly_created:
            _engine_intended: set[str] = set()
            for eid in _newly_created:
                prev_intent = self._last_final_intents.get(eid)
                if prev_intent is not None:
                    entity = snapshot.get(eid)
                    if entity is not None and matches_intent(prev_intent.properties, entity):
                        _engine_intended.add(eid)
            if _engine_intended:
                _LOGGER.debug(
                    "harules: suppressing phantom for %s — entity at engine-intended state "
                    "from last cycle (rule transition, not manual override)",
                    sorted(_engine_intended),
                )
                new_phantoms = {eid: p for eid, p in new_phantoms.items() if eid not in _engine_intended}
                _newly_created -= _engine_intended

        # Suppress phantom if the last enforcement attempt for this entity failed.
        # A service-call failure means the device didn't change because the engine
        # couldn't reach it, not because the user manually overrode it.
        _pending_retry = _newly_created & self._enforcement_failed
        if _pending_retry:
            _LOGGER.debug(
                "harules: suppressing phantom for %s — last enforcement failed (will retry)",
                sorted(_pending_retry),
            )
            new_phantoms = {eid: p for eid, p in new_phantoms.items() if eid not in _pending_retry}
            _newly_created -= _pending_retry

        _new = set(new_phantoms) - set(working_phantoms)
        _removed = set(working_phantoms) - set(new_phantoms)
        _LOGGER.debug(
            "harules: phantoms — result=%s newly_created=%s deferred=%s removed=%s",
            list(new_phantoms.keys()),
            sorted(_new),
            sorted(_newly_created - _new),  # created by process_overrides but suppressed
            sorted(_removed),
        )

        # --- 5. Re-arbitrate including phantom rules ----------------------------
        phantom_rules = [make_phantom_rule(p) for p in new_phantoms.values()]
        final_intents = select_winners(all_active_rules + phantom_rules)

        # --- 6. Reconcile and dispatch service calls ----------------------------
        actions = reconcile(final_intents, snapshot, dry_run=self._dry_run)
        _LOGGER.debug(
            "harules: reconcile — %d actions: %s",
            len(actions),
            [(a.service, a.intent.entity_id) for a in actions],
        )
        failed_entity_ids: set[str] = set()
        succeeded_entity_ids: set[str] = set()
        self._recent_commands = {
            eid: c for eid, c in self._recent_commands.items()
            if now - c[2] < _RESEND_HOLDOFF_SECONDS
        }
        for action in actions:
            eid = action.intent.entity_id
            if eid not in snapshot:
                # Entity is unavailable — HA would silently drop the call without
                # raising, which the engine would misread as success.  Skip and
                # treat as failure so _enforcement_failed suppresses a spurious
                # phantom if the entity comes back at the wrong state.
                _LOGGER.debug(
                    "harules: skipping enforcement for %s — entity unavailable (not in snapshot)",
                    eid,
                )
                if eid not in self._enforcement_failed:
                    self._history.record(
                        eid, ENFORCED, service=action.service, rule=action.intent.rule.id,
                        ok=False, reason="unavailable",
                    )
                failed_entity_ids.add(eid)
                continue
            command = (action.service, repr(sorted(action.data.items())))
            fingerprint = _entity_fingerprint(snapshot[eid])
            recent = self._recent_commands.get(eid)
            if (
                not action.dry_run
                and recent is not None
                and recent[:2] == command
                and recent[3] == fingerprint
            ):
                _LOGGER.debug(
                    "harules: not resending %s to %s — sent %.0f s ago, entity unchanged since",
                    action.service, eid, now - recent[2],
                )
                continue
            ok = await self._execute_action(action)
            if ok and not action.dry_run:
                self._recent_commands[eid] = (*command, now, fingerprint)
            self._history.record(
                eid, ENFORCED,
                service=action.service,
                data={
                    k: ("***" if k in WRITE_ONLY_PROPERTIES else v)
                    for k, v in action.data.items() if k != "entity_id"
                },
                rule=action.intent.rule.id,
                ok=ok,
                dry_run=action.dry_run,
            )
            if ok:
                succeeded_entity_ids.add(eid)
            else:
                failed_entity_ids.add(eid)
        # A failure mark only holds while the entity hasn't reached its desired
        # state: one that came back (or changed) to it by itself no longer has a
        # failed command pending, so a later change of it is a real override.
        reached = {
            eid for eid in self._enforcement_failed - failed_entity_ids
            if eid in snapshot and (
                eid not in final_intents
                or matches_intent(final_intents[eid].properties, snapshot[eid])
            )
        }
        self._enforcement_failed -= succeeded_entity_ids | reached
        self._enforcement_failed |= failed_entity_ids

        # Apply enforced intent properties to the snapshot so diagnostics show
        # "ok" immediately after enforcement.  Only apply successful calls —
        # failed calls leave the device at its old state, and optimistically
        # patching the snapshot would cause the next cycle to misidentify the
        # mismatch as a manual override.
        successful_actions = [a for a in actions if a.intent.entity_id not in failed_entity_ids]
        if successful_actions and not self._dry_run:
            snapshot = _apply_intents_to_snapshot(snapshot, successful_actions)

        # --- 7. Detect hook events and dispatch hook service calls ---------------
        rules_by_id = {r.id: r for r in self._rules}
        hook_events = detect_hook_events(
            self._prev_active_rule_ids,
            curr_active_rule_ids,
            self._phantoms,
            new_phantoms,
            rules_by_id,
            final_intents,
            prev_winners=self._prev_winners,
            cleared=set(cleared),
        )
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        for ev in hook_events:
            if ev.kind == "resume" and ev.entity_id in self._confirm_until:
                ev.confirm_until = mono_to_iso(self._confirm_until[ev.entity_id], now, now_utc)
        # Runs start as background tasks — a hook can never block the cycle.
        await self._hook_runner.async_fire(hook_events)
        self._prev_winners = {eid: intent.rule.id for eid, intent in final_intents.items()}

        # --- 8. Advance mutable state -------------------------------------------
        self._record_phantom_history(working_phantoms, new_phantoms, now, cleared)
        self._phantoms = new_phantoms
        self._schedule_phantom_expiry_timer(new_phantoms)
        self._schedule_time_boundary_timer(self._rules, local_dt)

        # Track when each rule's active status last changed (for UI "since X ago" display).
        newly_deactivating = self._prev_active_rule_ids - curr_active_rule_ids
        for rule_id in (newly_activating | newly_deactivating):
            self._rule_status_since[rule_id] = now
        # Seed first-seen rules so they have a baseline timestamp.
        for rule in self._rules:
            if rule.id not in self._rule_status_since:
                self._rule_status_since[rule.id] = now

        self._prev_active_rule_ids = curr_active_rule_ids

        # --- 9. Build diagnostics and push to sensor entities -------------------
        records = build_all_diagnostics(
            final_intents, all_active_rules, new_phantoms, snapshot, now,
            target_entity_ids=self._target_entities,
        )

        # Track per-entity "since when" timestamps for status and winning rule.
        # Guard: only update when we have an in-memory previous record (prev is not None).
        # Without this, first cycle after a restart would overwrite restored timestamps
        # for every entity (because _last_diagnostic_records is empty after startup).
        prev_map = {r.entity_id: r for r in self._last_diagnostic_records}
        for rec in records:
            prev = prev_map.get(rec.entity_id)
            curr_status = rec.status
            curr_winner = rec.winner.rule_id if rec.winner else None
            prev_winner = (prev.winner.rule_id if prev.winner else None) if prev is not None else None
            if rec.entity_id not in self._entity_status_since:
                self._entity_status_since[rec.entity_id] = now
            elif prev is not None and curr_status != (prev.status):
                self._entity_status_since[rec.entity_id] = now
            if prev is not None and curr_status != prev.status:
                self._history.record(rec.entity_id, STATUS, **{"from": prev.status, "to": curr_status})
            if rec.entity_id not in self._entity_winner_since:
                self._entity_winner_since[rec.entity_id] = now
            elif prev is not None and curr_winner != prev_winner:
                self._entity_winner_since[rec.entity_id] = now
            if prev is not None and curr_winner != prev_winner:
                change: dict[str, Any] = {
                    "from": prev_winner,
                    "to": curr_winner,
                    "to_phantom": bool(rec.is_phantom_winner),
                }
                self._history.record(rec.entity_id, WINNER, **change)

        self._last_diagnostic_records = records
        self._last_final_intents = final_intents
        self._push_diagnostics(records, now, all_active_rules)

        # --- 10. Persist phantoms and since-timestamps ---------------------------
        await self._save_phantoms()
        await self._save_since_timestamps()
        self._schedule_history_save()

        # --- 11. Notify frontend subscribers ------------------------------------
        self._hass.bus.async_fire("harules_state_changed", {})

    def _record_phantom_history(
        self,
        working_phantoms: dict[str, PhantomState],
        new_phantoms: dict[str, PhantomState],
        now: float,
        cleared: dict[str, str] | None = None,
    ) -> None:
        """Log phantom creation / removal for the entity detail history."""
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        cleared = cleared or {}
        # Phantoms cleared by request or by a rule's cancel_overrides_on_activate
        # never reach working_phantoms, so compare against the pre-cycle set.
        for eid in set(self._phantoms) - set(working_phantoms):
            if eid in cleared:
                self._history.record(eid, OVERRIDE_CLEARED, via=cleared[eid])
            else:
                self._history.record(eid, OVERRIDE_ENDED, reason="cancelled_by_rule")
        for eid in set(working_phantoms) - set(new_phantoms):
            old = working_phantoms[eid]
            expired = old.expires_at is not None and old.expires_at <= now
            extra: dict[str, Any] = {}
            if expired and eid in self._confirm_until:
                extra["confirm_until"] = mono_to_iso(self._confirm_until[eid], now, now_utc)
            self._history.record(eid, OVERRIDE_ENDED, reason="expired" if expired else "ended", **extra)
        for eid in set(new_phantoms) - set(working_phantoms):
            p = new_phantoms[eid]
            self._history.record(
                eid, OVERRIDE_CREATED,
                overridden_rule=p.overridden_rule_id,
                properties={k: v.value for k, v in p.properties.items()},
                expires_at=mono_to_iso(p.expires_at, now, now_utc),
                confirmed=p.confirmed,
            )

    def _build_snapshots(self) -> tuple[dict[str, EntitySnapshot], dict[str, EntitySnapshot]]:
        """Read current HA states for all tracked entities.

        Returns (snapshot, condition_snapshot).  ``snapshot`` leaves out
        unavailable/unknown entities — override detection, reconciliation and
        diagnostics treat those as "not there".  ``condition_snapshot`` keeps
        them, so a condition can test for ``state: unavailable`` itself (the
        evaluator treats every other check on such an entity as unknown).
        """
        snapshot: dict[str, EntitySnapshot] = {}
        condition_snapshot: dict[str, EntitySnapshot] = {}
        for entity_id in self._tracked_entities:
            state = self._hass.states.get(entity_id)
            if state is None:
                continue
            entry = EntitySnapshot(state=state.state, attributes=dict(state.attributes))
            condition_snapshot[entity_id] = entry
            if state.state not in ("unavailable", "unknown"):
                snapshot[entity_id] = entry
        return snapshot, condition_snapshot

    async def _execute_action(self, action: ServiceCallAction) -> bool:
        domain, service = action.service.split(".", 1)
        if action.dry_run:
            _LOGGER.info(
                "harules: dry-run — would call %s.%s with %s",
                domain, service,
                {k: ("***" if k in WRITE_ONLY_PROPERTIES else v) for k, v in action.data.items()},
            )
            return True
        return await self._tracked_service_call(domain, service, action.data)

    async def _tracked_service_call(
        self, domain: str, service: str, data: dict[str, Any]
    ) -> bool:
        """Call an HA service and record its context ID to suppress self-caused events."""
        from homeassistant.core import Context  # noqa: PLC0415
        context = Context()
        self._own_context_ids.append(context.id)
        try:
            await self._hass.services.async_call(
                domain, service, data, blocking=True, context=context
            )
            return True
        except Exception as exc:  # noqa: BLE001
            _LOGGER.error("harules: service call %s.%s failed: %s", domain, service, exc)
            return False

    def _push_diagnostics(self, records: list[Any], now: float, active_rules: list[Rule]) -> None:
        """Update sensor entities with fresh diagnostic records."""
        active_count = len(active_rules)
        phantom_count = len(self._phantoms)
        rule_count = len(self._rules)

        if self._engine_sensor is not None:
            try:
                self._engine_sensor.update(
                    status="running",
                    rule_count=rule_count,
                    active_count=active_count,
                    phantom_count=phantom_count,
                    dry_run=self._dry_run,
                )
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("harules: engine sensor update failed: %s", exc)

        for record in records:
            sensor = self._diagnostic_sensors.get(record.entity_id)
            if sensor is not None:
                try:
                    sensor.update_record(record)
                except Exception as exc:  # noqa: BLE001
                    _LOGGER.debug(
                        "harules: diagnostic sensor update for %s failed: %s",
                        record.entity_id, exc,
                    )


# ---------------------------------------------------------------------------
# Internal helpers (module-level, not on the class)
# ---------------------------------------------------------------------------

def _resolve_cross_file_conflicts(
    rules: list[Rule], rules_dir: Path,
) -> tuple[list[Rule], dict[str, str], list[dict[str, str]]]:
    """Duplicate ids / priorities across rule files (within a file the loader rejects them).

    The *later* rule loses — by file name, then position in the file:
      * same id: it is not loaded at all (an id addresses state, history and
        links, so two cannot coexist) → returned in ``dropped``;
      * same finite priority: it stays loaded but disabled until the conflict
        is resolved → ``conflicts[rule_id] = message``.
    Each message names the other rule and its file.
    """
    def where(rule: Rule) -> str:
        if rule.source_file is None:
            return "?"
        try:
            return str(Path(rule.source_file).relative_to(rules_dir))
        except ValueError:
            return str(rule.source_file)

    kept: list[Rule] = []
    dropped: list[dict[str, str]] = []
    by_id: dict[str, Rule] = {}
    for rule in rules:
        first = by_id.get(rule.id)
        if first is not None:
            dropped.append({
                "rule_id": rule.id, "file": where(rule), "other_file": where(first),
                "message": (
                    f"rule id '{rule.id}' in {where(rule)} is already used in {where(first)} — "
                    "rename one of them; this rule is not loaded until then"
                ),
            })
            continue
        by_id[rule.id] = rule
        kept.append(rule)

    conflicts: dict[str, str] = {}
    by_priority: dict[float, Rule] = {}
    for rule in kept:
        if rule.is_infinity:
            continue
        first = by_priority.get(rule.priority)
        if first is None:
            by_priority[rule.priority] = rule
        else:
            conflicts[rule.id] = (
                f"priority {rule.priority:g} is also used by rule '{first.id}' ({where(first)}) — "
                "change one of them; this rule stays disabled until then"
            )
    return kept, conflicts, dropped


def _iter_entity_conditions(node: Any) -> Iterator[EntityCondition]:
    """All EntityCondition nodes of a condition tree."""
    from .models import AllCondition, AnyCondition, NotCondition  # noqa: PLC0415

    if isinstance(node, EntityCondition):
        yield node
    elif isinstance(node, (AllCondition, AnyCondition)):
        for child in node.children:
            yield from _iter_entity_conditions(child)
    elif isinstance(node, NotCondition):
        yield from _iter_entity_conditions(node.child)


# ---------------------------------------------------------------------------
def _device_make(dev_reg: Any, device: Any) -> dict[str, str | None]:
    """Manufacturer and model of a device; a child device reports its parent's.

    Child devices (``ChildDeviceEntry``) have no manufacturer or model of their
    own — reading them is deprecated and stops working in HA 2027.9.
    """
    seen: set[str] = set()
    while isinstance(parent_id := getattr(device, "parent_device_id", None), str):
        if parent_id in seen:
            return {"manufacturer": None, "model": None}
        seen.add(parent_id)
        device = dev_reg.async_get(parent_id)
        if device is None:
            return {"manufacturer": None, "model": None}
    return {
        "manufacturer": getattr(device, "manufacturer", None),
        "model": getattr(device, "model", None),
    }


# UI toggles — module functions so the WebSocket handler can use them
# ---------------------------------------------------------------------------

def apply_rule_toggles(engine: Any) -> None:
    """rule.enabled = file default, then the template's toggle, then the rule's own.

    ``engine._default_enabled`` holds the files' ``enabled:`` (captured at load);
    a rule in a priority conflict is always off.
    """
    disabled, enabled = engine._disabled_rule_ids, engine._enabled_rule_ids
    for rule in engine._rules:
        on = engine._default_enabled.get(rule.id, rule.enabled)
        tid = getattr(rule, "template_id", None)
        if tid in disabled:
            on = False
        elif tid in enabled:
            on = True
        if rule.id in disabled:
            on = False
        elif rule.id in enabled:
            on = True
        rule.enabled = on and rule.id not in engine._rule_conflicts


def set_rule_enabled(engine: Any, rule_id: str, enabled: bool) -> bool:
    """A UI toggle; False if there is no such rule or template.

    Remembered only where it differs from the default, by id — so it also holds
    for rules not loaded right now (an instance whose device is briefly gone).
    A template id switches the template: all its instances, also ones created
    later; it clears the instances' own toggles.  An instance's default is its
    template's state.  A rule disabled only by a priority conflict is never
    remembered: it comes back on once the conflict is resolved.
    """
    def remember(rid: str, on: bool, default: bool) -> None:
        engine._disabled_rule_ids.discard(rid)
        engine._enabled_rule_ids.discard(rid)
        if on != default:
            (engine._enabled_rule_ids if on else engine._disabled_rule_ids).add(rid)

    templates = {r.id: r for r in engine._raw_rules if getattr(r, "for_each", None) is not None}
    if rule_id in templates:
        prefix = f"{rule_id}__"
        engine._disabled_rule_ids -= {i for i in engine._disabled_rule_ids if i.startswith(prefix)}
        engine._enabled_rule_ids -= {i for i in engine._enabled_rule_ids if i.startswith(prefix)}
        remember(rule_id, enabled, templates[rule_id].enabled)
    else:
        rule = next((r for r in engine._rules if r.id == rule_id), None)
        if rule is None:
            return False
        default = engine._default_enabled.get(rule.id, True)
        tid = getattr(rule, "template_id", None)
        if tid in engine._disabled_rule_ids:
            default = False
        elif tid in engine._enabled_rule_ids:
            default = True
        remember(rule.id, enabled, default)
    apply_rule_toggles(engine)
    return True


# Re-expansion delay after a template attribute changed (coalesces bursts).
_REGROUP_DELAY = 1.0


def _attribute_change_filter(
    watch: dict[str, set[str] | None], *own_contexts: Any,
) -> Callable[[Any], bool]:
    """state_changed filter: a watched attribute of an entity in a watched
    domain differs between old and new state.  Changes HArules caused itself
    (context ids in ``own_contexts``) never count — its own enforcement must
    not rebuild the rules."""
    watch = dict(watch)

    @callback
    def _filter(event_data: Any) -> bool:
        data = event_data.data if hasattr(event_data, "data") else event_data
        domain = str(data.get("entity_id", "")).split(".", 1)[0]
        names = [n for n, domains in watch.items() if domains is None or domain in domains]
        if not names:
            return False
        new_state = data.get("new_state")
        ctx = getattr(new_state, "context", None)
        if ctx is not None and any(
            getattr(ctx, "id", None) in ids or getattr(ctx, "parent_id", None) in ids for ids in own_contexts
        ):
            return False
        old = getattr(data.get("old_state"), "attributes", None) or {}
        new = getattr(new_state, "attributes", None) or {}
        return any(old.get(n) != new.get(n) for n in names)

    return _filter


_EXPANSION_FIELDS = frozenset({
    "labels", "area_id", "device_id", "device_class", "original_device_class", "disabled_by",
    "hidden_by", "entity_category",
    "entity_id",  # a rename: rules must use the new id
})


@callback
def _label_relevant_registry_event(event_data: Any) -> bool:
    """Entity-registry changes that can change label / room expansion."""
    data = event_data.data if hasattr(event_data, "data") else event_data
    action = data.get("action")
    if action in ("create", "remove"):
        return True
    return action == "update" and bool(_EXPANSION_FIELDS & set(data.get("changes") or {}))


@callback
def _room_relevant_registry_event(event_data: Any) -> bool:
    """Device / area registry changes that can change per-room rules."""
    data = event_data.data if hasattr(event_data, "data") else event_data
    action = data.get("action")
    if action in ("create", "remove"):
        return True
    changes = data.get("changes")
    # area_registry_updated carries no "changes": any update counts.
    return action == "update" and (changes is None or bool({"area_id", "labels", "floor_id", "name", "name_by_user",
                                                            "manufacturer", "model"} & set(changes)))


def _raise_on_unloaded_files(problems: dict[str, list[str]]) -> None:
    """Fail the rules.reload action when rule files could not be loaded.

    The rules that did load are running; the action reports the files that
    did not (also raised as a repair issue).
    """
    failed = [*problems.get("rules_dir_missing", []), *problems.get("files_not_loaded", [])]
    if failed:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="reload_failed",
            translation_placeholders={"problems": "; ".join(failed)},
        )


def _merge_area_groups(groups: dict[str, Any], new: dict[str, Any], path: Path) -> dict[str, Any]:
    """Area groups from several rule files; a duplicate id or area keeps the first."""
    merged = dict(groups)
    used = {a: g.id for g in merged.values() for a in g.areas}
    for gid, group in new.items():
        clash = gid in merged or any(a in used for a in group.areas)
        if clash:
            _LOGGER.error(
                "harules: area group '%s' in %s is ignored — its id or one of its areas is already "
                "used by another area group", gid, path,
            )
            continue
        merged[gid] = group
        used.update({a: gid for a in group.areas})
    return merged


def _entity_fingerprint(entity: EntitySnapshot) -> str:
    """State plus attributes: any reported change of the entity changes it."""
    return repr((entity.state, sorted(entity.attributes.items())))


def _apply_intents_to_snapshot(
    snapshot: dict[str, "EntitySnapshot"],
    actions: "list[ServiceCallAction]",
) -> dict[str, "EntitySnapshot"]:
    """Return a snapshot with enforced entities updated to their intended state.

    Needed for async device integrations whose HA state doesn't update until
    after the service call returns.  Applies the intent's desired properties
    directly to the in-memory snapshot so diagnostics show "ok" right away.
    """
    from .override import _ATTR_ALIASES, _STATE_PROPERTIES  # noqa: PLC0415

    updated = dict(snapshot)
    for action in actions:
        entity_id = action.intent.entity_id
        entity = updated.get(entity_id)
        if entity is None:
            continue
        new_state = entity.state
        new_attrs = dict(entity.attributes)
        for prop_name, desired in action.intent.properties.items():
            if prop_name in _STATE_PROPERTIES:
                new_state = str(desired.value)
            else:
                new_attrs[_ATTR_ALIASES.get(prop_name, prop_name)] = desired.value
        updated[entity_id] = EntitySnapshot(state=new_state, attributes=new_attrs)
    return updated


def _collect_time_conditions(node: "Any") -> "list[Any]":
    """Recursively collect all TimeCondition nodes from a condition tree."""
    from .models import AllCondition, AnyCondition, NotCondition, TimeCondition  # noqa: PLC0415

    if isinstance(node, TimeCondition):
        return [node]
    if isinstance(node, (AllCondition, AnyCondition)):
        result = []
        for child in node.children:
            result.extend(_collect_time_conditions(child))
        return result
    if isinstance(node, NotCondition):
        return _collect_time_conditions(node.child)
    return []


def _secs_until_time_boundary(
    target: datetime.time,
    local_dt: datetime.datetime,
) -> float:
    """Return seconds until the next occurrence of the given HH:MM boundary.

    The target is always the start of a minute (seconds=0).  If that minute
    has already started today, the next occurrence is tomorrow.
    """
    target_dt = local_dt.replace(
        hour=target.hour, minute=target.minute, second=0, microsecond=0
    )
    if target_dt <= local_dt:
        target_dt += datetime.timedelta(days=1)
    # Via timestamps: subtracting two aware datetimes of the same zone uses wall
    # clock time and is off by an hour across a DST change.
    return target_dt.timestamp() - local_dt.timestamp()
