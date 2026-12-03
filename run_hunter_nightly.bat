@echo off
REM Job Hunter daily run (scheduled task JobHunterNightly, at logon; runs at most once per day).
REM Prepares jobs + drafts only. Nothing is submitted or sent until you approve it in the queue.
cd /d "%~dp0"
REM Project venv (isolated from the base Anaconda env); falls back to python on PATH.
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
if not exist data\logs mkdir data\logs
REM Start the dashboard (127.0.0.1:5057) on every logon, even if today's run is already done.
"%PY%" -X utf8 -m outreach.launch >> data\logs\nightly.log 2>&1
for /f %%d in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd"') do set TODAY=%%d
set LAST=
if exist data\logs\last_run.txt set /p LAST=<data\logs\last_run.txt
if "%LAST%"=="%TODAY%" (
  echo ==== %date% %time% skipped: already ran %TODAY% >> data\logs\nightly.log
  exit /b 0
)
echo ==== %date% %time% >> data\logs\nightly.log
"%PY%" -X utf8 -m outreach.hunter run >> data\logs\nightly.log 2>&1
if not errorlevel 1 (echo %TODAY%> data\logs\last_run.txt)
