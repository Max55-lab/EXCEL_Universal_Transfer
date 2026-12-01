@echo off
setlocal EnableExtensions
title Universal Importer - Desktop Agent Installer

rem Resolve paths from this script's location (safe to run from any folder).
for %%I in ("%~dp0..") do set "PROJECT_DIR=%%~fI"
set "AGENT_DIR=%~dp0"
set "AGENT_PY=%AGENT_DIR%agent.py"
set "VENV_DIR=%AGENT_DIR%.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "REQ_FILE=%PROJECT_DIR%\requirements.txt"
set "START_MENU=%APPDATA%\Microsoft\Windows\Start Menu\Programs"
set "SHORTCUT=%START_MENU%\Universal Importer Desktop Agent.lnk"

echo(
echo   Universal Importer - Desktop Agent installer
echo   Project: %PROJECT_DIR%
echo(

where python >nul 2>nul
if errorlevel 1 goto :no_python
python --version
if errorlevel 1 goto :no_python
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)"
if errorlevel 1 goto :old_python
python -m pip --version >nul 2>nul
if errorlevel 1 goto :no_pip

if exist "%VENV_PY%" goto :venv_ready
echo   Creating virtual environment: %VENV_DIR%
python -m venv "%VENV_DIR%"
if errorlevel 1 goto :venv_failed
if not exist "%VENV_PY%" goto :venv_failed
:venv_ready
echo   Using virtual environment: %VENV_DIR%

echo   Installing requirements (idempotent - safe to re-run)...
"%VENV_PY%" -m pip install --disable-pip-version-check -r "%REQ_FILE%" pywin32 comtypes
if errorlevel 1 goto :pip_failed

rem Create a per-user Start Menu shortcut (no admin rights required).
if not exist "%START_MENU%" mkdir "%START_MENU%" >nul 2>nul
set "PS_SCRIPT=%TEMP%\ui_desktop_agent_shortcut_%RANDOM%.ps1"
> "%PS_SCRIPT%" echo $wsh = New-Object -ComObject WScript.Shell
>>"%PS_SCRIPT%" echo $lnk = $wsh.CreateShortcut('%SHORTCUT%')
>>"%PS_SCRIPT%" echo $lnk.TargetPath = '%VENV_PY%'
>>"%PS_SCRIPT%" echo $lnk.Arguments = '"%AGENT_PY%"'
>>"%PS_SCRIPT%" echo $lnk.WorkingDirectory = '%PROJECT_DIR%'
>>"%PS_SCRIPT%" echo $lnk.Description = 'Universal Importer Desktop Agent (127.0.0.1:8765)'
>>"%PS_SCRIPT%" echo $lnk.Save()
powershell -NoProfile -ExecutionPolicy Bypass -File "%PS_SCRIPT%"
if errorlevel 1 goto :shortcut_failed
if exist "%PS_SCRIPT%" del /f /q "%PS_SCRIPT%"
echo   Start Menu shortcut: %SHORTCUT%

echo(
echo   Done. Run the agent with either:
echo     "%VENV_PY%" "%AGENT_PY%"
echo     python desktop_agent\agent.py        ^(with the venv activated^)
echo     desktop_agent\run-agent.bat          ^(recommended launcher^)
echo   Agent listens on http://127.0.0.1:8765
echo(
echo   Optional shared secret: set UI_DESKTOP_AGENT_TOKEN to a random value to
echo   require an X-Agent-Token header (the importer must use the same value).
echo     setx UI_DESKTOP_AGENT_TOKEN "your-random-token"
echo   setx affects NEW shells only; run-agent.bat can also prompt for it.
echo(
goto :eof

:no_python
echo   ERROR: Python was not found on PATH. Install Python 3.10+ from python.org
echo          and make sure "python" is available, then re-run this script.
goto :fail

:old_python
echo   ERROR: Python 3.10+ is required (app.py uses modern type hints).
goto :fail

:no_pip
echo   ERROR: pip is not available for the Python on PATH.
goto :fail

:venv_failed
echo   ERROR: could not create the virtual environment at %VENV_DIR%.
goto :fail

:pip_failed
echo   ERROR: pip install failed. Check your internet connection / proxy and re-run.
echo          Re-running this installer is safe - it reuses the existing venv.
goto :fail

:shortcut_failed
if exist "%PS_SCRIPT%" del /f /q "%PS_SCRIPT%"
echo   WARNING: Start Menu shortcut could not be created; you can still run
echo            desktop_agent\run-agent.bat directly.
echo(
echo   Installed venv and packages are ready. Run:
echo     "%VENV_PY%" "%AGENT_PY%"
goto :eof

:fail
echo   Installation did not complete.
exit /b 1
