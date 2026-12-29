@echo off
setlocal
cd /d "%~dp0"
set "PYTHONHOME="
set "PYTHONPATH="
set "PYTHONUTF8=1"
set "TCL_LIBRARY=%CD%\bin\windows\python\tcl\tcl8.6"
set "TK_LIBRARY=%CD%\bin\windows\python\tcl\tk8.6"
if exist "bin\windows\python\python.exe" (
  "bin\windows\python\python.exe" -B k2b_gui.py
) else (
  py -3 -B k2b_gui.py
)
if errorlevel 1 pause
