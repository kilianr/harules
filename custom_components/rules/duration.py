"""Duration string parser.

Accepts two formats:

  HA-native  HH:MM or HH:MM:SS  e.g. "00:02:00", "1:30:00", "0:05"
  Unit-based NUMBER UNIT        e.g. "2min", "1.5h", "30s", "1d"

Both formats return a float number of seconds.
"""
from __future__ import annotations

import re

# HA-native: optional leading hours (any width), then :MM, then optional :SS.
_HHMMSS = re.compile(r"^(\d+):(\d{2})(?::(\d{2}))?$")

_UNITS: dict[str, float] = {
    "days": 86400.0,
    "day": 86400.0,
    "hrs": 3600.0,
    "hr": 3600.0,
    "min": 60.0,
    "sec": 1.0,
    "m": 60.0,
    "h": 3600.0,
    "s": 1.0,
    "d": 86400.0,
}

_UNIT_PATTERN = re.compile(
    r"^(\d+(?:\.\d+)?)\s*("
    + "|".join(sorted(_UNITS, key=len, reverse=True))
    + r")$"
)


def parse_duration(s: str) -> float:
    """Return the number of seconds represented by a duration string.

    Accepts an optional leading sign ('+' or '-'), then either:
      HA-native  HH:MM or HH:MM:SS  e.g. "00:02:00", "-0:30:00"
      Unit-based NUMBER UNIT        e.g. "2min", "-30min", "+1.5h"

    Returns a negative float for strings with a '-' prefix.
    Raises ValueError for anything unparseable.
    """
    s = s.strip()
    negative = False
    if s.startswith('-'):
        negative = True
        s = s[1:].strip()
    elif s.startswith('+'):
        s = s[1:].strip()

    m = _HHMMSS.match(s)
    if m:
        hours = int(m.group(1))
        minutes = int(m.group(2))
        seconds = int(m.group(3)) if m.group(3) is not None else 0
        if minutes > 59 or seconds > 59:
            raise ValueError(
                f"Cannot parse duration {s!r}: minutes and seconds must be 0–59."
            )
        result = hours * 3600.0 + minutes * 60.0 + seconds
        return -result if negative else result

    m = _UNIT_PATTERN.match(s)
    if m:
        result = float(m.group(1)) * _UNITS[m.group(2)]
        return -result if negative else result

    raise ValueError(
        f"Cannot parse duration {s!r}. "
        "Expected 'HH:MM', 'HH:MM:SS', or a number with a unit (e.g. '30s', '2min', '1.5h', '1d'). "
        "Prefix with '-' or '+' for a signed duration."
    )
