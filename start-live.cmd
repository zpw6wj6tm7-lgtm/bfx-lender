@echo off
rem Starts bfx-lender in the background with REAL lending (same as: start.ps1 -Live).
rem This window can be closed afterwards: the bot keeps running without a window.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" -Live
echo.
echo Open the dashboard to check that it is running. To stop it: stop.cmd
pause
