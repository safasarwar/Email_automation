@echo off
cd /d C:\Users\taj\Documents\Client-lead-automation
REM 2026-10-23: this scheduled task now runs THE ordered daily job
REM (scripts\run_daily_lead_supply.py: recovery -> free re-verification ->
REM ONE outreach cycle -> bounded adaptive sourcing -> per-campaign report).
REM Both the 07:00 and 08:00 tasks point here: whichever starts first runs
REM the job; the other exits at once (same-day guard + run lock), so a missed
REM start can never again run outreach and sourcing at the same moment or
REM twice in one day. The underlying scripts can still be run by hand.
REM Previous command (for reference):
REM   .venv\Scripts\python.exe -u scripts\run_location_sourcing_cycle.py --mode deficit --max-units-total 8 --max-locations 4 --live >> logs\location_sourcing_cycle.log 2>&1
call scripts\run_daily_lead_supply.cmd
