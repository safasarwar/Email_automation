# Scheduling the automatic outreach cycle (Windows Task Scheduler)

This document covers how to run `scripts/run_outreach_cycle.py` on a
recurring basis using **Windows Task Scheduler** — no cron, no Celery, no
Redis, no background daemon, no additional server, no paid infrastructure.

## What this task does — and does not — do

`scripts/run_outreach_cycle.py` calls `leadgen.pipeline.run_outreach_cycle()`,
which discovers every lead that currently has a retained, still-valid
campaign match and exports the next one for it — reusing the lead's
already-persisted data. It never re-sources from Hunter, never
re-enriches, never re-verifies, and never needs a specific lead named to
it.

**The scheduler only answers "when should the pipeline process the next
outreach cycle?"** It does **not** know, and must never be treated as
knowing, whether ReachInbox has actually finished sending a previous
campaign's sequence. This project has no integration with ReachInbox and
receives no completion/delivery signal from it — `exported` means only
"this pipeline wrote that row to that campaign's Google Sheet." Do not
configure the schedule as if it were tracking ReachInbox's own timing.

## Prerequisites

- The repository's virtual environment already set up at `.venv\` with
  project dependencies installed (`pip install -r requirements.txt`).
- `.env` present at the repo root with `GOOGLE_SHEETS_CREDENTIALS_FILE`
  pointing at a valid service-account key file under `credentials/`.
- `config/campaigns.yaml` / `config/pipeline.yaml` valid (startup
  validation, CLAUDE.md §20, runs automatically every invocation and
  refuses to proceed if not).
- `data/leadgen.db` already exists from at least one prior sourcing run
  (`scripts/run_pipeline.py`) — an outreach cycle has nothing to reuse
  until some leads have gone through routing/selection at least once.

## Manual test first (always do this before scheduling)

```
cd C:\Users\taj\Documents\Client-lead-automation
.venv\Scripts\python.exe scripts\run_outreach_cycle.py --dry-run
```

`--dry-run` selects and "would export" but never writes to Google Sheets —
safe to run at any time, against the real database, as many times as you
like. Confirm the printed summary looks sane (`leads_considered`,
`selected`, `exported`, `export_blocked`, `export_failed`,
`no_eligible_match`) before ever running `--live`.

To test against a disposable copy of the database instead of the real
one (e.g. while validating a change), use `--db`:

```
.venv\Scripts\python.exe scripts\run_outreach_cycle.py --dry-run --db C:\path\to\scratch.db
```

Once satisfied, a real run is:

```
.venv\Scripts\python.exe scripts\run_outreach_cycle.py --live
```

(Omitting both `--dry-run` and `--live` uses `config/pipeline.yaml`'s
`dry_run_default`.)

## Windows Task Scheduler setup

### 1. Create the task

Open **Task Scheduler** → **Create Task…** (not "Create Basic Task" — the
full dialog gives you the working-directory field you need).

**General tab**
- Name: `Client Lead Automation - Outreach Cycle`
- Run whether user is logged on or not: recommended, so it runs even when
  no one is signed in interactively.
- **Do not check "Run with highest privileges."** This task only reads
  local files and calls the Google Sheets API over HTTPS — it needs no
  elevation, and running it as admin unnecessarily widens what a bug or a
  compromised dependency could do.

**Triggers tab** → New…
- Begin the task: **On a schedule**
- Settings: **Daily**, recurring every 1 day, start time e.g. `08:00`
- This is a sensible **operational default for the initial setup**, not a
  business rule baked into the code. Change the trigger's time/frequency
  here, in Task Scheduler, whenever you want — `scripts/run_outreach_cycle.py`
  and `run_outreach_cycle()` have no schedule, cooldown, or interval logic
  of their own to update.

**Actions tab** → New…
- Action: **Start a program**
- Program/script:
  ```
  C:\Users\taj\Documents\Client-lead-automation\.venv\Scripts\python.exe
  ```
- Add arguments:
  ```
  scripts\run_outreach_cycle.py --live
  ```
- Start in (this field matters — it's how relative paths in `.env`,
  `config/`, and `data/leadgen.db` resolve correctly):
  ```
  C:\Users\taj\Documents\Client-lead-automation
  ```

**Conditions tab**
- Uncheck "Start the task only if the computer is on AC power" if this
  runs on a machine that may be on battery (a laptop) — otherwise leave
  Task Scheduler's defaults.

**Settings tab**
- Check "Allow task to be run on demand" (needed for the manual-trigger
  test below).
- Check "If the task fails, restart every: 10 minutes, up to 3 times" —
  this only helps with a transient failure (e.g. a momentary network
  blip on the Sheets API call); it will not paper over a real
  configuration problem, since the script exits non-zero and prints
  `FATAL` for those, and a restart hits the exact same fatal condition
  again.

### 2. Environment-variable availability

`scripts/run_outreach_cycle.py` calls `load_dotenv(REPO_ROOT / ".env")`
itself at startup — it does **not** depend on `GOOGLE_SHEETS_CREDENTIALS_FILE`
or anything else already being present in the Windows environment/registry
the scheduled task runs under. As long as **Start in** is set to the repo
root (above) and `.env` exists there, the task has everything it needs
with no extra environment configuration in Task Scheduler itself.

### 3. Credentials are never exposed in the task

The task's **Action** arguments are only `scripts\run_outreach_cycle.py
--live` — no credential, key, or secret ever appears in the command line,
the arguments field, or Task Scheduler's own history/logging. The actual
service-account key file path lives only in `.env` (already git-ignored,
CLAUDE.md §22), read by the script itself at runtime.

### 4. Log / output location

Task Scheduler does not capture a program's stdout by default. Two
options, either is fine:

**Option A — redirect via a small wrapper `.cmd` file** (recommended: puts
a plain, greppable text log next to the project instead of relying on
Task Scheduler's own history UI). Create
`C:\Users\taj\Documents\Client-lead-automation\scripts\run_outreach_cycle.cmd`:

```bat
@echo off
cd /d C:\Users\taj\Documents\Client-lead-automation
.venv\Scripts\python.exe scripts\run_outreach_cycle.py --live >> logs\outreach_cycle.log 2>&1
```

(create a `logs\` folder once, and add it to `.gitignore` alongside
`data/`) then point the Action at this `.cmd` file instead of `python.exe`
directly. Every run appends its full summary — including the run_id,
counts, and any `FATAL`/`WARNING` lines — to `logs\outreach_cycle.log`.

**Option B** — rely on Task Scheduler's built-in **History** tab on the
task (enable it via Task Scheduler → Actions pane → "Enable All Tasks
History" if not already on) for start/stop times and the process exit
code, and cross-reference with the `runs` table in `data/leadgen.db`
(`SELECT * FROM runs ORDER BY started_at DESC` — every cycle's `run_id`,
`counts_json`, and `status` are already persisted there regardless of
whether you also keep a text log).

### 5. What happens if the task fails

- **Exit code 0**: completed cleanly. This includes a cycle that found
  nothing eligible (`leads_considered: 0`) — that is a normal, successful
  outcome, not an error.
- **Exit code 1**: the cycle ran, but at least one export permanently
  failed (`export_failed > 0`). The task itself "succeeded" in the sense
  that it did not crash, but Task Scheduler will show a non-zero exit
  code — check `logs\outreach_cycle.log` (or query
  `processing_errors` where `stage='export'`) before the next scheduled
  run to see why, rather than assuming a retry will fix it.
- **Exit code 2**: refused to start at all — bad/missing configuration,
  missing or invalid Google Sheets credentials, or a database problem.
  **Nothing was processed** in this case; nothing needs to be rolled
  back. Fix the underlying issue (check the `FATAL:` line in the log)
  and either wait for the next scheduled trigger or run it on demand
  once fixed (below).
- The script never partially commits an export — `export_lead()`'s
  existing idempotency guarantee (unaffected by this change) means a
  crash or a killed process mid-run leaves, at worst, a `campaign_prepared`
  or `export_failed` state for the one lead in flight; the next cycle
  picks up cleanly rather than duplicating anything already written.

### 6. How to test the task manually

In Task Scheduler, right-click the task → **Run**. Then check:
- **History** tab (or your log file) for the exit code and printed
  summary.
- That `leads_considered`/`selected`/`exported` look reasonable given
  what you'd expect was retained since the last run.

You do not need to wait for the daily trigger to verify the task is wired
correctly — "Run" fires it immediately, exactly as the schedule would.

### 7. How to disable/remove the task safely

- **Disable without deleting** (keeps the configuration for later):
  right-click the task → **Disable**. No further scheduled runs occur;
  the task can still be triggered manually or re-enabled at any time.
- **Remove entirely**: right-click the task → **Delete**. This only
  removes the *scheduled trigger* — it does not touch
  `scripts/run_outreach_cycle.py`, `config/`, or `data/leadgen.db` in any
  way. Retained campaign matches already in the database stay exactly as
  they are; they simply won't be automatically processed again until the
  task (or a manual run of the same command) runs again.
- There is no cleanup step required beyond removing the task itself —
  this mechanism has no separate process, service, or daemon running in
  the background to also stop.

## Summary of the exact command

```
Program:    C:\Users\taj\Documents\Client-lead-automation\.venv\Scripts\python.exe
Arguments:  scripts\run_outreach_cycle.py --live
Start in:   C:\Users\taj\Documents\Client-lead-automation
Trigger:    Daily, 08:00 (change freely — not encoded in application code)
Run level:  Standard user (no elevation)
```
