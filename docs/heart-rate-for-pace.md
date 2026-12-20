# Heart rate for pace

`garmin_get_heart_rate_for_pace` says how many beats above or below usual the latest easy
run's heart rate was, for the pace it was run at. Lower is good. The arithmetic is in
`garmin_pace_hr.py`.

## Why

A heart rate that runs high at a familiar easy pace is one of the better signs of carried
fatigue. In recreational runners pushed for two weeks, heart rate for a given running power was
one of three markers that best picked out the overreached ones
([Nuuttila 2024](https://doi.org/10.1002/ejsc.12115)). In a 15-week trial, training adjusted by
overnight HRV, fatigue and soreness, and heart rate at a given speed beat a fixed plan
([Nuuttila 2022](https://doi.org/10.1249/MSS.0000000000002968)). Both studies were small.

## Method

1. Each easy run gets a figure: average heart rate − `beats_per_kmh` × speed in km/h. Speed is
   grade-adjusted when Garmin gives it. For a run whose time was edited afterwards, speed comes
   from the recorded laps instead (see below).
2. The result is the run's figure minus the average figure of the easy runs in the 14 days
   before it, on the same surface (treadmill or outdoors) when there are at least two.
   Otherwise surfaces are mixed, and the response says so. Fewer than two runs: no result.

**Left out, with the reason listed under `skipped`:** trail runs, races, marathon distance or
longer, runs under 18 minutes, runs named as harder sessions (progression, interval, tempo,
threshold, marathon pace and so on), and runs averaging over `max_easy_hr`. A wrist sensor that
locks onto cadence reads about 160–180, so the last rule also catches most bad readings. Use
`exclude_activity_ids` for anything the names don't show.

**Edited runs.** When the watch is started late and the saved time and distance are corrected
afterwards, Garmin's average speed describes the whole run but its average heart rate only the
recorded part. A run counts as edited when `duration` is longer than `elapsedDuration`; pauses
never cause that. Its speed is then the recorded laps' distance ÷ their time. If there are no
laps, or their time is more than 10% off the recording's, the run is listed under `skipped`.

## The two settings

- **`beats_per_kmh`** (default 7.5). One athlete's 174 easy runs gave 7.8. To set your own, use
  (maximum heart rate − resting − 26) ÷ (top speed in a treadmill test, km/h).
- **`max_easy_hr`** (default 150). Set it a little above the top of your easy range.

## Reading it

In the same athlete's easy runs the result varied by about 5.6 beats (standard deviation), and 5
or more above usual came up on about one run in six. Heat, hills, strides and a loose watch all
move a single run, so look for several high readings, not one.
