@echo off
setlocal
if not exist "%~dp0.venv\Scripts\python.exe" (
    echo Run Setup-Tgmcp.cmd first.
    exit /b 1
)
echo Start only after any previous Telegram MCP process has been stopped by its owner.
cd /d "%~dp0"
"%~dp0.venv\Scripts\python.exe" -I -m tgmcp serve --open-dashboard
exit /b %errorlevel%
