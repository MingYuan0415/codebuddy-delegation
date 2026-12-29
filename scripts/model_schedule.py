"""Select a CodeBuddy model using the weekday tariff in Beijing time."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from common import DEEPSEEK, KIMI, MODELS

BEIJING = ZoneInfo("Asia/Shanghai")
PEAK_HOURS = ((9, 12), (14, 18))
SUGGESTIONS = dict(
    algorithm=KIMI,
    tool=KIMI,
    test=KIMI,
    mock=KIMI,
    module=DEEPSEEK,
    refactor=DEEPSEEK,
    data=DEEPSEEK,
    regression=KIMI,
    implementation=DEEPSEEK,
    docs=None,
    other=None,
)


def suggest(kind, selected, samples):
    suggested = SUGGESTIONS[kind]
    return dict(
        kind=kind,
        model=suggested or selected,
        source="kind_heuristic" if suggested else "selected_model",
        samples=samples,
    )


def preview_time(text):
    """Accept an ISO local time or a timestamp with an explicit UTC offset."""
    if (
        len(text) < 16
        or text[10] not in " T"
        or text[13] != ":"
        or not text[11:13].isdigit()
        or int(text[11:13]) > 23
    ):
        raise ValueError("Expected YYYY-MM-DDTHH:MM with optional UTC offset")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    stamp = datetime.fromisoformat(text)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=BEIJING)
    try:
        local = stamp.astimezone(BEIJING)
    except OverflowError as error:
        raise ValueError("Timestamp outside supported range") from error
    return local


def window(now):
    """Find the current period and the first strictly later transition."""
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    while True:
        if day.weekday() < 5:
            for start, end in PEAK_HOURS:
                if now < day.replace(hour=start):
                    return "off_peak", day.replace(hour=start)
                if now < day.replace(hour=end):
                    return "peak", day.replace(hour=end)
        try:
            day += timedelta(days=1)
        except OverflowError as error:
            raise ValueError("Timestamp has no representable next period") from error


def choose(settings, explicit=None, *, previous=None, at=None):
    """Re-evaluate scheduled retries. Preserve explicit and legacy task choices."""
    now = preview_time(at) if at is not None else datetime.now(BEIJING)
    period, transition = window(now)
    if explicit:
        model, source = explicit, "explicit"
    elif previous and previous.get("model_source", "explicit") == "explicit":
        model, source = previous["requested_model"], "explicit"
    elif settings.get("model_policy", "schedule") == "fixed":
        model, source = settings["model"], "fixed"
    else:
        model, source = (KIMI if period == "peak" else DEEPSEEK), "schedule"
    if model not in MODELS:
        raise ValueError("Unknown CodeBuddy model")
    return dict(
        model=model,
        source=source,
        period=period,
        timezone=BEIJING.key,
        selected_at=now.isoformat(timespec="seconds"),
        next_switch=transition.isoformat(timespec="minutes") if source == "schedule" else None,
    )
