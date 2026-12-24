@echo off
setlocal
rem Starts the Medium-integrity VexClick 1.1.0 copy.
rem Executables inside a Low-integrity folder (such as this workspace) cannot
rem inject mouse buttons into normal-integrity windows because Windows UIPI
rem drops the input. The copy under LOCALAPPDATA has the normal label.
set "APP=%LOCALAPPDATA%\VexClick\VexClick.exe"
if not exist "%APP%" (
  echo VexClick 1.1.0 working copy was not found at:
  echo   %APP%
  echo Copy dist\VexClick.exe there ^(or run it as administrator^) and try again.
  pause
  exit /b 1
)
start "" "%APP%"
exit /b 0
