"""Version format helpers for mdkit and step implementations."""

from __future__ import annotations

import re
from datetime import datetime

from mdkit.exceptions import ConfigError


_VERSION_RE = re.compile(r"^(\d{2})\.(\d{4})\.([1-9]\d*)$")


def validate_version(value: str, label: str = "version") -> str:
    """Validate ``YY.MMDD.N`` and return the original value."""
    match = _VERSION_RE.match(str(value or ""))
    if not match:
        raise ConfigError(
            "%s 格式必须为 YY.MMDD.N（例如 26.1210.1）: %r"
            % (label, value)
        )
    year, month_day, _sequence = match.groups()
    try:
        datetime.strptime(year + month_day, "%y%m%d")
    except ValueError:
        raise ConfigError("%s 包含无效日期: %r" % (label, value))
    return str(value)


def today_version(sequence: int = 1) -> str:
    if sequence < 1:
        raise ValueError("version sequence must be >= 1")
    return "%s.%d" % (datetime.now().strftime("%y.%m%d"), sequence)
