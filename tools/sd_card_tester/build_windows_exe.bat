@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [BUILD] Building standalone Windows GUI exe via PyInstaller...
python -m pip show pyinstaller >nul 2>&1
if errorlevel 1 (
    echo [BUILD] Installing pyinstaller...
    python -m pip install pyinstaller
)
python -m PyInstaller --noconfirm --onefile --windowed --name "SD_Card_Tester" sd_card_tester.py
echo.
echo [OK] Output: dist\SD_Card_Tester.exe
pause
