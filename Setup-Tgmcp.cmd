@echo off
setlocal
where py.exe >nul 2>nul
if errorlevel 1 goto fallback
py -3.13 -I "%~dp0setup_tgmcp.py" %*
exit /b %errorlevel%
:fallback
python -I "%~dp0setup_tgmcp.py" %*
exit /b %errorlevel%
