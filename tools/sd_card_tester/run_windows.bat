@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>&1
if %errorlevel%==0 (
    python sd_card_tester.py %*
) else (
    py -3 sd_card_tester.py %*
)
if errorlevel 1 pause
