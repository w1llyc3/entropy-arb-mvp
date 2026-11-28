@echo off
REM 24h probe panel on 127.0.0.1:8768 only.
REM Does not start, restart, or stop 8765 (golden-dog dashboard), 8766, 8767, or 8770.
REM A second copy of this file exits. If 8768 is already healthy (TCP listen
REM or HTTP /api/status), this does not spawn another panel.
REM
REM Windows logon auto-start, later, if you want it:
REM   Win+R, shell:startup, and put a shortcut to this file in that folder.
REM   Or Task Scheduler: trigger "At log on", action this bat,
REM   "Start in" = the repo root.
REM No secrets in this file.
setlocal
cd /d "%~dp0.."
python -m web.watch8768
exit /b %ERRORLEVEL%
