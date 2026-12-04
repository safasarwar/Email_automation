@echo off
cd /d C:\Users\taj\Documents\Client-lead-automation
REM 2026-10-17: ONE-OFF, user-authorized controlled camp-06 keyword-only paid
REM run, scheduled for Monday 2026-10-19 only. The Python wrapper refuses any
REM other date and any second execution, re-validates every limit first, and
REM authorizes APIFY_API_TOKEN_3 in memory only (config/cost_policy.yaml stays
REM locked throughout). -u: unbuffered, so a crash still leaves a full log.
.venv\Scripts\python.exe -u scripts\run_controlled_camp06_keyword_run_20261019.py >> logs\controlled_camp06_keyword_run_20261019.log 2>&1
