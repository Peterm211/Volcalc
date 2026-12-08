@echo off
REM Builds dist\VolCalc\VolCalc.exe (+ volcalc-cli.exe) and dist\VolCalc-windows.zip
REM Needs 64-bit (x64 / AMD64) Python 3.11-3.13 from python.org. Run from anywhere.
setlocal
cd /d "%~dp0\.."

for /f "delims=" %%A in ('python -c "import platform;print(platform.machine())"') do set ARCH=%%A
if /I not "%ARCH%"=="AMD64" (
  echo.
  echo ERROR: this Python is "%ARCH%", not AMD64.
  echo Some dependencies ^(lazrs, VTK^) have no prebuilt Windows-ARM64 packages.
  echo Install the "Windows installer (64-bit)" from python.org - it runs fine on ARM PCs via emulation -
  echo then run this script again with that Python, e.g.:  py -3.12 -m venv ...
  exit /b 1
)

if not exist .venv-build (
  python -m venv .venv-build || exit /b 1
)
call .venv-build\Scripts\activate.bat
python -m pip install --upgrade pip
pip install --only-binary=:all: numpy scipy shapely matplotlib rasterio pyproj "laspy>=2.4" lazrs PySide6 pyvista pyvistaqt pyogrio reportlab ezdxf pyinstaller || exit /b 1
pip install -e . --no-deps || exit /b 1

pyinstaller --noconfirm --clean packaging\volcalc.spec || exit /b 1
dist\VolCalc\volcalc-cli.exe selftest || (echo SELFTEST FAILED & exit /b 1)
copy /Y LICENSE dist\VolCalc\LICENSE.txt >nul
copy /Y THIRD_PARTY_NOTICES.md dist\VolCalc\THIRD_PARTY_NOTICES.md >nul
powershell -NoProfile -Command "Compress-Archive -Force -Path dist\VolCalc -DestinationPath dist\VolCalc-windows.zip"
REM build\ is PyInstaller's scratch folder - the exe in there does NOT run, so remove it to avoid confusion
rmdir /s /q build
echo.
echo Done:  dist\VolCalc\VolCalc.exe     (zip: dist\VolCalc-windows.zip)
explorer dist\VolCalc
