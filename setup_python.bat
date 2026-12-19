@echo off
title Python Setup and Diagnostic
cd /d "%~dp0"
echo ========================================================
echo Configuring Python 3.13 + Django 5.2 LTS for Gynae Database...
echo ========================================================
echo.

echo Detecting Python 3.13 (or 3.12 fallback): > python_diagnostic.log
set "PY_CMD="
py -3.13 -V >> python_diagnostic.log 2>&1 && set "PY_CMD=py -3.13"
if not defined PY_CMD (
    py -3.12 -V >> python_diagnostic.log 2>&1 && set "PY_CMD=py -3.12"
)
if not defined PY_CMD (
    echo ERROR: Neither Python 3.13 nor Python 3.12 is installed. >> python_diagnostic.log
    echo ERROR: Please install Python 3.13 (officially supported by Django 5.2 LTS).
    pause
    exit /b 1
)

echo Using %PY_CMD% to build venv_new... >> python_diagnostic.log
%PY_CMD% -m venv venv_new >> python_diagnostic.log 2>&1

echo Installing project requirements in venv_new... >> python_diagnostic.log
".\venv_new\Scripts\python.exe" -m pip install --upgrade pip >> python_diagnostic.log 2>&1
".\venv_new\Scripts\python.exe" -m pip install -r requirements.txt >> python_diagnostic.log 2>&1

echo Testing Django check with venv_new: >> python_diagnostic.log
".\venv_new\Scripts\python.exe" manage.py check >> python_diagnostic.log 2>&1

echo Done! >> python_diagnostic.log
echo Finished! Check python_diagnostic.log.
pause
