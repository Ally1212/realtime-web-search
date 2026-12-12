"""Retry-After parsing shared by Collector and Consumer transports."""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math


def retry_after_seconds(value, *, now=None, default=0):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return default
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        try:
            target = parsedate_to_datetime(str(value))
            seconds = (target - (now or datetime.now(timezone.utc))).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return default
    if not math.isfinite(seconds) or seconds < 0:
        return default
    return min(86400, seconds)
