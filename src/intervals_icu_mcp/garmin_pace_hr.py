"""Heart rate for pace: was an easy run's heart rate usual for the pace it was run at?

Each easy run gets one figure, its average heart rate at a common speed:

    figure = average heart rate - beats_per_kmh x speed in km/h

The result is the run's figure minus the average figure of the easy runs in the days
before it: beats above (+) or below (-) usual. Method and limits are in
docs/heart-rate-for-pace.md. This module is arithmetic only; the tool that fetches the
runs is ``garmin_get_heart_rate_for_pace``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

BEATS_PER_KMH = 7.5
MAX_EASY_HR = 150
COMPARE_DAYS = 14
MIN_RUNS = 2
MIN_MINUTES = 18
MARATHON_M = 42_000

INDOOR = frozenset({"treadmill_running", "indoor_running", "virtual_run"})
OUTDOOR = frozenset({"running", "street_running", "track_running"})

# Names that mean a harder session, whatever else the name says.
_HARD = re.compile(
    r"progression|interval|tempo|threshold|fartlek|sprint|speed|repeat|vo2|time trial"
    r"|(?:marathon|race|goal) pace|\b(?:hmp|mrp|mp)\b",
    re.IGNORECASE,
)
# Names that mean a test or a race, unless the name also says the run was easy.
_TEST_OR_RACE = re.compile(r"\b(?:test|race|marathon|5k|10k)\b", re.IGNORECASE)
_EASY = re.compile(r"\b(?:easy|recovery|long)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Run:
    """One easy run with a usable heart rate."""

    activity_id: int
    name: str
    start: datetime
    surface: str
    average_hr: float
    speed_kmh: float

    def figure(self, beats_per_kmh: float) -> float:
        return self.average_hr - beats_per_kmh * self.speed_kmh


@dataclass(frozen=True)
class Skipped:
    """A run left out, and why."""

    activity_id: int
    name: str
    start: datetime
    reason: str


@dataclass(frozen=True)
class Comparison:
    """How one run compares with the easy runs before it."""

    run: Run
    earlier: list[Run]
    same_surface: bool
    difference_bpm: float | None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        return None
    return float(value)


def _type_key(activity: dict[str, Any], field: str) -> str:
    value = activity.get(field)
    key = cast(dict[str, Any], value).get("typeKey") if isinstance(value, dict) else None
    return key if isinstance(key, str) else ""


def read_run(activity: dict[str, Any], max_easy_hr: float = MAX_EASY_HR) -> Run | Skipped | None:
    """Turn a Garmin activity summary into an easy run, or say why it was left out.

    None means the record has no ID or start time.
    """
    activity_id = activity.get("activityId")
    try:
        start = datetime.fromisoformat(str(activity.get("startTimeLocal")))
    except ValueError:
        return None
    if not isinstance(activity_id, int):
        return None
    name = str(activity.get("activityName") or "")

    def skip(reason: str) -> Skipped:
        return Skipped(activity_id, name, start, reason)

    kind = _type_key(activity, "activityType")
    if kind not in INDOOR and kind not in OUTDOOR:
        return skip("trail or other kind of run")
    if _type_key(activity, "eventType") == "race":
        return skip("race")
    if (_number(activity.get("distance")) or 0) >= MARATHON_M:
        return skip("marathon distance or longer")
    if _HARD.search(name):
        return skip("named as a harder session")
    if _TEST_OR_RACE.search(name) and not _EASY.search(name):
        return skip("named as a test or race")
    if (_number(activity.get("duration")) or 0) < MIN_MINUTES * 60:
        return skip(f"under {MIN_MINUTES} minutes")
    heart_rate = _number(activity.get("averageHR"))
    speed = _number(activity.get("avgGradeAdjustedSpeed")) or _number(activity.get("averageSpeed"))
    if heart_rate is None or speed is None:
        return skip("no heart rate or speed")
    if heart_rate > max_easy_hr:
        return skip(
            f"average heart rate {heart_rate:.0f} is over {max_easy_hr:.0f}: "
            "not an easy run, or a bad reading"
        )
    surface = "treadmill" if kind in INDOOR else "outdoor"
    return Run(activity_id, name, start, surface, heart_rate, speed * 3.6)


def compare(
    run: Run,
    runs: Iterable[Run],
    beats_per_kmh: float = BEATS_PER_KMH,
    days: int = COMPARE_DAYS,
) -> Comparison:
    """Compare a run with the easy runs in the days before it.

    Uses runs on the same surface when there are enough of them, otherwise all of them.
    ``difference_bpm`` is None when there are too few either way.
    """
    earliest = run.start - timedelta(days=days)
    earlier = [r for r in runs if earliest <= r.start < run.start]
    alike = [r for r in earlier if r.surface == run.surface]
    same_surface = len(alike) >= MIN_RUNS
    if same_surface:
        earlier = alike
    if len(earlier) < MIN_RUNS:
        return Comparison(run, earlier, all(r.surface == run.surface for r in earlier), None)
    usual = sum(r.figure(beats_per_kmh) for r in earlier) / len(earlier)
    return Comparison(run, earlier, same_surface, run.figure(beats_per_kmh) - usual)
