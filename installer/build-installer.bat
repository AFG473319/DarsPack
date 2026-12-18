@echo off
rem Build the Windows installer (ساخت نصب‌کننده‌ی ویندوزی) after the onedir build.
rem Usage: installer\build-installer.bat
rem Needs Inno Setup 6 (ISCC) — see docs/dependencies.md.
rem Intellect: this script never downloads or installs Inno Setup itself;
rem install it first with: winget install --id JRSoftware.InnoSetup -e
setlocal EnableDelayedExpansion
cd /d "%~dp0.."

if not exist dist\DarsPack\DarsPack.exe (
  echo dist\DarsPack\DarsPack.exe not found - running installer\build.bat first...
  call installer\build.bat || exit /b 1
)

rem A stale exe must never reach the installer: it has to be at least as
rem new as the version source, the packaging metadata and the spec.
rem Compare modification timestamps (%~tF) lexicographically — the
rem batch date/time format for this comparison is YYYY/MM/DD HH:MM.
for %%F in ("dist\DarsPack\DarsPack.exe") do set "EXE_TIME=%%~tF"
for %%M in ("src\darspack\__init__.py" "pyproject.toml" "installer\darspack.spec") do (
  if exist "%%~M" (
    for %%G in ("%%~M") do set "MARKER_TIME=%%~tG"
    if "!EXE_TIME!" LSS "!MARKER_TIME!" (
      echo dist\DarsPack\DarsPack.exe is older than %%~M - rebuild with installer\build.bat first.
      exit /b 1
    )
  )
)

set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if exist "%ISCC%" goto have_iscc
set "ISCC=%ProgramFiles%\Inno Setup 6\ISCC.exe"
if exist "%ISCC%" goto have_iscc
set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if exist "%ISCC%" goto have_iscc

echo.
echo Inno Setup 6 compiler (ISCC.exe) not found.
echo Install it once with:  winget install --id JRSoftware.InnoSetup -e
echo Then re-run installer\build-installer.bat
exit /b 1

:have_iscc

if exist dist\DarsPack-Setup.exe del /q dist\DarsPack-Setup.exe
"%ISCC%" /Q installer\DarsPack.iss || exit /b 1
if not exist dist\DarsPack-Setup.exe (
  echo Inno Setup finished without dist\DarsPack-Setup.exe.
  exit /b 1
)
echo.
echo Build output: dist\DarsPack-Setup.exe
endlocal
