@echo off
cd /d "%~dp0"
set TVTESTER_CENTRAL_API_URL=http://127.0.0.1:8080
set TVTESTER_CENTRAL_BEARER_TOKEN=7ae1e485d78772ddf1c1e902b4f11bc6e891e03add4d2c47
python -m tvtester
pause