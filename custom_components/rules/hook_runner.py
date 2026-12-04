"""Run lifecycle hooks with Home Assistant's own script engine.

Each hook is a normal HA action sequence (the same syntax as an automation's
``actions:``).  This module

* validates hooks with HA's action schema (``cv.SCRIPT_SCHEMA`` +
  ``async_validate_actions_config``) — at rule load and on editor save;
* runs each hook through ``homeassistant.helpers.script.Script`` as a
  background task, so a hook (e.g. with a 20-minute ``delay``) can never
  block the evaluation cycle;
* keeps one run per (rule, hook, entity) and stops it when the opposite event
  fires (win ↔ lose, activation ↔ deactivation, override ↔ resume), honouring
  the hook's ``cancel_on``.  Re-firing the same hook restarts it;
* registers each run's ``Context`` id for the run's whole lifetime so device
  changes made by a hook are recognised as self-caused (not as a manual
  override), even after a long delay;
* skips execution in dry-run mode.

Event detection and template variables live in hooks.py (pure Python).
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Callable

from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .hooks import CANCEL_PAIRS, RULE_LEVEL_KINDS, HookEvent, hook_variables, rule_hooks, select_hook
from .models import Hook, Rule

_LOGGER = logging.getLogger(__name__)

RunKey = tuple[str, str, "str | None"]  # (rule_id, kind, entity_id or None)


async def async_validate_hook(hass: HomeAssistant, hook: Hook) -> list[dict[str, Any]]:
    """Validate a hook's actions exactly like HA validates automation actions.

    Returns the validated (compiled) action list.  Raises vol.Invalid or
    HomeAssistantError with HA's own error message on invalid input.
    """
    from homeassistant.helpers import config_validation as cv  # noqa: PLC0415
    from homeassistant.helpers.script import async_validate_actions_config  # noqa: PLC0415

    return await async_validate_actions_config(hass, cv.SCRIPT_SCHEMA(hook.actions))


async def async_validate_rule_hooks(hass: HomeAssistant, rule: Rule) -> list[str]:
    """Validate all hooks of one rule; return human-readable error strings."""
    errors: list[str] = []
    for kind, hook in rule_hooks(rule).items():
        try:
            await async_validate_hook(hass, hook)
        except Exception as exc:  # noqa: BLE001 — vol.Invalid, HomeAssistantError, …
            errors.append(f"on_{kind}: {exc}")
    return errors


@dataclass
class _Run:
    script: Any
    hook: Hook
    event: HookEvent
    entity_ids: list[str]
    stop_reason: str | None = None
    task: Any = None


class HookRunner:
    """Owns all running hook scripts of one engine."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        dry_run: bool = False,
        own_contexts: set[str] | None = None,
        record: Callable[..., None] | None = None,
    ) -> None:
        self._hass = hass
        self._dry_run = dry_run
        self._own_contexts = own_contexts if own_contexts is not None else set()
        self._record = record or (lambda entity_ids, **data: None)
        self._compiled: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._runs: dict[RunKey, _Run] = {}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def async_prepare(self, rules: list[Rule]) -> list[str]:
        """Validate/compile the hooks of a freshly loaded rule set.

        Runs of rules that no longer exist are stopped; runs of rules that
        still exist keep running (a save in the editor must not kill a
        pending reminder).  Returns error strings for invalid hooks — those
        hooks are skipped, the rule itself is still enforced.
        """
        compiled: dict[tuple[str, str], list[dict[str, Any]]] = {}
        errors: list[str] = []
        for rule in rules:
            for kind, hook in rule_hooks(rule).items():
                try:
                    compiled[(rule.id, kind)] = await async_validate_hook(self._hass, hook)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"rule '{rule.id}' on_{kind}: {exc}")
        self._compiled = compiled

        rule_ids = {r.id for r in rules}
        for key, run in list(self._runs.items()):
            if key[0] not in rule_ids:
                await self._stop(run, "rule removed")
        return errors

    async def async_stop_all(self) -> None:
        """Stop every running hook (integration unload)."""
        for run in list(self._runs.values()):
            await self._stop(run, "shutdown")

    def running_keys(self) -> set[RunKey]:
        return {k for k, r in self._runs.items() if _is_running(r)}

    # ------------------------------------------------------------------
    # Firing
    # ------------------------------------------------------------------

    async def async_fire(self, events: list[HookEvent]) -> None:
        """Process one cycle's hook events: cancel opposites, start runs."""
        for event in events:
            entity_key = None if event.kind in RULE_LEVEL_KINDS else event.entity_id

            opposite = CANCEL_PAIRS.get(event.kind)
            if opposite is not None:
                run = self._runs.get((event.rule.id, opposite, entity_key))
                if run is not None and _is_running(run) and run.hook.cancelled_by(event.reason):
                    await self._stop(run, f"{event.kind}" + (f" ({event.reason})" if event.reason else ""))

            hook = select_hook(event.rule, event.kind)
            if hook is None:
                continue
            compiled = self._compiled.get((event.rule.id, event.kind))
            if compiled is None:
                continue  # invalid hook — reported at load time

            entity_ids = (
                sorted(event.rule.explicit_target_entity_ids())
                if entity_key is None else [entity_key]
            )
            if self._dry_run:
                _LOGGER.info(
                    "harules: dry-run — would run on_%s of rule '%s'%s",
                    event.kind, event.rule.id, f" for {entity_key}" if entity_key else "",
                )
                self._record(entity_ids, hook=event.kind, rule=event.rule.id,
                             status="dry_run", reason=event.reason)
                continue

            key: RunKey = (event.rule.id, event.kind, entity_key)
            existing = self._runs.get(key)
            if existing is not None and _is_running(existing):
                await self._stop(existing, "restarted")
            self._start(key, event, hook, compiled, entity_ids)

    def _start(
        self,
        key: RunKey,
        event: HookEvent,
        hook: Hook,
        compiled: list[dict[str, Any]],
        entity_ids: list[str],
    ) -> None:
        from homeassistant.core import Context  # noqa: PLC0415
        from homeassistant.helpers.script import Script  # noqa: PLC0415

        label = f"HArules {event.rule.name}: on_{event.kind}"
        if key[2]:
            label += f" ({key[2]})"
        script = Script(
            self._hass, compiled, label, DOMAIN,
            script_mode="single", logger=_LOGGER,
        )
        context = Context()
        run = _Run(script=script, hook=hook, event=event, entity_ids=entity_ids)
        self._runs[key] = run
        self._own_contexts.add(context.id)
        run.task = self._hass.async_create_background_task(
            self._execute(key, run, hook_variables(event), context), label,
        )

    async def _execute(self, key: RunKey, run: _Run, variables: dict[str, Any], context: Any) -> None:
        ev = run.event
        self._record(run.entity_ids, hook=ev.kind, rule=ev.rule.id, status="started", reason=ev.reason)
        status = "finished"
        error: str | None = None
        try:
            if not run.stop_reason:  # may have been cancelled before the task started
                await run.script.async_run(run_variables=variables, context=context)
            if run.stop_reason:
                status = "cancelled"
        except asyncio.CancelledError:
            status = "cancelled"
            run.stop_reason = run.stop_reason or "shutdown"
            raise
        except Exception as exc:  # noqa: BLE001
            status = "failed"
            error = f"{type(exc).__name__}: {exc}"
            _LOGGER.error("harules: on_%s hook of rule '%s' failed: %s", ev.kind, ev.rule.id, error)
        finally:
            self._own_contexts.discard(context.id)
            if self._runs.get(key) is run:
                del self._runs[key]
            data: dict[str, Any] = {"hook": ev.kind, "rule": ev.rule.id, "status": status}
            if run.stop_reason:
                data["cancelled_by"] = run.stop_reason
            if error:
                data["error"] = error
            self._record(run.entity_ids, **data)

    async def _stop(self, run: _Run, reason: str) -> None:
        if not _is_running(run):
            return
        run.stop_reason = reason
        try:
            await run.script.async_stop()
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("harules: could not stop hook: %s", exc)


def _is_running(run: _Run) -> bool:
    """A run counts as running until its background task has finished."""
    task = run.task
    if task is not None and hasattr(task, "done"):
        return not task.done()
    return bool(getattr(run.script, "is_running", False))
