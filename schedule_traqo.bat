@echo off
:: schedule_traqo.bat
:: Registers the BTST Core hourly production schedule (weekdays, IST):
::   traqo_0920 - 09:20  monitor: gap-down exits, SL/target on prior entries, warm FYERS cache
::   traqo_1245 - 12:45  same-day exits, scan, enter core patterns (cumulative cap 2)
::   traqo_1345 - 13:45  same-day exits, scan, enter (cumulative cap 4)
::   traqo_1445 - 14:45  same-day exits, scan, enter (cumulative cap 6)
::   traqo_1510 - 15:10  exit expiring trades, re-validate today's entries, fill leftover slots
:: Removes the legacy tasks. Run this ONCE as Administrator.

setlocal
set PROJECT_DIR=%~dp0

echo.
echo  Traqo Task Scheduler Setup  (project: %PROJECT_DIR%)
echo.

for %%T in (traqo_monitor traqo_scan PaperTrader_Daily Traqo_Paper_Trader_Run traqo_morning traqo_run) do (
    schtasks /delete /tn "%%T" /f >nul 2>&1 && echo [OK] removed legacy task %%T
)

for %%S in (09:20 12:45 13:45 14:45 15:10) do call :add %%S
echo.
echo Verify with:  schtasks /query /fo table ^| findstr traqo_
endlocal
goto :eof

:add
set SLOT=%1
set NAME=traqo_%SLOT::=%
schtasks /create /tn "%NAME%" /tr "\"%PROJECT_DIR%run_paper_trader.bat\" slot %SLOT%" /sc weekly /d MON,TUE,WED,THU,FRI /st %SLOT% /f /rl highest
if %ERRORLEVEL% neq 0 (echo [ERROR] Failed to create %NAME%) else (echo [OK] %NAME% - weekdays %SLOT%)
goto :eof
