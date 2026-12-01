# Compute Window

A GPU reservation desk for machine learning teams.

Choose a GPU model, card count, duration and deadline. The scheduling agent checks the entire training window against existing reservations, maintenance and team quotas. A platform engineer can inspect its reasoning and confirm a slot.

English · [中文](README_ZH.md) · [Measured results](verification/acceptance-result.json)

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
3. Generate the same proposal in a second tab before confirming it in the first. The first confirmation charges eight GPU-hours. Trying to confirm the same slot in the second tab returns a conflict. Release the reservation to make the slot and quota available again.

## Decisions and guarantees

The agent uses explicit scheduling rules and keeps a tool trace. On a capacity failure it can make one additional search for a later finish. A quota failure ends the search. Everything needed to reproduce a recommendation is in the calendar and the request.

The scheduler samples each candidate in 30-minute intervals. It ranks by earliest finish, then by the fewest spare cards at the tightest point, then by pool ID. Confirmation takes a SQLite write lock, verifies the chosen window and quota again, and records an idempotency key in the same transaction. Release keeps the receipt, so retrying an old confirmation after release cannot reserve the slot again.

The desk operates on pooled card counts for one scheduling day. Its boundary is the shared team planning workspace. Submitting jobs to Kubernetes or Slurm, node topology, user authentication and physical GPU telemetry are outside the implementation.

## Measured behavior

The [HTTP acceptance runner](verification/acceptance.py) compares the service with an independent half-hour enumeration on three teams and three pools.

| Scenario | Observed behavior |
| --- | --- |
| 600 combinations of team, GPU model, card count, duration and time limits | All 600 matched the reference, including candidate order and remaining cards. 312 were immediately feasible and 288 were blocked. |
| Relaxing the deadline with all other constraints fixed | 141 of the 288 blocked requests had a later window that day. The other 147 remained blocked, including 48 over quota. |
| Using only the opening half-hour as the capacity check | Across these requests, 303 request–pool windows passed at the start but ran short of cards before the requested end. |
| 12 concurrent clients choosing the last four cards in one slot | One reservation was created and 11 received HTTP 409. Twelve retries returned the same receipt. The service charged eight GPU-hours once and returned all eight on release. |

These are functional measurements on a synthetic calendar. The tests open real HTTP connections, persist to SQLite and restart the service. The metrics describe reservation behavior. They do not measure accelerator throughput.

```shell
python -m unittest discover -s tests -v
python verification/acceptance.py
```

For the optional desktop and 390-pixel browser walkthrough, install Playwright and Chromium, then run the browser check.

```shell
python -m pip install playwright
python -m playwright install chromium
python verification/browser.py
```

## HTTP API

| Method and path | Operation |
| --- | --- |
| `GET /api/board` | Read pools, maintenance, team quotas and active reservations. |
| `POST /api/plans` | Send `team_id`, `label`, `model`, `gpus`, `duration_slots`, `earliest` and `deadline` to get up to three options, a trace and any later-window suggestion. |
| `POST /api/reservations` | Send the original request plus `option_id` and `idempotency_key`. A new record returns 201, a matching retry 200, and a stale selection or reused key with a different request 409. |
| `POST /api/reservations/{id}/release` | Send the JSON object `{}` to release a user-created reservation. Repeated calls return the same released record. |

## Job context

Baidu's Shenzhen AI infrastructure internship J106488 describes resource inventory, allocation, reclamation and capacity operations. This project models those responsibilities at the reservation API. Microsoft AI's experienced Compute Orchestration & Scheduling role provides a second reference for placement and quota management. [Baidu Careers](https://talent.baidu.com/jobs/detail/INTERN/08beeca9-5e79-4a66-853e-00647d2291c6) · [Microsoft AI job description](https://job-boards.greenhouse.io/microsoftcorporation/jobs/4393720009)
