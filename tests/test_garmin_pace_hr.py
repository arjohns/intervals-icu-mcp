"""Tests for heart rate for pace: which runs count, the comparison and the tool."""

import json
import time
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import respx

from intervals_icu_mcp import garmin_client
from intervals_icu_mcp import garmin_pace_hr as p
from intervals_icu_mcp.auth import ICUConfig
from intervals_icu_mcp.garmin_client import TOKEN_PATH
from intervals_icu_mcp.tools.garmin import garmin_get_heart_rate_for_pace

BASE = "https://personal.connectapi.garmin.com"
SEARCH = "/activitylist-service/activities/search/activities"


def activity(activity_id=1, day="2026-03-10", hr=130, kmh=10.0, **changes):
    record = {
        "activityId": activity_id,
        "activityName": "Easy run",
        "startTimeLocal": f"{day} 07:00:00",
        "activityType": {"typeKey": "running"},
        "eventType": {"typeKey": "uncategorized"},
        "distance": 6000.0,
        "duration": 2160.0,
        "averageHR": hr,
        "averageSpeed": kmh / 3.6,
        "avgGradeAdjustedSpeed": None,
    }
    return {**record, **changes}


def late_start(**changes):
    """A 3.5 mi treadmill run whose watch recorded only the last 24:20.

    The saved time and distance were edited to the whole run; the heart rate and the splits
    still cover the recording.
    """
    record = activity(
        2,
        "2026-12-12",
        hr=139,
        activityName="Treadmill Running",
        activityType={"typeKey": "treadmill_running"},
        distance=5648.8,
        duration=1792.0,
        elapsedDuration=1459.816,
        movingDuration=1458.25,
        averageSpeed=3.15223,
        splitSummaries=[
            {"splitType": "INTERVAL_ACTIVE", "duration": 1459.816, "distance": 4797.82},
            {"splitType": "RWD_RUN", "duration": 1459.665, "distance": 4797.82},
        ],
    )
    return {**record, **changes}


def run(activity_id, day, hr, kmh=10.0, surface="outdoor"):
    return p.Run(activity_id, "Easy", datetime.fromisoformat(day), surface, hr, kmh)


class TestWhichRunsCount:
    @pytest.mark.parametrize(
        "name",
        [
            "Easy run",
            "W4 Easy 4.25 mi + strides",
            "Recovery 6 mi",
            "Long run 18 mi",
            "Easy run 2 mi (post-marathon)",
            "Easy 3 mi (calf test)",
            "Town Running",
            "Temple Running",
            "",
        ],
    )
    def test_easy_names_count(self, name):
        assert isinstance(p.read_run(activity(activityName=name)), p.Run)

    @pytest.mark.parametrize(
        "name",
        [
            "W4 Progression 4 mi",
            "RCI2 (Cruise Intervals Run)",
            "Aerobic Endurance With MRP Finish",
            "Long run with marathon pace finish",
            "Easy run with 2 mi tempo",
            "Fitness Test",
            "5K race",
            "VO2max 5x3 min",
        ],
    )
    def test_harder_names_are_left_out(self, name):
        assert isinstance(p.read_run(activity(activityName=name)), p.Skipped)

    @pytest.mark.parametrize(
        ("changes", "reason"),
        [
            ({"activityType": {"typeKey": "trail_running"}}, "trail"),
            ({"activityType": None}, "trail"),
            ({"eventType": {"typeKey": "race"}}, "race"),
            ({"distance": 43000.0}, "marathon"),
            ({"duration": 900.0}, "under 18"),
            ({"averageHR": None}, "no heart rate"),
            ({"averageSpeed": 0}, "no heart rate or speed"),
            ({"averageHR": 164}, "164 is over 150"),
        ],
    )
    def test_reasons(self, changes, reason):
        read = p.read_run(activity(**changes))
        assert isinstance(read, p.Skipped)
        assert reason in read.reason

    @pytest.mark.parametrize("changes", [{"activityId": None}, {"startTimeLocal": None}])
    def test_unidentified_record_is_ignored(self, changes):
        assert p.read_run(activity(**changes)) is None

    def test_grade_adjusted_speed_wins(self):
        read = p.read_run(activity(avgGradeAdjustedSpeed=3.0))
        assert isinstance(read, p.Run)
        assert read.speed_kmh == pytest.approx(10.8)


class TestEditedRuns:
    def test_pace_comes_from_the_recorded_laps(self):
        read = p.read_run(late_start())
        assert isinstance(read, p.Run)
        assert read.speed_kmh == pytest.approx(11.83, abs=0.005)  # 11.35 as saved

    def test_lap_types_are_added_up(self):
        splits = [
            {"splitType": "INTERVAL_WARMUP", "duration": 300.0, "distance": 800.0},
            {"splitType": "INTERVAL_ACTIVE", "duration": 1150.0, "distance": 3550.0},
        ]
        read = p.read_run(late_start(splitSummaries=splits))
        assert isinstance(read, p.Run)
        assert read.speed_kmh == pytest.approx(4350 / 1450 * 3.6)

    @pytest.mark.parametrize(
        "splits",
        [
            None,
            [],
            ["unexpected"],
            [{"splitType": "RWD_RUN", "duration": 1459.665, "distance": 4797.82}],
            [{"splitType": "INTERVAL_ACTIVE", "duration": 1459.816}],
            [{"splitType": "INTERVAL_ACTIVE", "duration": 700.0, "distance": 2300.0}],
            [{"splitType": "INTERVAL_ACTIVE", "duration": 1792.0, "distance": 5648.8}],
        ],
        ids=["missing", "none", "malformed", "not-laps", "no-distance", "partial", "edited-too"],
    )
    def test_left_out_without_usable_laps(self, splits):
        read = p.read_run(late_start(splitSummaries=splits))
        assert isinstance(read, p.Skipped)
        assert "edited" in read.reason

    def test_minimum_time_applies_to_the_recording(self):
        read = p.read_run(late_start(elapsedDuration=900.0))
        assert isinstance(read, p.Skipped)
        assert "under 18" in read.reason

    @pytest.mark.parametrize("elapsed", [2160.0, 2400.0, None])
    def test_paused_run_is_not_edited(self, elapsed):
        read = p.read_run(activity(elapsedDuration=elapsed, movingDuration=2000.0))
        assert isinstance(read, p.Run)
        assert read.speed_kmh == pytest.approx(10.0)


class TestCompare:
    def test_pace_is_taken_into_account(self):
        # 1 km/h faster at 7.5 beats more is exactly usual.
        today = run(3, "2026-03-10", 137.5, 11.0)
        earlier = [run(1, "2026-03-05", 130), run(2, "2026-03-07", 130)]
        assert p.compare(today, earlier).difference_bpm == pytest.approx(0)

    def test_only_runs_in_the_window_before_it(self):
        today = run(9, "2026-03-20", 135)
        others = [
            run(1, "2026-03-05", 100),  # 15 days before
            run(2, "2026-03-06", 130),  # 14 days before
            run(3, "2026-03-18", 130),
            run(4, "2026-03-21", 100),  # after
            today,
        ]
        result = p.compare(today, others)
        assert [r.activity_id for r in result.earlier] == [2, 3]
        assert result.difference_bpm == pytest.approx(5)

    def test_same_surface_preferred_when_there_are_two(self):
        today = run(9, "2026-03-10", 130, surface="treadmill")
        others = [
            run(1, "2026-03-04", 133, surface="treadmill"),
            run(2, "2026-03-05", 133, surface="treadmill"),
            run(3, "2026-03-06", 150),
        ]
        result = p.compare(today, others)
        assert result.same_surface
        assert result.difference_bpm == pytest.approx(-3)

    def test_surfaces_mixed_when_there_are_not(self):
        today = run(9, "2026-03-10", 130, surface="treadmill")
        others = [run(1, "2026-03-04", 132, surface="treadmill"), run(2, "2026-03-05", 134)]
        result = p.compare(today, others)
        assert not result.same_surface
        assert result.difference_bpm == pytest.approx(-3)

    def test_too_few_runs(self):
        result = p.compare(run(9, "2026-03-10", 130), [run(1, "2026-03-04", 130)])
        assert result.difference_bpm is None


@pytest.fixture
def ctx():
    garmin_client.clear_token_cache()
    mock_ctx = MagicMock()
    mock_ctx.get_state = AsyncMock(
        return_value=ICUConfig(
            intervals_icu_api_key="test_api_key_12345",
            intervals_icu_athlete_id="i123456",
            garmin_personal_api_key="test-key",
        )
    )
    yield mock_ctx
    garmin_client.clear_token_cache()


@pytest.fixture
def garmin():
    import base64

    payload = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + 86400}).encode())
    token = f"e30.{payload.decode().rstrip('=')}.sig"
    with respx.mock(base_url=BASE, assert_all_called=False) as router:
        router.post(TOKEN_PATH).mock(return_value=httpx.Response(200, text=token))
        yield router


class TestTool:
    async def call(self, garmin, ctx, records, **kwargs):
        self.route = garmin.get(SEARCH).mock(return_value=httpx.Response(200, json=records))
        return json.loads(await garmin_get_heart_rate_for_pace(**kwargs, ctx=ctx))

    async def test_latest_easy_run(self, garmin, ctx):
        result = await self.call(
            garmin,
            ctx,
            [
                activity(4, "2026-03-11", activityName="Progression 4 mi"),
                activity(3, "2026-03-10", hr=127),
                activity(2, "2026-03-07"),
                activity(1, "2026-03-05"),
            ],
        )
        data = result["data"]
        assert data["run"]["activity_id"] == 3
        assert data["difference_bpm"] == -3.0
        assert [r["activity_id"] for r in data["compared_with"]] == [2, 1]
        assert data["skipped"][0]["reason"] == "named as a harder session"
        params = self.route.calls.last.request.url.params
        assert params["activityType"] == "running"
        assert "endDate" not in params

    async def test_date_and_exclusions(self, garmin, ctx):
        result = await self.call(
            garmin,
            ctx,
            [activity(3), activity(2, "2026-03-07"), activity(1, "2026-03-05")],
            date="2026-03-10",
            exclude_activity_ids=[2],
        )
        assert self.route.calls.last.request.url.params["endDate"] == "2026-03-10"
        assert "difference_bpm" not in result["data"]
        assert result["data"]["skipped"][0]["reason"] == "left out on request"
        assert "Not enough easy runs" in result["metadata"]["message"]

    async def test_mixed_surfaces_are_said(self, garmin, ctx):
        treadmill = {"typeKey": "treadmill_running"}
        result = await self.call(
            garmin,
            ctx,
            [
                activity(3, activityType=treadmill),
                activity(2, "2026-03-07"),
                activity(1, "2026-03-05"),
            ],
        )
        assert result["data"]["same_surface"] is False
        assert "mixed" in result["metadata"]["message"]

    @pytest.mark.parametrize(
        ("changes", "difference", "skipped"), [({}, -0.9, []), ({"splitSummaries": []}, None, [2])]
    )
    async def test_edited_run_in_the_comparison(self, garmin, ctx, changes, difference, skipped):
        treadmill = {"typeKey": "treadmill_running"}
        result = await self.call(
            garmin,
            ctx,
            [
                activity(4, "2026-12-19", hr=129, kmh=10.43, activityType=treadmill),
                activity(3, "2026-12-18", hr=132, kmh=10.51, activityType=treadmill),
                late_start(**changes),
            ],
        )
        data = result["data"]
        assert data.get("difference_bpm") == difference
        assert [s["activity_id"] for s in data.get("skipped", [])] == skipped

    @pytest.mark.parametrize("records", [[], {"unexpected": 1}, [activity(averageHR=None)]])
    async def test_nothing_usable(self, garmin, ctx, records):
        result = await self.call(garmin, ctx, records)
        assert result["data"] == {"found": False}

    @pytest.mark.parametrize(
        "kwargs", [{"date": "March 10"}, {"beats_per_kmh": 0}, {"max_easy_hr": 20}]
    )
    async def test_bad_input_is_rejected_before_any_call(self, garmin, ctx, kwargs):
        result = await self.call(garmin, ctx, [], **kwargs)
        assert result["error"]["type"] == "validation_error"
        assert not self.route.called

    async def test_api_error(self, garmin, ctx):
        garmin.get(SEARCH).mock(return_value=httpx.Response(403))
        result = json.loads(await garmin_get_heart_rate_for_pace(ctx=ctx))
        assert result["error"]["type"] == "api_error"
