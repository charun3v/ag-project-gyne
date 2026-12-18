@echo off
setlocal
cd /d "%~dp0"
set HTTPS_PORT=8002
set BACKEND_PORT=18002
set SERVER_IP=192.168.5.99

title Gynae Oncology Database LAN HTTPS Proxy (%SERVER_IP%:%HTTPS_PORT%)

echo ========================================================
echo   Gynaecological Oncology Database — LAN HTTPS Server
echo ========================================================

if not exist ".venv\Scripts\python.exe" (
    echo [1/5] Creating Python virtual environment...
    py -m venv .venv
    if errorlevel 1 (
        echo ERROR: Failed to create .venv. Ensure Python 3.10+ is installed and in PATH.
        pause
        exit /b 1
    )
    echo [2/5] Installing Python dependencies...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt openpyxl waitress whitenoise
    if errorlevel 1 (
        echo ERROR: Failed to install requirements.
        pause
        exit /b 1
    )
) else (
    echo [1/5] Using existing .venv...
)

".venv\Scripts\python.exe" -c "import waitress, openpyxl, whitenoise" >nul 2>&1
if errorlevel 1 (
    echo [2/5] Installing missing waitress / openpyxl / whitenoise packages...
    ".venv\Scripts\python.exe" -m pip install waitress openpyxl whitenoise
    if errorlevel 1 (
        echo ERROR: Failed to install server packages.
        pause
        exit /b 1
    )
)

if not exist ".env" (
    echo Creating initial production .env file...
    ".venv\Scripts\python.exe" -c "import secrets; print('DJANGO_SECRET_KEY=' + secrets.token_urlsafe(50)); print('DJANGO_DEBUG=False'); print('USE_SQLITE=True'); print('DJANGO_HTTPS=True'); print('LAN_HTTPS_PORT=8002')" > .env
)

set DJANGO_HTTPS=True
set LAN_HTTPS_PORT=%HTTPS_PORT%
set DJANGO_DEBUG=False
set DJANGO_CSRF_TRUSTED_ORIGINS=https://%SERVER_IP%:%HTTPS_PORT%,https://localhost:%HTTPS_PORT%,https://127.0.0.1:%HTTPS_PORT%

echo [3/5] Running migrations, collecting static files, and checking Django...
".venv\Scripts\python.exe" manage.py migrate --noinput
if errorlevel 1 (
    echo ERROR: Database migration failed.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" manage.py collectstatic --noinput
".venv\Scripts\python.exe" manage.py check
if errorlevel 1 (
    echo ERROR: Django system check failed.
    pause
    exit /b 1
)

set "CADDY_BIN="
if exist "caddy\caddy.exe" set "CADDY_BIN=caddy\caddy.exe"
if "%CADDY_BIN%"=="" (
    where caddy >nul 2>&1 && set "CADDY_BIN=caddy"
)
if "%CADDY_BIN%"=="" (
    echo [4/5] Downloading Caddy for Windows to caddy\caddy.exe...
    if not exist "caddy" mkdir caddy
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Invoke-WebRequest -Uri 'https://caddyserver.com/api/download?os=windows&arch=amd64' -OutFile 'caddy\caddy.exe'"
    if errorlevel 1 (
        echo ERROR: Could not download Caddy automatically.
        echo Please download caddy_windows_amd64.exe from https://caddyserver.com/download
        echo and place it at: %~dp0caddy\caddy.exe
        pause
        exit /b 1
    )
    set "CADDY_BIN=caddy\caddy.exe"
) else (
    echo [4/5] Using Caddy at %CADDY_BIN%
)

echo [5/5] Starting Waitress backend on 127.0.0.1:%BACKEND_PORT%...
start "Gynae Waitress Backend (127.0.0.1:%BACKEND_PORT%)" cmd /k "cd /d ""%~dp0"" && set DJANGO_HTTPS=True && set LAN_HTTPS_PORT=%HTTPS_PORT% && set DJANGO_DEBUG=False && set DJANGO_CSRF_TRUSTED_ORIGINS=https://%SERVER_IP%:%HTTPS_PORT%,https://localhost:%HTTPS_PORT%,https://127.0.0.1:%HTTPS_PORT% && "".venv\Scripts\python.exe"" -m waitress --host=127.0.0.1 --port=%BACKEND_PORT% --threads=16 --connection-limit=1000 gynae_oncology.wsgi:application"

echo.
echo ========================================================================
echo   Gynae Database HTTPS URL: https://%SERVER_IP%:%HTTPS_PORT%
echo   Internal CA Root Cert (after startup):
echo     %%AppData%%\Caddy\pki\authorities\local\root.crt
echo   (Close BOTH windows when restarting after a code update.)
echo ========================================================================
echo.
"%CADDY_BIN%" run --config Caddyfile --adapter caddyfile
pause
