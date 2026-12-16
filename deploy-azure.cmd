@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0deploy-azure.ps1"
if errorlevel 1 (
    echo Update failed. Check the message above.
    pause
    exit /b 1
)
echo Update complete.
pause
