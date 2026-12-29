@echo off
setlocal
cd /d "%~dp0"
if exist "tools\rv1126b_gui.py" cd tools
set "PYTHONHOME="
set "PYTHONPATH="
set "PYTHONUTF8=1"
if exist "runtime\python\python.exe" (
  set "TCL_LIBRARY=%CD%\runtime\python\tcl\tcl8.6"
  set "TK_LIBRARY=%CD%\runtime\python\tcl\tk8.6"
  "runtime\python\python.exe" -B rv1126b_gui.py %*
) else (
  py -3 -B rv1126b_gui.py %*
)
if errorlevel 1 pause
