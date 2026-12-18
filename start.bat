@echo off
REM Starts Practice Desk locally (no Docker). Opens two windows: backend (port 8000) and frontend (port 3000).
REM First time only: see README.md "Run locally" to install the backend and frontend dependencies.
set PYTHON=python
if exist "%USERPROFILE%\venvs\pd\Scripts\python.exe" set PYTHON=%USERPROFILE%\venvs\pd\Scripts\python.exe
start "Practice Desk backend" cmd /k "cd /d %~dp0backend && set PD_QUEUE_BACKEND=thread && "%PYTHON%" -m uvicorn app.main:app --port 8000"
start "Practice Desk frontend" cmd /k "cd /d %~dp0frontend && npm run dev"
echo.
echo Wait about 20 seconds, then open http://localhost:3000
