# Training Readiness estimate

`garmin_estimate_training_readiness` estimates the Training Readiness score a Garmin watch
shows at wake-up. Garmin's Personal API has no endpoint for that score, but it serves most of
what the score is built from. The arithmetic is in `garmin_readiness.py`.

It is a fit to one athlete's data, not Garmin's formula. Check it against your own watch for a
couple of weeks before relying on it.

## Method

Start at 92.67 and take off points for each part. Keep the result between 1 and 100.

| Part | Points off | Source |
| --- | --- | --- |
| Last night's sleep score | 1.03 per point under 80, and 0.39 more per point under 60 | sleep summaries |
| Sleep history (0.65 × the night before + 0.35 × the one before that) | 1.0 per point under 75 | sleep summaries |
| Recovery hours left at wake-up | 0.72 per hour for the first 24, 1.12 per hour for the next 48 | activity file |
| HRV, 7-day average | 1.47 per ms under its own 60-day median | daily HRV summaries |
| Load ratio (acute ÷ chronic) | 30.33 × the part from 0.5 to 1.0, 8.63 × the part above 1.0 | activity search |

**Recovery time** is in each recorded activity's FIT file: message 140, field 9, in minutes, as
of the end of the activity. It already includes what earlier sessions still owed, and it counts
down an hour per hour. Garmin does not document the message, so a firmware update could move it.
When it cannot be read, the response lists `recovery_time` under `missing`.

**Load** is rebuilt from `activityTrainingLoad` over 180 days. Acute keeps 81% of the day before
and adds 1.33 × the day's load; chronic keeps 96% and adds 0.28 ×, and is never under 200. Only
sessions recorded on a Garmin device count, so a ride also sent by Peloton is not counted twice.

## Results

Fitted on an account export up to 2026-05-31, then run on the 161 mornings from 2026-06-01 to
2026-11-23 that it had not seen:

| Measure | Result |
| --- | --- |
| Average miss | 4.5 points |
| Within 5 points | 71% |
| Within 10 points | 94% |
| Same level as Garmin | 83% |

## Known weak spots

- It can read 10 to 15 points high during a spell of low HRV.
- Stress history, one of Garmin's inputs, is left out; it added little to the fit.
- A wrong wrist heart rate raises a session's load, and the estimate with it, as it does on the
  watch.
- Scores near the bottom are mostly recovery time. They can follow an ordinary hard day, so
  read them with the points breakdown, not alone.
