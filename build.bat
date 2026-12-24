@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" goto missing

echo Building VexClick.exe with PyInstaller...
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean VexClick.spec
if errorlevel 1 goto failed

if not exist "dist\VexClick.exe" goto failed
for %%I in ("dist\VexClick.exe") do echo Built: %%~fI ^(%%~zI bytes^)
exit /b 0

:missing
echo Project virtual environment not found. Run the setup commands in README.md first.
exit /b 1

:failed
echo PyInstaller build failed.
exit /b 1
