"""Tests for the Training Readiness estimate: FIT reading, load, score and the tool."""

import io
import json
import struct
import time
import zipfile
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import respx

from intervals_icu_mcp import garmin_client
from intervals_icu_mcp import garmin_readiness as r
from intervals_icu_mcp.auth import ICUConfig
from intervals_icu_mcp.garmin_client import TOKEN_PATH
from intervals_icu_mcp.tools import garmin as g

BASE = "https://personal.connectapi.garmin.com"
MORNING = date(2026, 3, 10)
WOKE = datetime(2026, 3, 10, 11, 0, tzinfo=UTC)


def fit_file(minutes: int = 1106, *, big_endian: bool = False, developer: bool = False) -> bytes:
    """A minimal FIT file: one other message, then message 140 with a recovery time."""
    e = ">" if big_endian else "<"
    arch = 1 if big_endian else 0
    body = struct.pack(f"{e}BBBHB", 0x40, 0, arch, 20, 1) + bytes([3, 1, 2])
    body += bytes([0x00, 120])  # a heart rate record
    body += bytes([0x80, 121])  # the same, with a compressed timestamp header
    header = 0x61 if developer else 0x41
    body += struct.pack(f"{e}BBBHB", header, 0, arch, 140, 2) + bytes([4, 1, 2, 9, 2, 0x84])
    if developer:
        body += bytes([1, 0, 1, 0])
    body += bytes([0x01, 26]) + struct.pack(f"{e}H", minutes) + (b"\x07" if developer else b"")
    return struct.pack("<BBHI4sH", 14, 0x20, 0, len(body), b".FIT", 0) + body + b"\0\0"


def fit_zip(content: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("1_ACTIVITY.fit", content)
    return buffer.getvalue()


class TestRecoveryTime:
    @pytest.mark.parametrize("big_endian", [False, True])
    @pytest.mark.parametrize("developer", [False, True])
    def test_reads_message_140(self, big_endian, developer):
        content = fit_file(big_endian=big_endian, developer=developer)
        assert r.recovery_minutes_from_zip(fit_zip(content)) == 1106

    def test_invalid_marker_is_unknown(self):
        assert r.recovery_minutes_from_fit(fit_file(0xFFFF)) is None

    def test_zero_is_not_unknown(self):
        assert r.recovery_minutes_from_fit(fit_file(0)) == 0

    def test_unreadable_files(self):
        assert r.recovery_minutes_from_zip(b"not a zip") is None
        assert r.recovery_minutes_from_fit(b"short") is None
        assert r.recovery_minutes_from_fit(fit_file()[:20]) is None


class TestLoad:
    def test_steady_load_settles_at_a_week(self):
        loads = {MORNING - timedelta(days=i): 100.0 for i in range(1, r.LOAD_HISTORY_DAYS + 1)}
        acute, chronic = r.load_state(loads, MORNING)
        # 700 a week, less the one day of decay before wake-up.
        assert acute == pytest.approx(700 * 0.81, rel=0.001)
        assert chronic == pytest.approx(700 * 0.96, rel=0.001)

    def test_no_training_uses_the_chronic_floor(self):
        assert r.load_state({}, MORNING) == (0.0, 200.0)

    def test_copies_from_other_services_are_left_out(self):
        day = "2026-03-09 07:00:00"
        loads = r.daily_loads(
            [
                {"startTimeLocal": day, "activityTrainingLoad": 80.0, "manufacturer": "GARMIN"},
                {"startTimeLocal": day, "activityTrainingLoad": 20.0},
                {"startTimeLocal": day, "activityTrainingLoad": 40.0, "manufacturer": "PELOTON"},
                {"startTimeLocal": day, "manufacturer": "GARMIN"},
            ]
        )
        assert loads == {date(2026, 3, 9): 100.0}


def inputs(**changes: float | None) -> r.ReadinessInputs:
    values: dict = {
        "sleep_score": 85,
        "sleep_score_1_night_before": 85,
        "sleep_score_2_nights_before": 85,
        "recovery_hours": 0,
        "hrv_weekly_avg": 50,
        "hrv_baseline": 50,
        "acute_load": 100,
        "chronic_load": 400,
    }
    return r.ReadinessInputs(**{**values, **changes})


class TestScore:
    def test_nothing_taken_off(self):
        score, points = r.estimate(inputs())
        assert score == 93
        assert set(points.values()) == {0.0}

    @pytest.mark.parametrize(
        ("changes", "part", "expected"),
        [
            ({"sleep_score": 50}, "last_night_sleep", 34.8),
            ({"sleep_score_1_night_before": 55}, "sleep_history", 9.5),
            ({"recovery_hours": 12}, "recovery_time", 8.6),
            ({"recovery_hours": 34}, "recovery_time", 28.5),
            ({"hrv_weekly_avg": 45}, "hrv", 7.3),
            ({"acute_load": 300}, "training_load", 7.6),
            ({"acute_load": 600}, "training_load", 19.5),
        ],
    )
    def test_each_part(self, changes, part, expected):
        score, points = r.estimate(inputs(**changes))
        assert points[part] == pytest.approx(expected, abs=0.1)
        assert score == round(92.67 - points[part])

    def test_unknown_parts_take_nothing_off(self):
        score, _ = r.estimate(
            inputs(
                recovery_hours=None,
                hrv_baseline=None,
                sleep_score_1_night_before=None,
                sleep_score_2_nights_before=None,
            )
        )
        assert score == 93

    def test_never_under_one(self):
        score, _ = r.estimate(inputs(sleep_score=30, recovery_hours=90))
        assert (score, r.level(score)) == (1, "POOR")

    @pytest.mark.parametrize(
        ("score", "name"),
        [(95, "PRIME"), (94, "HIGH"), (74, "MODERATE"), (49, "LOW"), (24, "POOR")],
    )
    def test_levels(self, score, name):
        assert r.level(score) == name

    def test_hrv_baseline_needs_history(self):
        assert r.hrv_baseline([50.0] * 19) is None
        assert r.hrv_baseline([50.0] * 20) == 50.0


def night(day: date, score: int) -> dict:
    woke = datetime.combine(day, WOKE.timetz())
    return {
        "calendarDate": day.isoformat(),
        "sleepEndTimestampGMT": int(woke.timestamp() * 1000),
        "sleepScores": {"overall": {"value": score}},
    }


RUN = {
    "activityId": 7,
    "startTimeLocal": "2026-03-09 18:00:00",
    "startTimeGMT": "2026-03-09 22:00:00",
    "elapsedDuration": 3600.0,
    "activityTrainingLoad": 100.0,
    "manufacturer": "GARMIN",
}


@pytest.fixture
def ctx():
    mock_ctx = MagicMock()
    mock_ctx.get_state = AsyncMock(
        return_value=ICUConfig(
            intervals_icu_api_key="test",
            intervals_icu_athlete_id="i123456",
            garmin_personal_api_key="GCDC_test-key",
        )
    )
    return mock_ctx


@pytest.fixture
def garmin():
    garmin_client.clear_token_cache()
    with respx.mock(base_url=BASE, assert_all_called=False) as router:
        router.post(TOKEN_PATH).mock(return_value=httpx.Response(200, text=f"a.{time.time()}.b"))
        router.get("/sleep-service/sleep/dailySleepSummariesByDate").mock(
            return_value=httpx.Response(
                200, json=[night(MORNING - timedelta(days=i), 70) for i in range(3)]
            )
        )
        router.get(url__regex=r".*/hrv-service/hrv/daily/.*").mock(
            return_value=httpx.Response(
                200,
                json={
                    "hrvSummaries": [
                        {
                            "calendarDate": (MORNING - timedelta(days=i)).isoformat(),
                            "weeklyAvg": 48 if i == 0 else 50,
                        }
                        for i in range(60)
                    ]
                },
            )
        )
        router.get("/activitylist-service/activities/search/activities").mock(
            return_value=httpx.Response(200, json=[RUN])
        )
        router.get("/download-service/files/activity/7").mock(
            return_value=httpx.Response(200, content=fit_zip(fit_file(18 * 60)))
        )
        yield router
    garmin_client.clear_token_cache()


async def estimate(ctx) -> dict:
    return json.loads(await g.garmin_estimate_training_readiness(date=MORNING.isoformat(), ctx=ctx))


class TestTool:
    async def test_estimate(self, ctx, garmin):
        result = await estimate(ctx)
        data = result["data"]
        # The run ended at 23:00 and wake-up was 11:00: 12 of its 18 hours had passed.
        assert data["inputs"]["recovery_hours_at_wake"] == 6.0
        assert data["inputs"]["hrv_baseline_ms"] == 50
        assert data["inputs"]["acute_load"] == 108
        assert data["points_off"] == {
            "last_night_sleep": 10.3,
            "sleep_history": 5.0,
            "recovery_time": 4.3,
            "hrv": 2.9,
            "training_load": 1.2,
        }
        assert (data["estimated_score"], data["level"]) == (69, "MODERATE")
        assert "missing" not in result["metadata"]

    async def test_no_sleep_yet(self, ctx, garmin):
        garmin.get("/sleep-service/sleep/dailySleepSummariesByDate").mock(
            return_value=httpx.Response(200, json=[night(MORNING - timedelta(days=1), 70)])
        )
        result = await estimate(ctx)
        assert result["data"] == {"found": False}
        assert "synced" in result["metadata"]["message"]

    async def test_unreadable_recovery_time_is_reported(self, ctx, garmin):
        garmin.get("/download-service/files/activity/7").mock(return_value=httpx.Response(404))
        result = await estimate(ctx)
        assert result["metadata"]["missing"] == ["recovery_time"]
        assert result["data"]["points_off"]["recovery_time"] == 0.0

    async def test_no_recent_session_means_recovered(self, ctx, garmin):
        garmin.get("/activitylist-service/activities/search/activities").mock(
            return_value=httpx.Response(200, json=[])
        )
        result = await estimate(ctx)
        assert result["data"]["inputs"]["recovery_hours_at_wake"] == 0.0
        assert "missing" not in result["metadata"]

    async def test_reads_every_page_of_activities(self, ctx, garmin):
        route = garmin.get("/activitylist-service/activities/search/activities").mock(
            side_effect=[
                httpx.Response(200, json=[RUN] * 100),
                httpx.Response(200, json=[RUN]),
            ]
        )
        await estimate(ctx)
        assert [c.request.url.params["start"] for c in route.calls] == ["0", "100"]

    async def test_api_error(self, ctx, garmin):
        garmin.get("/sleep-service/sleep/dailySleepSummariesByDate").mock(
            return_value=httpx.Response(429)
        )
        assert (await estimate(ctx))["error"]["type"] == "api_error"

    async def test_bad_date(self, ctx):
        result = json.loads(await g.garmin_estimate_training_readiness(date="today", ctx=ctx))
        assert result["error"]["type"] == "validation_error"
