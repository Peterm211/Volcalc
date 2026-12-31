@echo off
REM Starts VolCalc from its source code - no exe build needed. Double-click it, or drop a point cloud,
REM DEM or project (.vcproj) onto it to open that file.
REM
REM   run_volcalc.bat                  start VolCalc
REM   run_volcalc.bat site.vcproj      open a project (or a .las / .laz / .tif surface)
REM   run_volcalc.bat console          keep this window open to see error messages
REM   run_volcalc.bat update           install / upgrade VolCalc's libraries first
REM
REM The first run finds a suitable Python, creates an environment for VolCalc in .venv-build (shared with
REM packaging\build_windows.bat) and installs the libraries, which takes a few minutes. Later runs start straight
REM away; a new VolCalc version that needs a new library installs it automatically.
REM Needs the standard 64-bit (x64) Python 3.11-3.14 from python.org. Several Pythons may be installed: the first
REM suitable one is used (via the "py" launcher, newest supported version first).
setlocal EnableExtensions
set "HERE=%~dp0"

REM --- arguments (read before changing folder, so a relative file path still works)
set "CONSOLE=" & set "UPDATE=" & set "FILE="
:args
if "%~1"=="" goto argsdone
if /I "%~1"=="console" (
  set "CONSOLE=1"
) else if /I "%~1"=="update" (
  set "UPDATE=1"
) else (
  set "FILE=%~f1"
)
shift /1
goto args
:argsdone

cd /d "%HERE%"
set "VENV=%HERE%.venv-build"
set "PY=%VENV%\Scripts\python.exe"
set "CHECK=%HERE%packaging\check_python.py"

REM --- the Python environment: created once. One made with an unsuitable Python (e.g. by an earlier failed run)
REM     is made again.
if not exist "%PY%" goto makeenv
"%PY%" "%CHECK%" >nul 2>&1
if not errorlevel 1 goto haveenv
echo The Python environment in .venv-build was made with a Python VolCalc can't use:
"%PY%" "%CHECK%"
echo Making a new one...
rmdir /s /q "%VENV%"
if exist "%VENV%" (
  echo Could not remove the .venv-build folder. Close any VolCalc windows, delete it, and run this again.
  goto fail
)

:makeenv
set "BASEPY="
for %%C in ("py -3.13" "py -3.12" "py -3.11" "py -3.14" "python" "py -3") do (
  if not defined BASEPY (
    %%~C "%CHECK%" >nul 2>&1 && set "BASEPY=%%~C"
  )
)
if defined BASEPY goto havepy
echo.
echo No suitable Python was found. VolCalc needs the standard 64-bit Python 3.11 to 3.14 from python.org:
echo   https://www.python.org/downloads/windows/  -  "Windows installer (64-bit)", Python 3.12 or 3.13
echo On a Windows-on-ARM PC ^(Snapdragon^) install that x64 version too: it runs through emulation. The ARM64
echo version can't be used because some libraries ^(LAZ support, the 3D view^) have no ARM64 packages.
echo.
echo Pythons found on this PC:
for %%C in ("python" "py -3") do %%~C "%CHECK%" 2>nul
py -0p 2>nul
goto fail

:havepy
echo Using:
%BASEPY% "%CHECK%"
echo Creating the Python environment ^(first run^)...
%BASEPY% -m venv "%VENV%" || goto fail
set "UPDATE=1"

:haveenv
REM --- libraries: installed when something is missing, or with "update". Ready-made packages only
REM     (--only-binary): nothing is compiled, so a mismatch gives a clear message instead of compiler errors.
if not defined UPDATE (
  "%PY%" packaging\check_deps.py --gui >nul 2>&1 || set "UPDATE=1"
)
if not defined UPDATE goto start
echo Installing VolCalc's libraries - this takes a few minutes the first time...
"%PY%" -m pip install --upgrade pip --quiet
"%PY%" -m pip install --only-binary=:all: -e ".[all]"
if errorlevel 1 (
  echo.
  echo Installing the libraries failed. The Python in use is:
  "%PY%" "%CHECK%"
  echo If the messages above say "No matching distribution found", that library has no ready-made package
  echo for this Python: install the 64-bit Python 3.12 or 3.13 from python.org, delete the .venv-build folder
  echo and run this again. Otherwise check the internet connection and try again.
  goto fail
)
"%PY%" packaging\check_deps.py --gui || goto fail

:start
if defined CONSOLE (
  echo Starting VolCalc ^(close the VolCalc window to return here^)...
  if defined FILE ("%PY%" -m volcalc gui "%FILE%") else ("%PY%" -m volcalc gui)
  echo.
  echo VolCalc has closed.
  pause
  exit /b 0
)
if defined FILE (
  start "" "%VENV%\Scripts\pythonw.exe" -m volcalc gui "%FILE%"
) else (
  start "" "%VENV%\Scripts\pythonw.exe" -m volcalc gui
)
exit /b 0

:fail
echo.
echo VolCalc could not be started - see the messages above. "run_volcalc.bat update" re-installs the libraries;
echo "run_volcalc.bat console" shows VolCalc's own error messages.
pause
exit /b 1
