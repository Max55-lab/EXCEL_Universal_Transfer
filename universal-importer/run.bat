@echo off
cd /d "%~dp0"
title Universal Importer
echo.
echo   Universal Importer - pokretanje...
echo   Otvorit ce se http://127.0.0.1:5000
echo.
start "" http://127.0.0.1:5000
python app.py
pause
