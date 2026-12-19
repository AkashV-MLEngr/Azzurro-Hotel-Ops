# Autonomous Hotel Operations Console

A Python Flask application that runs the Azzurro Hotel autonomously via its REST API, paired with a real-time web control room for monitoring, manual overrides, and handling unexpected mid-day operational notices.

## Features

- **Event-Sourced State Machine (`app/state.py`)**
  - Combines the hourly-refreshed `GET /bookings` report with real-time `GET /rooms` and `GET /events?after=N` streams.
  - Prevents stale hourly booking snapshots from overwriting newer `booking.created`, `booking.changed`, `booking.cancelled`, `guest.arrived`, or `guest.checked_out` events.
  - Persists state atomically to `state/hotel_state.json` so you can edit code and restart Flask mid-day without losing the event cursor or double-replying to guests.
- **Rate-Limited, Resilient API Client (`app/api_client.py`)**
  - Thread-safe token/interval limiter capped at `3.2 req/s` by default (safely below the 5 req/s backend limit).
  - Exponential backoff with jitter for transient `429` / `5xx` / network errors on safe requests, and dynamic room-ID type matching (`int` vs `str`).
- **Smart Room Assignment & Staff Scheduling (`app/scheduler.py`)**
  - Enforces exact hotel rules: floors `1–4`, `X01–X02` single, `X03–X04` double, `X05` family, upgrades allowed (never downgrades), `step_free` strictly on floor 1.
  - Conserves scarce floor 1 and `family` rooms for guests who need them.
  - Prioritizes arriving/waiting guests, blocked-room evacuations, and imminent arrivals; avoids moving already-staying guests unnecessarily.
  - **Cleaning safety**: max 2 cleaners active, **never** sends a cleaner into an occupied room, prioritizes waiting-guest room shortages and rooms nearing the 4-hour cleaning deadline.
  - **Repair queue**: 1 repair person, prioritized by safety hazard → critical utility → standard maintenance.
- **Comment Parsing, Message Classification & Escalation Guard (`app/nlp.py`)**
  - Parses booking comments (with negation awareness!) for step-free/mobility/pram needs, preferred/avoided floors, quiet/away-from-lift, room size/cot/crib, specific rooms, and near-guest/booking requests.
  - Classifies guest messages across all 8 topics (`room_problem`, `noise`, `late_arrival`, `early_checkin`, `refund`, `lost_property`, `safety`, `question`).
  - Sets `escalate: true` **only** for `safety` or `refund`, responds to safety messages first (well under the 30-min SLA), and enforces a hard guard so replies **never** promise refunds or compensation.
  - Optional AI boost: if `GEMINI_API_KEY` or `OPENAI_API_KEY` is added to `.env`, combines LLM drafting/classification with deterministic safety invariants.
- **Live Flask Dashboard & Notice Controls (`app/templates/index.html`)**
  - Real-time 4-floor × 5-room visual map, hotel clock (`06:00 → 22:00`), API RPS meter, KPI strip.
  - Prominent alert banner for mid-day `notice` events with parsed deadline, affected floors/rooms, and 1-click **Apply Suggested Plan**.
  - Per-room & per-floor block/unblock/evacuate/no-clean controls, cleaner cap override, repair pause toggle, and a **Manual API Escape Hatch** tab.

## Project Structure

```
run.py                    # Entry point
requirements.txt          # Dependencies
app/
  __init__.py             # Flask app factory
  config.py               # .env loader (handles whitespace & quotes)
  models.py               # Hotel layout & time utilities
  api_client.py           # Rate-limited HTTP client w/ retries
  nlp.py                  # Comment parser, message classifier, notice parser
  state.py                # Event-sourced state + atomic persistence
  scheduler.py            # Assignment, cleaning, and repair optimizers
  engine.py               # Background polling & decision loop
  routes.py               # Dashboard & manual control API routes
  templates/index.html    # Live operations console UI
  static/style.css        # Dashboard styling
  static/app.js           # Real-time UI logic
simulator/
  mock_server.py          # Local mock hotel API for dry-run testing
tests/
  test_hotel.py           # Unit + end-to-end integration tests
```

## Setup & Usage

Activate the virtual environment (`task_env`):

```bash
source task_env/bin/activate
```

### 1. Run Against the Real Hotel API

First start a practice day (or the final run) on the task page, then run:

```bash
python run.py --fresh
```

Open the dashboard at **http://127.0.0.1:5050**.

*(Omit `--fresh` if restarting mid-day after a code tweak so it resumes from `state/hotel_state.json`.)*

### 2. Optional: Dry-Run Locally Against the Simulator

Terminal 1:
```bash
source task_env/bin/activate
python simulator/mock_server.py
```

Terminal 2:
```bash
source task_env/bin/activate
python run.py --api-url http://127.0.0.1:5099/api/hotel/v1 --api-key test-key --fresh
```

### 3. Run Automated Tests

```bash
source task_env/bin/activate
python -m pytest -v
```
