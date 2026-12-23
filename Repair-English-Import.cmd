@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    echo Run this from the completed source build folder beside Config.exe.
    pause
    exit /b 1
)
if not exist "runtime\" (
    echo The runtime folder is missing. Use the original completed build folder.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -B -X utf8 tools\japanese_image.py > "runtime\English-check.log" 2>&1
set "result=%errorlevel%"
type "runtime\English-check.log"
echo If the import still fails, include runtime\English-check.log and runtime\languages\English.import.log in your report.
pause
exit /b %result%
