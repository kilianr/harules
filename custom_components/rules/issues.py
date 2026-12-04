"""Repair issues for problems in the rule files (Settings → Repairs).

Every rule load collects its problems per category; ``async_update_issues``
then raises one repair issue per category that has problems and deletes the
issues of categories that have none, so fixing a file and reloading clears
the issue.  The problems are also logged where they are found (engine.py).
"""
from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN

# Category → severity.  The category is also the issue id and translation key.
ISSUE_SEVERITY: dict[str, ir.IssueSeverity] = {
    "rules_dir_missing": ir.IssueSeverity.ERROR,
    "files_not_loaded": ir.IssueSeverity.ERROR,
    "invalid_rules": ir.IssueSeverity.ERROR,
    "rule_conflicts": ir.IssueSeverity.WARNING,
    "rule_warnings": ir.IssueSeverity.WARNING,
}

# Longer lists are cut; the log has all of them.
_MAX_LISTED = 15


def format_problems(problems: list[str]) -> str:
    """Markdown list of *problems* for an issue description."""
    lines = [f"- {p}" for p in problems[:_MAX_LISTED]]
    if len(problems) > _MAX_LISTED:
        lines.append(f"- … and {len(problems) - _MAX_LISTED} more (see the log)")
    return "\n".join(lines)


def async_update_issues(hass: HomeAssistant, problems: dict[str, list[str]]) -> None:
    """Raise an issue for each category with problems, delete the others."""
    for category, severity in ISSUE_SEVERITY.items():
        found = problems.get(category) or []
        if not found:
            ir.async_delete_issue(hass, DOMAIN, category)
            continue
        ir.async_create_issue(
            hass,
            DOMAIN,
            category,
            is_fixable=False,
            is_persistent=False,
            severity=severity,
            translation_key=category,
            translation_placeholders={"problems": format_problems(found)},
        )


def async_clear_issues(hass: HomeAssistant) -> None:
    """Delete every HArules issue (the integration was removed)."""
    for category in ISSUE_SEVERITY:
        ir.async_delete_issue(hass, DOMAIN, category)
