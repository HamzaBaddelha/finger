from datetime import datetime, time, timedelta, timezone

# Saudi Arabia is UTC+03:00 year-round. Fixed offset also works on Windows
# without an operating-system timezone database or a tzdata dependency.
RIYADH = timezone(timedelta(hours=3), "Asia/Riyadh")
TIMES = {"check_in": time(9, 30), "check_out": time(18, 0)}
WINDOW_SECONDS = 120


def decision(action, now, skip_dates=frozenset()):
    if action not in TIMES:
        raise ValueError("Unknown attendance action")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("An aware datetime is required")
    local = now.astimezone(RIYADH)
    target = datetime.combine(local.date(), TIMES[action], RIYADH)
    if local.weekday() == 4:
        return "friday", local
    if local.date() in skip_dates:
        return "day_off", local
    if not 0 <= (local - target).total_seconds() < WINDOW_SECONDS:
        return "outside_window", local
    return None, local


def source_event_id(action, local):
    # Stable integer for each daily event of this single-employee software source.
    return local.strftime("%Y%m%d") + ("01" if action == "check_in" else "02")
