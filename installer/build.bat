@echo off
rem Build script (اسکریپت ساخت) — one-command Windows build.
rem Usage: installer\build.bat
rem PYTHONHASHSEED is fixed and timestamps are normalised where the
rem toolchain supports it, which helps reproducibility; identical
rem output across machines is not guaranteed (compiler, library and
rem filesystem differences still apply).
setlocal
cd /d "%~dp0.."
rem Fixed hash seed so identical inputs build more alike artifacts.
set PYTHONHASHSEED=0
rem Drop stale output from previous builds before PyInstaller runs, so
rem files removed from the app cannot linger in dist\DarsPack.
if exist dist\DarsPack rmdir /s /q dist\DarsPack
if errorlevel 1 (
  echo Removing old dist\DarsPack failed.
  exit /b 1
)
if exist build rmdir /s /q build
if errorlevel 1 (
  echo Removing old build folder failed.
  exit /b 1
)
.venv\Scripts\pyinstaller --noconfirm --clean installer\darspack.spec || exit /b 1
if not exist dist\DarsPack\DarsPack.exe (
  echo PyInstaller finished without dist\DarsPack\DarsPack.exe.
  exit /b 1
)
echo.
echo Build output: dist\DarsPack\DarsPack.exe
endlocal
