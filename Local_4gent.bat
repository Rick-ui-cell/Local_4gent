@echo off
setlocal EnableExtensions
title Local_4gent
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" if exist ".env" (
  ".venv\Scripts\python.exe" "setup_wizard.py" --needs-splash >nul 2>nul
  if not errorlevel 1 goto launch
)
if /i "%LOCAL_4GENT_NO_SPLASH%"=="1" goto console_setup
if not exist "scripts\splash.ps1" goto console_setup
where powershell.exe >nul 2>nul
if errorlevel 1 goto console_setup

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\splash.ps1"
set "SPLASH_EXIT=%ERRORLEVEL%"
if "%SPLASH_EXIT%"=="0" goto launch
if "%SPLASH_EXIT%"=="3" goto console_setup
if "%SPLASH_EXIT%"=="2" goto cancelled
goto setup_failed

:console_setup
echo.
echo  Local_4gent - first-time setup
echo  --------------------------------
echo.
if exist ".venv\Scripts\python.exe" goto launch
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
if /i "%LOCAL_4GENT_NO_WINGET%"=="1" goto no_python_manual
set "INSTALL_PY="
set /p "INSTALL_PY=Install Python 3.13 automatically with winget now? [Y/N]: "
if /i "%INSTALL_PY%"=="Y" goto winget_install
if /i "%INSTALL_PY%"=="YES" goto winget_install
goto no_python_manual

:winget_install
where winget >nul 2>nul
if errorlevel 1 goto winget_missing
echo  Installing Python 3.13 with winget...
winget install -e --id Python.Python.3.13 --scope user --accept-source-agreements --accept-package-agreements
if errorlevel 1 goto winget_failed
set "PATH=%LOCALAPPDATA%\Programs\Python\Python313;%LOCALAPPDATA%\Programs\Python\Python313\Scripts;%PATH%"
call :find_python
if defined BASE_PY goto have_python
echo.
echo  Python was installed. Close this window and double-click Local_4gent.bat again.
echo.
pause
endlocal & exit /b 1

:have_python
echo  Creating the private Python environment (.venv)...
%BASE_PY% -m venv ".venv"
if errorlevel 1 goto venv_failed
if not exist ".venv\Scripts\python.exe" goto venv_failed
goto launch

:winget_missing
echo.
echo  winget was not found on this PC.
goto no_python_manual

:winget_failed
echo.
echo  Automatic Python installation did not finish.
goto no_python_manual

:no_python_manual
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

:cancelled
echo.
echo  Setup was cancelled. Double-click Local_4gent.bat to try again.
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
