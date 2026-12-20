"""CME Globex session calendar in America/New_York (DST-safe) and UTC/SGT formatters."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc
SGT = ZoneInfo("Asia/Singapore")
_DAY_MAP = {"MON": 0, "TUE": 1, "WED": 2, "THU": 3, "FRI": 4, "SAT": 5, "SUN": 6}


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_sgt(dt: datetime) -> str:
    return dt.astimezone(SGT).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def _parse_hhmm(value: str) -> time:
    hh, mm = value.split(":", 1)
    return time(int(hh), int(mm))


def is_tradfi_session_open(dt_utc: datetime, calendar_cfg: dict) -> bool:
    """Return True if CME Globex equity/rate/FX/commodity futures are open at dt_utc.

    Canonical rules (America/New_York, handles EST/EDT automatically):
      - Weekly open:  Sunday 18:00 ET
      - Weekly close: Friday 17:00 ET
      - Daily pause:  17:00–18:00 ET (Monday–Thursday)
    """
    tz = ZoneInfo(calendar_cfg["canonical_timezone"])
    local = dt_utc.astimezone(tz)
    wd = local.weekday()  # Mon=0 .. Sun=6
    t = local.timetz().replace(tzinfo=None)

    open_wd = _DAY_MAP[calendar_cfg["weekly_open_local"]["day"]]
    open_t = _parse_hhmm(calendar_cfg["weekly_open_local"]["time"])
    close_wd = _DAY_MAP[calendar_cfg["weekly_close_local"]["day"]]
    close_t = _parse_hhmm(calendar_cfg["weekly_close_local"]["time"])
    maint_start = _parse_hhmm(calendar_cfg["daily_maintenance_break_local"]["start"])
    maint_end = _parse_hhmm(calendar_cfg["daily_maintenance_break_local"]["end"])

    # Saturday is always closed.
    if wd == 5:
        return False
    # Sunday before 18:00 ET is closed; 18:00 ET onward is open.
    if wd == open_wd:
        return t >= open_t
    # Friday at or after 17:00 ET is closed.
    if wd == close_wd and t >= close_t:
        return False
    # Monday–Thursday daily maintenance break (17:00–18:00 ET).
    if maint_start <= t < maint_end:
        return False
    return True


def next_reopen_check_utc(dt_utc: datetime, calendar_cfg: dict, delay_minutes: int = 30) -> datetime:
    """Return the UTC timestamp for reopen verification (default: +30m after next Sunday 18:00 ET open)."""
    tz = ZoneInfo(calendar_cfg["canonical_timezone"])
    local = dt_utc.astimezone(tz)
    open_wd = _DAY_MAP[calendar_cfg["weekly_open_local"]["day"]]
    open_t = _parse_hhmm(calendar_cfg["weekly_open_local"]["time"])

    # Daily maintenance break Mon–Thu -> reopen is today at 18:00 ET + delay.
    maint_start = _parse_hhmm(calendar_cfg["daily_maintenance_break_local"]["start"])
    maint_end = _parse_hhmm(calendar_cfg["daily_maintenance_break_local"]["end"])
    t = local.timetz().replace(tzinfo=None)
    if local.weekday() in (0, 1, 2, 3) and maint_start <= t < maint_end:
        reopen_local = datetime.combine(local.date(), maint_end, tzinfo=tz)
        return (reopen_local + timedelta(minutes=delay_minutes)).astimezone(UTC)

    # Weekend -> next Sunday 18:00 ET + delay.
    days_ahead = (open_wd - local.weekday()) % 7
    target_date = local.date() + timedelta(days=days_ahead)
    reopen_local = datetime.combine(target_date, open_t, tzinfo=tz)
    if reopen_local <= local:
        reopen_local = datetime.combine(target_date + timedelta(days=7), open_t, tzinfo=tz)
    return (reopen_local + timedelta(minutes=delay_minutes)).astimezone(UTC)
