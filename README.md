# Compute Window

A GPU reservation desk for machine learning teams.

Choose a GPU model, card count, duration and deadline. The scheduling agent checks reservations, maintenance and team quotas across the entire window. Teams can authorize a waitlist request under the original deadline. Operators can review occupied cards and find the earliest safe time to take capacity offline.

English · [中文](README_ZH.md) · [Reservation measurements](verification/acceptance-result.json) · [Waitlist measurements](verification/waitlist-result.json) · [Maintenance measurements](verification/maintenance-result.json)

![Scheduling desk showing three resource pools, a two-hour A100 request and its three candidate windows](docs/capacity-board.png)

## Run the workspace

Use Python 3.9 or newer. The service uses the Python standard library and SQLite.

```shell
python server.py
```

Open the address printed by the service. It starts on port 8080 and persists changes in `data/compute-window.sqlite3`. Use `--host`, `--port` and `--db` to select the listener and database. Point `--db` at a new file for a fresh demonstration. The published calendar covers one synthetic day, 7 December 2026, from 08:00 to 20:00.

## Try a training request

1. Keep the default vision-team request for four A100s for two hours. Select **生成排程方案**. Atlas B from 10:00 to 12:00 is the first choice. The trace reports how many windows passed the capacity check.
2. Change the deadline to 11:00 and generate again. The agent keeps the hardware and duration fixed, searches to the end of the day and suggests noon. **采用建议截止时间** applies the new deadline and replans. The operator still chooses whether to book.
3. Generate the same proposal in a second tab before confirming it in the first. The first confirmation charges eight GPU-hours. Trying to confirm the same slot in the second tab returns a conflict. Release the reservation to make the slot and quota available again. Use `GET /api/reservations/{id}` to look up the receipt before or after release. An unknown ID returns 404.

## Keep a deadline and wait for capacity

On the initial calendar, reserve four A100s from 10:00 to 12:00 for two hours. Submit a second task with a different name and the same requirements. Select **加入候补**, review the original window and the eight GPU-hours it would cost, then select **授权并加入候补**. Waiting consumes no quota. Release the first booking and inspect the second task in the reservation list. Its queue entry links the assigned window to the release that made it possible. A waiting task can be withdrawn.

![Queue showing a waiting A100 task, an allocated L40S task and a withdrawn request](docs/waitlist-handoff.png)

A request can join only if it would fit with the fixed bookings and maintenance left in place. Each release checks waiting requests in arrival order. An older request that still cannot fit keeps its place while later feasible work can proceed. The scheduler recalculates capacity and quota after each allocation. The release and all resulting bookings commit in a single SQLite transaction. Releasing an L40S reservation can free team quota for a job in an A100 pool.

## Plan pool maintenance

Open **资源池维护** and preview taking eight cards offline in Atlas A from 10:00 to 12:00. A training job occupies all eight cards during the first hour. The four half-hour shortfalls are 8, 8, 0 and 0. Choose **采用建议时段** to review 11:00–13:00, then confirm to schedule maintenance. Operators can also take fewer cards offline and leave the remaining capacity available for training.

![Half-hour capacity, overlapping training and the earliest alternative for an Atlas A maintenance window](docs/maintenance-preview.png)

Confirmation rechecks the request and the target interval's booking history under the writer lock. An overlapping booking created and then released still invalidates the preview. Changes in another pool or a disjoint interval leave it valid. Maintenance consumes pool capacity without charging a team. Finishing it frees the cards and allocates eligible waiting work in the same transaction. The receipt lists the awards triggered by that finish.

## Decisions and guarantees

The agent uses explicit scheduling rules and keeps a tool trace. On a capacity failure it can search for a later finish. On a quota failure it checks whether releasing other bookings would restore enough quota under the original deadline.

The scheduler samples each candidate in 30-minute intervals. It ranks by earliest finish, then by the fewest spare cards at the tightest point, then by pool ID. Confirmation takes a SQLite write lock, verifies the chosen window and quota again, and records an idempotency key in the same transaction. Release keeps the receipt, so retrying an old confirmation after release cannot reserve the slot again.

When a confirmation or waitlist response goes missing, the browser remembers the pending request in that tab. After a refresh, re-entering the same request offers receipt recovery, even if capacity has changed. Recovery uses the original key and, for direct bookings, the original window. If the first request never arrived, retrying can complete that same authorized operation while it remains feasible.

The desk operates on pooled card counts for one scheduling day. Its boundary is the shared team planning workspace. Submitting jobs to Kubernetes or Slurm, node topology, user authentication and physical GPU telemetry are outside the implementation.

## Measured behavior

The [HTTP acceptance runner](verification/acceptance.py) compares the service with an independent half-hour enumeration on three teams and three pools.

| Scenario | Observed behavior |
| --- | --- |
| 600 combinations of team, GPU model, card count, duration and time limits | All 600 matched the reference, including candidate order and remaining cards. 312 were immediately feasible and 288 were blocked. |
| Relaxing the deadline with all other constraints fixed | 141 of the 288 blocked requests had a later window that day. The other 147 remained blocked, including 48 over quota. |
| Using only the opening half-hour as the capacity check | Across these requests, 303 request–pool windows passed at the start but ran short of cards before the requested end. |
| 12 concurrent clients choosing the last four cards in one slot | One reservation was created and 11 received HTTP 409. Twelve retries returned the same receipt. The service charged eight GPU-hours once and returned all eight on release. |

A second set of 600 requests tests admission with two user reservations present. Of these requests, 280 could book immediately, 62 could wait and 258 could never fit their original constraints that day. For the 62 that could wait, restoring pool capacity alone was sufficient for 56, restoring team quota alone for five, and one required both. [Waitlist measurements](verification/waitlist-result.json)

In a four-entry queue, an older A100 request kept its place while the next L40S task received eight GPU-hours. Twelve concurrent requests to release the same booking produced one handoff. All eight simultaneous direct claims for that window returned HTTP 409. Three releases awarded three reservations in total. The withdrawn entry received none. [HTTP acceptance runner](verification/waitlist_acceptance.py)

The upgrade drill creates active and released reservations with the previous public revision. Three pools, three teams and nine booking rows stayed identical at startup. Both legacy receipts replayed correctly, and releasing the existing booking triggered a new waitlist award. All measurements use a synthetic scheduling day. [Upgrade report](verification/waitlist-upgrade-result.json)

```shell
python -m unittest discover -s tests -v
python verification/acceptance.py
python verification/waitlist_acceptance.py
python verification/maintenance_acceptance.py
```

The maintenance runner adds two training reservations to three pools and independently checks 1,020 proposals across 2,310 half-hour rows, including conflicting bookings and the earliest alternative. There were 508 immediately feasible proposals and 512 with shortfalls. Of those blocked, 376 could move later the same day with their original pool, card count and duration. In a separate test, twelve simultaneous requests to finish one maintenance window produced one waitlist award. All eight direct claims for those cards received HTTP 409. [Acceptance runner](verification/maintenance_acceptance.py) · [Measurements](verification/maintenance-result.json)

Run the upgrade drills from a clone containing the previous Git revisions. The maintenance upgrade preserved ten booking rows and four waitlist entries. An existing eight-card request kept its place while new partial maintenance was active and received all eight cards when the operator ended it. [Upgrade report](verification/maintenance-upgrade-result.json)

```shell
python verification/waitlist_upgrade.py
python verification/maintenance_upgrade.py
```

For the optional desktop and 390-pixel browser walkthrough, install Playwright and Chromium, then run the browser check.

```shell
python -m pip install playwright
python -m playwright install chromium
python verification/browser.py
python verification/browser_waitlist.py
python verification/browser_maintenance.py
```

## HTTP API

| Method and path | Operation |
| --- | --- |
| `GET /api/board` | Read pools, maintenance, team quotas, active reservations and queue entries in arrival order. |
| `POST /api/plans` | Send `team_id`, `label`, `model`, `gpus`, `duration_slots`, `earliest` and `deadline` to get up to three options, a trace, waitlist eligibility and any later-window suggestion. |
| `POST /api/reservations` | Send the original request plus `option_id` and `idempotency_key`. A new record returns 201, a matching retry 200, and a stale selection or reused key with a different request 409. |
| `POST /api/waitlist` | Send the original request and `idempotency_key` to authorize automatic allocation. First admission returns 201, a matching retry 200. Directly bookable requests, infeasible requests and conflicting key reuse return 409. |
| `POST /api/waitlist/{id}/cancel` | Send `{}` to withdraw a waiting entry. An allocated entry returns 409 and can be released through its linked booking. |
| `POST /api/reservations/{id}/release` | Send `{}` to release a direct or waitlist booking. The `promotions` list identifies this release's awards. A retry returns the original handoff receipt. |
| `POST /api/maintenance/preview` | Send `pool_id`, `label`, `start`, `end` and `gpus`. Returns half-hour availability and shortfalls, bookings overlapping a deficit, the earliest available alternative and a `preview_id`. |
| `POST /api/maintenance` | Send the original request with `preview_id` and `idempotency_key`. Creation returns 201, a matching retry 200, and an invalidated or blocked preview 409. |
| `POST /api/maintenance/{id}/finish` | Send `{}` to end operator-scheduled maintenance. The receipt includes the maintenance status and its `promotions`, and remains available on retry or restart. |

## Job context

Baidu's Shenzhen AI infrastructure internship J106488 describes resource inventory, allocation, reclamation and capacity operations. This project models those responsibilities at the reservation API. Microsoft AI's experienced Compute Orchestration & Scheduling role provides a second reference for placement and quota management. [Baidu Careers](https://talent.baidu.com/jobs/detail/INTERN/08beeca9-5e79-4a66-853e-00647d2291c6) · [Microsoft AI job description](https://job-boards.greenhouse.io/microsoftcorporation/jobs/4393720009)

See the selected team's remaining GPU-hours on the reservation board and in the board API after reservations or releases.

```sh
python server.py
```

## Keep the deadline with fewer GPUs

A blocked plan can offer the largest feasible smaller GPU count for the same model, duration and time bounds. The `smaller_window` preview uses current quota, maintenance and reservations. Selecting it runs a new check. Only explicit confirmation reserves capacity.

## Keep all GPUs for a shorter run

For jobs that need every requested card, `shorter_window` shows the longest uninterrupted run that fits the original time bounds, model, card count and remaining quota. On the initial board, an eight-card A100 request between 10:00 and 12:00 can run from 11:00 to 12:00. Choosing that duration rechecks the schedule and leaves capacity untouched until confirmation.

## Identify the tightest half hour

Each suggested window now displays the start of its lowest-capacity half hour together with the remaining GPU count after booking. If several slots tie, the first is shown. The API returns this time as `bottleneck_start`. Ranking and confirmation rules stay the same.
