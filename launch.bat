@echo off
setlocal
set "APP_DIR=%~dp0"
if exist "%APP_DIR%FootyNotifier.exe" (
    start "" "%APP_DIR%FootyNotifier.exe" %*
) else (
    start "" "%APP_DIR%.venv\Scripts\pythonw.exe" -m app.main %*
)
