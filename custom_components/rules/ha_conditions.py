"""Conditions evaluated by Home Assistant's own condition code.

HArules evaluates ``state``, ``numeric_state``, ``time`` and ``and``/``or``/
``not`` itself (it needs their values for timing and hysteresis).  Every other
condition — ``sun``, ``zone``, ``template``, ``device``, conditions provided by
integrations, ``numeric_state`` with ``value_template``, ``time`` with entity-
valued ``after``/``before`` — is parsed into an ``HACondition`` leaf and
evaluated here with ``homeassistant.helpers.condition``, exactly as an
automation would evaluate it.

Before every engine cycle ``refresh()`` writes each leaf's ``result``; the
pure evaluator then reads it.  Re-evaluation triggers:

* entities named in the condition are tracked by the engine like any other
  condition entity (state changes start a cycle);
* HA's own change tracking where the HA version offers it
  (``ConditionChecker.async_track_changes``);
* ``template`` conditions: ``async_track_template_result`` (reacts to every
  entity the template reads, and to ``now()``);
* a poll every minute while any checker needs polling (time-dependent types
  such as ``sun``; every checker on HA versions without change tracking).

Change callbacks and polls start a cycle only when a result actually changed.
Works with both the older plain-callable checkers and the newer
``ConditionChecker`` objects (which must be unloaded).
"""
from __future__ import annotations

import datetime
import logging
from collections.abc import Callable, Iterator
from typing import Any

from homeassistant.core import HomeAssistant, callback

from .models import AllCondition, AnyCondition, ConditionNode, HACondition, NotCondition, Rule

_LOGGER = logging.getLogger(__name__)

POLL_INTERVAL = datetime.timedelta(minutes=1)


def iter_ha_conditions(node: ConditionNode | None) -> Iterator[HACondition]:
    """All HACondition leaves of a condition tree."""
    if node is None:
        return
    if isinstance(node, HACondition):
        yield node
    elif isinstance(node, (AllCondition, AnyCondition)):
        for child in node.children:
            yield from iter_ha_conditions(child)
    elif isinstance(node, NotCondition):
        yield from iter_ha_conditions(node.child)


def _describe(node: HACondition) -> str:
    return node.config.get("alias") or node.kind


async def _async_build_checker(hass: HomeAssistant, node: HACondition) -> Any:
    """Validate the config with HA and build its checker (raises on error)."""
    from homeassistant.helpers import condition as ha_condition  # noqa: PLC0415

    config = await ha_condition.async_validate_condition_config(hass, dict(node.config))
    return await ha_condition.async_from_config(hass, config)


def _unload(checker: Any) -> None:
    unload = getattr(checker, "async_unload", None)
    if callable(unload):
        try:
            unload()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("harules: unloading a condition checker failed", exc_info=True)


async def async_validate_rule_conditions(hass: HomeAssistant, rule: Rule) -> list[str]:
    """HA's validation of every delegated condition of one rule (editor save)."""
    errors: list[str] = []
    for node in iter_ha_conditions(rule.condition):
        try:
            _unload(await _async_build_checker(hass, node))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"condition '{_describe(node)}': {exc}")
    return errors


class HAConditionManager:
    """Owns the HA checkers of all delegated conditions of the loaded rules."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._checkers: dict[int, Any] = {}       # id(node) → checker
        self._nodes: list[HACondition] = []
        self._errors: dict[int, str] = {}         # last evaluation error per node (log once)
        self._unsubs: list[Callable[[], None]] = []
        self._generation = 0  # bumped by async_untrack (see async_track)

    @property
    def active(self) -> bool:
        return bool(self._nodes)

    async def async_prepare(self, rules: list[Rule]) -> list[str]:
        """(Re)build checkers for all rules; return load errors.

        A condition HA rejects gets no checker: its result stays unknown, so
        its rule can never become active by mistake.
        """
        self.async_unload()
        errors: list[str] = []
        for rule in rules:
            for node in iter_ha_conditions(rule.condition):
                self._nodes.append(node)
                node.result = None
                try:
                    self._checkers[id(node)] = await _async_build_checker(self._hass, node)
                except Exception as exc:  # noqa: BLE001
                    errors.append(
                        f"rule '{rule.id}': condition '{_describe(node)}' is invalid and "
                        f"counts as unknown (rule stays inactive): {exc}"
                    )
        return errors

    def refresh(self) -> bool:
        """Evaluate every checker into its node; True if any result changed."""
        changed = False
        for node in self._nodes:
            checker = self._checkers.get(id(node))
            result: bool | None = None
            if checker is not None:
                try:
                    value = checker(self._hass, {})
                    result = None if value is None else bool(value)
                    self._errors.pop(id(node), None)
                except Exception as exc:  # noqa: BLE001
                    message = str(exc)
                    if self._errors.get(id(node)) != message:
                        _LOGGER.warning(
                            "harules: condition '%s' could not be evaluated (unknown): %s",
                            _describe(node), message,
                        )
                    self._errors[id(node)] = message
            if result != node.result:
                changed = True
            node.result = result
        return changed

    async def async_track(self, on_change: Callable[[], None]) -> None:
        """Subscribe to everything that can change a delegated condition's result.

        Runs as a task (the engine's subscribe step is synchronous); if
        ``async_untrack`` happens while it awaits, the subscriptions made here
        are dropped instead of leaking (generation check).
        """
        self.async_untrack()
        generation = self._generation
        if not self._nodes:
            return
        from homeassistant.helpers.event import (  # noqa: PLC0415
            async_track_time_interval,
        )

        need_poll = False
        for node in self._nodes:
            checker = self._checkers.get(id(node))
            if checker is None:
                continue
            track = getattr(checker, "async_track_changes", None)
            if callable(track):
                try:
                    unsub = await track(on_change)  # await first: _unsubs may be replaced meanwhile
                    self._unsubs.append(unsub)
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("harules: change tracking failed for %s", node.kind, exc_info=True)
                    need_poll = True
                if getattr(checker, "needs_polling", True):
                    need_poll = True
            else:
                need_poll = True  # older HA: plain callable without change tracking
            if node.kind == "template" and isinstance(node.config.get("value_template"), str):
                self._track_template(node.config["value_template"], on_change)

        if need_poll:
            # @callback: HA runs plain functions in a worker thread, where
            # on_change could not start a cycle.
            @callback
            def _poll(_now: Any) -> None:
                on_change()

            self._unsubs.append(async_track_time_interval(self._hass, _poll, POLL_INTERVAL))
        if generation != self._generation:  # untracked meanwhile → drop ours
            self.async_untrack()

    def _track_template(self, template_str: str, on_change: Callable[[], None]) -> None:
        from homeassistant.helpers.event import (  # noqa: PLC0415
            TrackTemplate,
            async_track_template_result,
        )
        from homeassistant.helpers.template import Template  # noqa: PLC0415

        @callback
        def _template_changed(*_args: Any) -> None:
            on_change()

        try:
            info = async_track_template_result(
                self._hass,
                [TrackTemplate(Template(template_str, self._hass), None)],
                _template_changed,
            )
            self._unsubs.append(info.async_remove)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("harules: template tracking failed", exc_info=True)

    def async_untrack(self) -> None:
        self._generation += 1
        for unsub in self._unsubs:
            try:
                unsub()
            except Exception:  # noqa: BLE001
                pass
        self._unsubs = []

    def async_unload(self) -> None:
        """Stop tracking and release all checkers."""
        self.async_untrack()
        for checker in self._checkers.values():
            _unload(checker)
        self._checkers = {}
        self._nodes = []
        self._errors = {}
