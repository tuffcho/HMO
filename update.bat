@echo off
setlocal
cd /d %~dp0
echo ================================================
echo   HMO - update
echo ================================================
echo.

where git >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Git is not installed. Install it from https://git-scm.com/download/win
  goto :fail
)
where docker >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Docker is not installed or not in PATH.
  goto :fail
)
docker info >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Docker Desktop is not running. Start it and try again.
  goto :fail
)

echo [1/3] Downloading the latest version...
rem --autostash keeps your local changes (e.g. the admin password in docker-compose.yml)
git pull --rebase --autostash
if errorlevel 1 (
  echo [ERROR] git pull failed. See the message above.
  goto :fail
)

echo.
echo [2/3] Rebuilding and restarting the container...
docker compose up -d --build
if errorlevel 1 (
  echo [ERROR] docker compose failed. See the message above.
  goto :fail
)

echo.
echo [3/3] Cleaning old images...
docker image prune -f >nul 2>nul

echo.
echo Done. The votes in the data folder are kept.
echo Admin panel: http://localhost:8080/admin
echo.
pause
exit /b 0

:fail
echo.
pause
exit /b 1
