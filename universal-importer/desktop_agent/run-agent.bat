@echo off
setlocal EnableExtensions
title Universal Importer - Desktop Agent

rem Run from the project root so relative paths inside agent.py behave.
cd /d "%~dp0.."

set "VENV_PY=%~dp0.venv\Scripts\python.exe"
if exist "%VENV_PY%" (
    set "PY=%VENV_PY%"
) else (
    set "PY=python"
)

if not defined UI_DESKTOP_AGENT_TOKEN goto :ask_token
goto :run

:ask_token
echo   Optional shared secret for the Desktop Agent.
echo   Leave empty to run without token authentication.
echo   (Input is visible on screen; use setx UI_DESKTOP_AGENT_TOKEN for a
echo    persistent, pre-configured value.)
set "TOKEN="
set /p "TOKEN=Agent token (Enter = none): "
if defined TOKEN set "UI_DESKTOP_AGENT_TOKEN=%TOKEN%"

:run
echo(
echo   Starting Desktop Agent on http://127.0.0.1:8765 with %PY%
echo(
"%PY%" "%~dp0agent.py"
if errorlevel 1 (
    echo(
    echo   Agent exited with an error. Check the message above.
    pause
)
exit /b 0
