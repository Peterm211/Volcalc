@echo off
REM Builds dist\VolCalc\VolCalc.exe (+ volcalc-cli.exe) and dist\VolCalc-windows.zip
REM Needs 64-bit (x64 / AMD64) Python 3.11-3.13 from python.org. Run from anywhere.
REM
REM   build_windows.bat           fast build: reuses the build environment and PyInstaller's cache
REM   build_windows.bat clean     full rebuild from scratch (after upgrading libraries, or if the exe acts stale)
REM   build_windows.bat update    install / upgrade the build libraries first (needed once after they change)
REM   build_windows.bat nozip     skip the zip (saves a little more time while testing)
REM   build_windows.bat notest    skip the frozen self-test
REM Options can be combined, e.g.  build_windows.bat update clean
setlocal EnableExtensions
cd /d "%~dp0\.."
set "T0=%TIME%"
set "CLEAN=" & set "UPDATE=" & set "ZIP=1" & set "TEST=1"
for %%A in (%*) do (
  if /I "%%A"=="clean" set "CLEAN=--clean"
  if /I "%%A"=="update" set "UPDATE=1"
  if /I "%%A"=="nozip" set "ZIP="
  if /I "%%A"=="notest" set "TEST="
)

for /f "delims=" %%A in ('python -c "import platform;print(platform.machine())"') do set ARCH=%%A
if /I not "%ARCH%"=="AMD64" (
  echo.
  echo ERROR: this Python is "%ARCH%", not AMD64.
  echo Some dependencies ^(lazrs, VTK^) have no prebuilt Windows-ARM64 packages.
  echo Install the "Windows installer (64-bit)" from python.org - it runs fine on ARM PCs via emulation -
  echo then run this script again with that Python, e.g.:  py -3.12 -m venv ...
  exit /b 1
)

REM --- build environment: created and filled once, then reused (VolCalc itself is an editable install, so
REM     code changes need no reinstall). "update" re-runs the install.
if not exist .venv-build (
  python -m venv .venv-build || exit /b 1
  set "UPDATE=1"
)
call .venv-build\Scripts\activate.bat
if not exist .venv-build\deps-installed.txt set "UPDATE=1"
REM a new VolCalc version may need a library the existing environment doesn't have yet: install it now
if not defined UPDATE (
  python packaging\check_deps.py || set "UPDATE=1"
)
if defined UPDATE (
  echo Installing build libraries...
  python -m pip install --upgrade pip --quiet
  pip install --only-binary=:all: numpy scipy shapely matplotlib rasterio pyproj "laspy>=2.4" lazrs PySide6 pyqtgraph pyvista pyvistaqt pyogrio reportlab ezdxf pyinstaller || exit /b 1
  pip install -e . --no-deps --quiet || exit /b 1
  pip freeze > .venv-build\deps-installed.txt
) else (
  echo Reusing the build environment ^(run "build_windows.bat update" to upgrade its libraries^)
)

REM --- PyInstaller. Its work folder (.build-cache) is kept between builds: unchanged libraries are not analysed
REM     or copied again. Only warnings are printed - the console itself slows PyInstaller down on Windows.
echo Building...
pyinstaller --noconfirm %CLEAN% --log-level WARN --workpath .build-cache --distpath dist packaging\volcalc.spec || exit /b 1
copy /Y LICENSE dist\VolCalc\LICENSE.txt >nul
copy /Y THIRD_PARTY_NOTICES.md dist\VolCalc\THIRD_PARTY_NOTICES.md >nul
if defined TEST (
  dist\VolCalc\volcalc-cli.exe selftest || (echo SELFTEST FAILED & exit /b 1)
  REM the self-test doesn't load the desktop app: check that its modules are all in the build too
  start "" /wait dist\VolCalc\VolCalc.exe --check-imports "%TEMP%\volcalc-gui-check.txt"
  if errorlevel 1 (
    echo GUI CHECK FAILED - VolCalc.exe can't load all of its modules:
    type "%TEMP%\volcalc-gui-check.txt"
    echo Try:  packaging\build_windows.bat update clean
    exit /b 1
  )
)
if defined ZIP (
  echo Zipping...
  if exist dist\VolCalc-windows.zip del dist\VolCalc-windows.zip
  REM tar (built into Windows 10/11) is many times faster than PowerShell's Compress-Archive
  tar -a -c -f dist\VolCalc-windows.zip -C dist VolCalc 2>nul || powershell -NoProfile -Command "Compress-Archive -Force -Path dist\VolCalc -DestinationPath dist\VolCalc-windows.zip"
)
REM an older version of this script left PyInstaller's scratch folder in build\ - the exe in there does NOT run
if exist build\volcalc rmdir /s /q build\volcalc
echo.
echo Done:  dist\VolCalc\VolCalc.exe     (started %T0%, finished %TIME%)
if defined ZIP echo       dist\VolCalc-windows.zip
echo Tip: if builds are still slow, Windows Security scanning every file is the usual cause. Excluding this
echo      folder (Settings - Virus ^& threat protection - Exclusions) typically halves the build time.
explorer dist\VolCalc
