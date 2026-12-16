@echo off
rem Build script (اسکریپت ساخت) — reproducible one-command Windows build.
rem Usage: installer\build.bat
cd /d "%~dp0.."
rem Fixed hash seed so identical inputs build identical artifacts.
set PYTHONHASHSEED=0
rem Drop stale output from previous builds before PyInstaller runs, so
rem files removed from the app cannot linger in dist\DarsPack.
if exist dist\DarsPack rmdir /s /q dist\DarsPack
if exist build rmdir /s /q build
.venv\Scripts\pyinstaller --noconfirm --clean installer\darspack.spec || exit /b 1
echo.
echo Build output: dist\DarsPack\DarsPack.exe
