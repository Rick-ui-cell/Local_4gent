@echo off
setlocal EnableExtensions
title Local_4gent
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" goto launch

echo.
echo  Local_4gent - first-time setup
echo  --------------------------------
echo.

call :find_python
if not defined BASE_PY goto no_python

echo  Creating the private Python environment (.venv)...
%BASE_PY% -m venv ".venv"
if errorlevel 1 goto venv_failed
if not exist ".venv\Scripts\python.exe" goto venv_failed

:launch
".venv\Scripts\python.exe" "setup_wizard.py" --ensure
if errorlevel 1 goto setup_failed

".venv\Scripts\python.exe" "agent.py" %*
set "L4G_EXIT=%ERRORLEVEL%"
if not "%L4G_EXIT%"=="0" goto app_failed
endlocal & exit /b 0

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

:no_python
echo.
echo  Python 3.11 or newer was not found on this PC.
echo.
echo  Install Python 3.13 (no admin required) by pasting this into a terminal:
echo      winget install -e --id Python.Python.3.13
echo.
echo  Or download it from: https://www.python.org/downloads/windows/
echo  After installing, close this window and double-click Local_4gent.bat again.
echo.
pause
endlocal & exit /b 1

:venv_failed
echo.
echo  Could not create the Python environment in:
echo      "%~dp0.venv"
echo  Check that this folder is writable and Python 3.11+ is installed, then try again.
echo.
pause
endlocal & exit /b 1

:setup_failed
echo.
echo  Setup did not finish. Read the message above, fix the problem, and run
echo  Local_4gent.bat again. Existing .env, state and browser profiles were not changed.
echo.
pause
endlocal & exit /b 1

:app_failed
echo.
echo  Local_4gent exited with code %L4G_EXIT%.
echo.
pause
endlocal & exit /b %L4G_EXIT%
