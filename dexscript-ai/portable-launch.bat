@echo off
setlocal
cd /d "%~dp0"
if exist "DexScript AI\DexScript AI.exe" (
  start "" "DexScript AI\DexScript AI.exe"
) else if exist "dist\DexScript AI\DexScript AI.exe" (
  start "" "dist\DexScript AI\DexScript AI.exe"
) else (
  echo DexScript AI executable was not found.
  echo Build the application on Windows with build_windows.ps1 first.
  pause
)
endlocal
