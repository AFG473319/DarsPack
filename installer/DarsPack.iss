; DarsPack Inno Setup script (نصب‌کننده‌ی ویندوزی درس‌پک).
;
; What it does: wraps the PyInstaller onedir folder (dist\DarsPack)
; into a single setup.exe that installs the app for the current user
; (no admin needed), adds Start Menu (+ optional desktop) shortcuts
; and an entry in Settings > Apps for clean uninstall. The app's own
; library still defaults to ~/Documents/DarsPackLibrary — no change.
;
; Why a per-user install: classmates may not have admin rights, and the
; demo laptop has little free disk. Program Files + admin would be the
; "official" default, but per-user (%LocalAppData%\Programs\DarsPack)
; works for everyone and the app is fully portable anyway.
;
; Build: installer\build-installer.bat (needs Inno Setup 6 — see
; docs/dependencies.md). Output: dist\DarsPack-Setup.exe (gitignored).
; Bump MyAppVersion together with src/darspack/__init__.py __version__:
; AppVersion here must be numeric-only (Inno requirement), so a beta
; suffix (e.g. 0.2.2-beta.1) lives in the git tag / release name only —
; scripts/check_release_tag.py enforces the pairing before publishing.
;
; [Setup]
; AppId is a stable GUID (generate once, never change after first
; release — it tells Windows "this is the same app" for upgrades).
#define MyAppName "DarsPack"
#define MyAppVersion "0.3.0"

[Setup]
AppId={{15da954e-9bf3-4804-85db-fe556307e417}
AppName=DarsPack
AppVersion={#MyAppVersion}
;VersionInfoVersion={#MyAppVersion}
AppPublisher=DarsPack
DefaultDirName={localappdata}\Programs\DarsPack
DefaultGroupName=DarsPack
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesInstallIn64BitMode=x64compatible
ArchitecturesAllowed=x64compatible
OutputDir=..\dist
OutputBaseFilename=DarsPack-Setup
SetupIconFile=..\src\darspack\assets\icon\darspack.ico
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayName=DarsPack
UninstallDisplayIcon={app}\DarsPack.exe
; CloseApplications (default yes, stated explicitly): let the Restart
; Manager close the GUI app gracefully on upgrade. The MCP server is a
; windowless console process it cannot close — see [Code] below.
CloseApplications=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional icons:"

[Files]
; The whole onedir build (exe + _internal/). The wildcard copies the
; folder's contents into {app}, preserving _internal\*.
Source: "..\dist\DarsPack\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\DarsPack"; Filename: "{app}\DarsPack.exe"; WorkingDir: "{app}"
Name: "{autodesktop}\DarsPack"; Filename: "{app}\DarsPack.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\DarsPack.exe"; Description: "Launch DarsPack"; Flags: nowait postinstall shellexec skipifsilent

[Code]
procedure StopMcpServer;
var
  ResultCode: Integer;
  Attempt: Integer;
begin
  { DarsPackMcp.exe is a windowless stdio process an AI client (OpenCode,
    Claude Code, ...) spawns per session; it locks the MCP exe and the
    shared _internal DLLs, and the Restart Manager cannot close it
    gracefully (there is no window to send a close message to), so the
    upgrade used to stall until it was killed from Task Manager. Force-
    stop it by image name before files are replaced; repeat a few times
    in case the client respawns it on a still-active session. A missing
    process (exit code 128) is expected and ignored. }
  for Attempt := 1 to 3 do
    Exec(ExpandConstant('{sys}\taskkill.exe'),
         '/F /IM DarsPackMcp.exe', '', SW_HIDE,
         ewWaitUntilTerminated, ResultCode);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  StopMcpServer;
  Result := '';
end;

function InitializeUninstall(): Boolean;
begin
  StopMcpServer;
  Result := True;
end;
