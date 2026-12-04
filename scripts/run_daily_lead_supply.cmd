@echo off
cd /d C:\Users\taj\Documents\Client-lead-automation
REM 2026-10-23: THE daily scheduled job - recovery -> free re-verification ->
REM ONE outreach cycle -> bounded adaptive sourcing passes -> per-campaign
REM supply report, strictly in that order (scripts\run_daily_lead_supply.py).
REM Replaces scheduling run_outreach_cycle.cmd and run_location_sourcing_cycle.cmd
REM as two separate tasks, which fired at the same moment after a missed start.
REM -u: unbuffered, so a crash still leaves a complete log.
.venv\Scripts\python.exe -u scripts\run_daily_lead_supply.py >> logs\daily_lead_supply.log 2>&1
