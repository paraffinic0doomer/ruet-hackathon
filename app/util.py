"""Small shared helpers: timestamps, strict type checks, dotted-path lookup."""
from __future__ import annotations

import re
from datetime import date, datetime

TS_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})\+06:00$")
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")

MISSING = object()  # sentinel for "fact is missing"


def parse_ts(s) -> datetime | None:
    """Parse 'YYYY-MM-DDTHH:MM:SS+06:00' strictly. Returns naive Dhaka-local datetime or None."""
    if not isinstance(s, str):
        return None
    m = TS_RE.match(s)
    if not m:
        return None
    try:
        return datetime(*(int(x) for x in m.groups()))
    except ValueError:
        return None


def parse_date(s) -> date | None:
    if not isinstance(s, str):
        return None
    m = DATE_RE.match(s)
    if not m:
        return None
    try:
        return date(*(int(x) for x in m.groups()))
    except ValueError:
        return None


def epoch(dt: datetime) -> int:
    """Seconds since an arbitrary epoch (all times share the +06:00 offset)."""
    return int((dt - datetime(1970, 1, 1)).total_seconds())


def is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def is_str(v) -> bool:
    return isinstance(v, str)


def is_bool(v) -> bool:
    return isinstance(v, bool)


def get_path(obj, path: str):
    """Dotted path lookup. Returns MISSING if absent or null."""
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return MISSING
    if cur is None:
        return MISSING
    return cur
