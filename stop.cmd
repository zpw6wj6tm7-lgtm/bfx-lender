@echo off
rem Stops the background bfx-lender. Offers and loans already on the exchange stay there.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop.ps1"
pause
