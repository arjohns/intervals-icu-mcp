"""Estimate Garmin's Training Readiness score from Personal API data.

Garmin's Personal API has no Training Readiness endpoint, but it serves most of what
the score is built from. This module holds the arithmetic, with no network calls, so
it can be tested on its own:

- ``recovery_minutes_from_zip`` reads the recovery time the watch stores in a recorded
  activity's FIT file (message 140, field 9; Garmin does not document either).
- ``load_state`` rebuilds Garmin's acute and chronic load from daily training load.
- ``estimate`` combines them with sleep and HRV into a 1-100 score and says how many
  points each part took off.

The coefficients are a fit, not Garmin's formula. They come from one athlete's account
export (2023-09 to 2026-05) and were tested on the 161 mornings that followed. See
docs/garmin-readiness.md for the method, the results and the known weak spots.
"""

from __future__ import annotations

import io
import struct
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from statistics import median
from typing import Any

# Load: each day keeps a share of the day before, plus a weekly-scaled share of its own.
ACUTE_ALPHA = 0.19
CHRONIC_ALPHA = 0.04
CHRONIC_FLOOR = 200.0
# 0.96 ** 180 leaves under 0.1% of the starting value, so a cold start does not matter.
LOAD_HISTORY_DAYS = 180

HRV_BASELINE_DAYS = 60
HRV_BASELINE_MIN_DAYS = 20

# Garmin caps recovery time at four days.
RECOVERY_LOOKBACK_DAYS = 4

BASE_SCORE = 92.67
SLEEP_BELOW_80 = 1.03
SLEEP_BELOW_60 = 0.39
HISTORY_BELOW_75 = 1.0
RECOVERY_FIRST_24H = 0.72
RECOVERY_NEXT_48H = 1.12
HRV_BELOW_BASELINE = 1.47
LOAD_RATIO_HALF_TO_ONE = 30.33
LOAD_RATIO_ABOVE_ONE = 8.63

# Garmin's published bands for the score.
LEVELS: tuple[tuple[int, str], ...] = (
    (95, "PRIME"),
    (75, "HIGH"),
    (50, "MODERATE"),
    (25, "LOW"),
    (1, "POOR"),
)

# --------------------------------------------------------------------------- FIT file

_FIRSTBEAT_MESSAGE = 140
_RECOVERY_FIELD = 9
_MAX_FIT_BYTES = 64 * 1024 * 1024

_Definition = tuple[int, bool, list[tuple[int, int]], int]


def recovery_minutes_from_fit(content: bytes) -> int | None:
    """Return the recovery time, in minutes, stored in a FIT activity, or None.

    Walks the records and reads only the one message needed, which is much faster than
    decoding a whole activity. The value is the recovery time left when the activity
    ended, including what earlier sessions still owed.
    """
    if len(content) < 14 or content[8:12] != b".FIT":
        return None
    position = content[0]
    end = min(position + int(struct.unpack("<I", content[4:8])[0]), len(content))
    definitions: dict[int, _Definition] = {}
    found: int | None = None
    try:
        while position < end:
            header = content[position]
            position += 1
            compressed = bool(header & 0x80)
            local = (header >> 5) & 0x03 if compressed else header & 0x0F
            if not compressed and header & 0x40:
                big_endian = content[position + 1] == 1
                order = "big" if big_endian else "little"
                message = int.from_bytes(content[position + 2 : position + 4], order)
                count = content[position + 4]
                position += 5
                fields = [
                    (content[position + 3 * i], content[position + 3 * i + 1]) for i in range(count)
                ]
                position += 3 * count
                size = sum(width for _, width in fields)
                if header & 0x20:  # developer fields
                    extra = content[position]
                    position += 1
                    size += sum(content[position + 3 * i + 1] for i in range(extra))
                    position += 3 * extra
                definitions[local] = (message, big_endian, fields, size)
                continue
            message, big_endian, fields, size = definitions[local]
            if message == _FIRSTBEAT_MESSAGE:
                offset = position
                for number, width in fields:
                    if number == _RECOVERY_FIELD:
                        raw = content[offset : offset + width]
                        value = int.from_bytes(raw, "big" if big_endian else "little")
                        if len(raw) == width and value != (1 << (8 * width)) - 1:
                            found = value
                    offset += width
            position += size
    except (IndexError, KeyError):
        return found  # truncated file: keep what was read
    return found


def recovery_minutes_from_zip(content: bytes) -> int | None:
    """Return the recovery time in Garmin's original-file download (a ZIP), or None."""
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            for info in archive.infolist():
                if info.filename.lower().endswith(".fit") and info.file_size <= _MAX_FIT_BYTES:
                    minutes = recovery_minutes_from_fit(archive.read(info))
                    if minutes is not None:
                        return minutes
    except zipfile.BadZipFile:
        return None
    return None


# --------------------------------------------------------------------------- load


def daily_loads(activities: Sequence[Mapping[str, Any]]) -> dict[date, float]:
    """Sum training load by local start date, for sessions a Garmin device recorded.

    Copies sent by other services (Peloton, for example) are left out: the same session
    is usually on the watch too, and would count twice.
    """
    totals: dict[date, float] = {}
    for activity in activities:
        load = activity.get("activityTrainingLoad")
        start = str(activity.get("startTimeLocal") or "")[:10]
        if not is_device_recorded(activity) or not isinstance(load, int | float) or not start:
            continue
        day = date.fromisoformat(start)
        totals[day] = totals.get(day, 0.0) + float(load)
    return totals


def is_device_recorded(activity: Mapping[str, Any]) -> bool:
    return str(activity.get("manufacturer") or "GARMIN").upper() == "GARMIN"


def load_state(loads: Mapping[date, float], morning: date) -> tuple[float, float]:
    """Return (acute, chronic) load as they stand at wake-up on a morning."""
    acute = chronic = 0.0
    for back in range(LOAD_HISTORY_DAYS, 0, -1):
        load = loads.get(morning - timedelta(days=back), 0.0)
        acute = acute * (1 - ACUTE_ALPHA) + 7 * ACUTE_ALPHA * load
        chronic = chronic * (1 - CHRONIC_ALPHA) + 7 * CHRONIC_ALPHA * load
    return acute * (1 - ACUTE_ALPHA), max(chronic * (1 - CHRONIC_ALPHA), CHRONIC_FLOOR)


# --------------------------------------------------------------------------- score


@dataclass(frozen=True)
class ReadinessInputs:
    """What the estimate needs. None means unknown: that part takes nothing off."""

    sleep_score: float
    sleep_score_1_night_before: float | None
    sleep_score_2_nights_before: float | None
    recovery_hours: float | None
    hrv_weekly_avg: float | None
    hrv_baseline: float | None
    acute_load: float
    chronic_load: float


def hrv_baseline(weekly_averages: Sequence[float]) -> float | None:
    """Median of the daily 7-day averages, or None with too little history."""
    if len(weekly_averages) < HRV_BASELINE_MIN_DAYS:
        return None
    return float(median(weekly_averages))


def _between(value: float, low: float, high: float) -> float:
    return min(max(value - low, 0.0), high - low)


def estimate(inputs: ReadinessInputs) -> tuple[int, dict[str, float]]:
    """Return the estimated score (1-100) and the points each part took off."""
    sleep = SLEEP_BELOW_80 * max(0.0, 80 - inputs.sleep_score) + SLEEP_BELOW_60 * max(
        0.0, 60 - inputs.sleep_score
    )
    one, two = inputs.sleep_score_1_night_before, inputs.sleep_score_2_nights_before
    if one is None and two is None:
        history = 0.0
    else:
        blend = 0.65 * (one if one is not None else two or 0.0) + 0.35 * (
            two if two is not None else one or 0.0
        )
        history = HISTORY_BELOW_75 * max(0.0, 75 - blend)
    hours = inputs.recovery_hours or 0.0
    recovery = RECOVERY_FIRST_24H * _between(hours, 0, 24) + RECOVERY_NEXT_48H * _between(
        hours, 24, 72
    )
    hrv = 0.0
    if inputs.hrv_weekly_avg is not None and inputs.hrv_baseline is not None:
        hrv = HRV_BELOW_BASELINE * max(0.0, inputs.hrv_baseline - inputs.hrv_weekly_avg)
    ratio = inputs.acute_load / inputs.chronic_load
    load = LOAD_RATIO_HALF_TO_ONE * _between(ratio, 0.5, 1.0) + LOAD_RATIO_ABOVE_ONE * max(
        0.0, ratio - 1.0
    )
    points = {
        "last_night_sleep": sleep,
        "sleep_history": history,
        "recovery_time": recovery,
        "hrv": hrv,
        "training_load": load,
    }
    score = round(min(max(BASE_SCORE - sum(points.values()), 1.0), 100.0))
    return score, {name: round(value, 1) for name, value in points.items()}


def level(score: int) -> str:
    """Garmin's name for the band a score falls in."""
    return next(name for floor, name in LEVELS if score >= floor)
