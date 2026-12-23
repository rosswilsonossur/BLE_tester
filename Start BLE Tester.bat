@echo off
cd /d "%~dp0"
if exist "..\.venv\Scripts\pythonw.exe" (
  start "" "..\.venv\Scripts\pythonw.exe" -m blelab app
  exit /b
)
where pythonw >nul 2>nul && (
  start "" pythonw -m blelab app
  exit /b
)
echo Python was not found. See "Requirements" in README.md.
pause
