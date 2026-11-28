@echo off
REM Paper Trader - scheduled run. Usage: run_paper_trader.bat [run|monitor|slot HH:MM]  (default: run)
REM Works from any install location - uses the batch file's own directory.

cd /d "%~dp0"
call .venv\Scripts\activate.bat
set CMD=%*
if "%CMD%"=="" set CMD=run

echo [%date% %time%] Paper Trader %CMD% starting... >> paper_trades\scheduler.log
python paper_trader.py %CMD% >> paper_trades\scheduler.log 2>&1
echo [%date% %time%] Paper Trader %CMD% finished (exit code: %ERRORLEVEL%) >> paper_trades\scheduler.log
echo. >> paper_trades\scheduler.log
