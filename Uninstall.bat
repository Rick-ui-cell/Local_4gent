@echo off
setlocal EnableExtensions
title Local_4gent - Uninstall
cd /d "%~dp0"

if not exist "setup_wizard.py" goto missing_wizard

call :find_python
if not defined BASE_PY goto no_python

%BASE_PY% "setup_wizard.py" --uninstall
set "L4G_EXIT=%ERRORLEVEL%"
if "%L4G_EXIT%"=="0" goto success

echo.
echo  Uninstall was cancelled or did not finish completely.
echo  Read the messages above, then run Uninstall.bat again if needed.
echo.
pause
endlocal & exit /b %L4G_EXIT%

:success
echo.
echo  Done. You can close this window, or delete this folder manually:
echo      "%~dp0"
echo.
pause
endlocal & exit /b 0

:missing_wizard
echo.
echo  setup_wizard.py was not found next to Uninstall.bat.
echo  Keep both files together and run Uninstall.bat again.
echo.
pause
endlocal & exit /b 1

:no_python
echo.
echo  Python 3.11 or newer was not found on this PC, so the uninstaller
echo  cannot run. Remove Local_4gent manually:
echo    1. Delete: "%LOCALAPPDATA%\Local_4gent\bin\l4g.cmd"
echo    2. Remove "%LOCALAPPDATA%\Local_4gent\bin" from your user PATH
echo       in Windows Environment Variables.
echo    3. Delete this folder, including .env and state if you want to
echo       remove your local data.
echo.
pause
endlocal & exit /b 1

:find_python
set "BASE_PY="
where py >nul 2>nul
if errorlevel 1 goto try_python
py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
if not errorlevel 1 set "BASE_PY=py -3"
if defined BASE_PY goto :eof

:try_python
where python >nul 2>nul
if errorlevel 1 goto try_python3
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
if not errorlevel 1 set "BASE_PY=python"
if defined BASE_PY goto :eof

:try_python3
where python3 >nul 2>nul
if errorlevel 1 goto :eof
python3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul
if not errorlevel 1 set "BASE_PY=python3"
goto :eof
