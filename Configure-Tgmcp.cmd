@echo off
setlocal
if not exist "%~dp0.venv\Scripts\python.exe" (
    echo Run Setup-Tgmcp.cmd first.
    exit /b 1
)
cd /d "%~dp0"
"%~dp0.venv\Scripts\python.exe" -I -m tgmcp configure
exit /b %errorlevel%
