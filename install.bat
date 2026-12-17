@echo off
setlocal
title Edge Trader for Schwab: install
cd /d "%~dp0"

echo Edge Trader for Schwab: install
echo.
echo This gets Python 3.13 if needed, installs the app, puts a shortcut on your desktop, then helps
echo you add your Schwab keys and sign in. It sends no orders and changes nothing in your Schwab account.
echo.

rem ---- 1. Python 3.11 to 3.13 (3.13 is the tested version) ----
call :find_python
if defined PYEXE goto :have_python

echo Python 3.11 to 3.13 was not found on this PC. Edge Trader needs Python, free from python.org.
where winget >nul 2>nul
if errorlevel 1 goto :no_winget
choice /c YN /m "Install Python 3.13 now with winget, Windows' own package installer"
if errorlevel 2 goto :no_python
echo.
winget install --id Python.Python.3.13 --exact --scope user --source winget
echo.
call :find_python
if defined PYEXE goto :have_python
echo Python was installed, but this window cannot see it yet.
echo Close this window and run install.bat again.
goto :fail

:have_python
echo Using Python: %PYEXE%
echo.
rem setup.bat calls "python": put the Python found above first on the PATH of this window only.
for %%D in ("%PYEXE%") do set "PYDIR=%%~dpD"
set "PATH=%PYDIR%;%PYDIR%Scripts;%PATH%"

rem ---- 2. The app's own setup (.venv, packages, .env) ----
set "EDGE_SETUP_NOPAUSE=1"
call "%~dp0setup.bat"
if errorlevel 1 goto :fail
echo.

rem ---- 3. Desktop shortcut ----
set "EDGE_DIR=%~dp0"
powershell -NoProfile -Command "$d = [Environment]::GetFolderPath('Desktop'); $l = Join-Path $d 'Edge Trader for Schwab.lnk'; if (Test-Path $l) { Write-Host 'Desktop shortcut already there, left as it is.'; exit }; $s = (New-Object -ComObject WScript.Shell).CreateShortcut($l); $s.TargetPath = Join-Path $env:EDGE_DIR 'launch.bat'; $s.WorkingDirectory = $env:EDGE_DIR; $s.IconLocation = Join-Path $env:EDGE_DIR 'assets\companion.ico'; $s.WindowStyle = 7; $s.Save(); Write-Host 'Desktop shortcut created: Edge Trader for Schwab'"
echo.

rem ---- 4. Schwab App Key and Secret ----
call :keys_filled
if not errorlevel 1 goto :keys_done
echo Next: your Schwab App Key and Secret. Create a free app at https://developer.schwab.com first;
echo the README section "Your Schwab app" lists every step:
echo   https://github.com/simonro/edge-trader-for-schwab#your-schwab-app
echo.
choice /c YN /m "Open .env in Notepad now to paste them (save, then close Notepad)"
if errorlevel 2 goto :later
start "" /wait notepad ".env"
call :keys_filled
if errorlevel 1 goto :later

:keys_done
echo.
rem ---- 5. Sign in to Schwab, then start ----
choice /c YN /m "Sign in to Schwab now"
if errorlevel 2 goto :later_login
".venv\Scripts\python.exe" -m companion.login
if errorlevel 1 goto :later_login
echo.
choice /c YN /m "Start Edge Trader now"
if errorlevel 2 goto :done
call "%~dp0launch.bat"
goto :done

:later
echo.
echo Install finished. Still to do:
echo   1. Put your Schwab App Key and Secret in .env, in this folder
echo   2. Run login.bat to sign in to Schwab
echo   3. Start Edge Trader from the desktop shortcut, or launch.bat
goto :done

:later_login
echo.
echo Install finished. Still to do: run login.bat to sign in to Schwab, then start Edge Trader from
echo the desktop shortcut, or launch.bat.
goto :done

:done
echo.
echo Schwab's sign-in lasts 7 days: run login.bat again about once a week.
echo.
pause
exit /b 0

:no_winget
echo winget is not available on this PC, so Python cannot be installed for you.
:no_python
echo Install Python 3.13 from https://www.python.org/downloads/ and tick "Add python.exe to PATH",
echo then run install.bat again.
goto :fail

:fail
echo.
echo Install stopped. Fix the problem above and run install.bat again; finished steps are skipped.
pause
exit /b 1

rem ---- Helpers ----

rem Sets PYEXE to a Python 3.11 to 3.13, newest first. Never runs the Microsoft Store "python" alias,
rem which opens the Store instead of answering.
:find_python
set "PYEXE="
for %%V in (313 312 311) do call :try_exe "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe"
for %%V in (3.13 3.12 3.11) do call :try_exe "%LOCALAPPDATA%\Python\pythoncore-%%V-64\python.exe"
for %%V in (313 312 311) do call :try_exe "%ProgramFiles%\Python%%V\python.exe"
for /f "delims=" %%P in ('where python 2^>nul ^| findstr /v /i "\\WindowsApps\\"') do call :try_exe "%%P"
exit /b 0

:try_exe
if defined PYEXE exit /b 0
if not exist "%~1" exit /b 0
"%~1" -c "import sys; sys.exit(0 if (3, 11) <= sys.version_info[:2] < (3, 14) else 1)" >nul 2>nul
if errorlevel 1 exit /b 0
set "PYEXE=%~1"
exit /b 0

rem errorlevel 0 when .env has both an App Key and a Secret, 1 otherwise.
:keys_filled
if not exist ".env" exit /b 1
findstr /r /c:"^SCHWAB_APP_KEY=..*" ".env" >nul || exit /b 1
findstr /r /c:"^SCHWAB_APP_SECRET=..*" ".env" >nul || exit /b 1
exit /b 0
