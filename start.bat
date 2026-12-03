@echo off
cd /d %~dp0
docker compose up -d --build
echo.
echo Admin panel: http://localhost:8080/admin
pause
