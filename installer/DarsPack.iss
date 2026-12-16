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
#define MyAppVersion "0.3.1"

[Setup]
AppId={{15da954e-9bf3-4804-85db-fe556307e417}
AppName=DarsPack
AppVersion={#MyAppVersion}
;VersionInfoVersion={#MyAppVersion}
AppPublisher=DarsPack
MinVersion=10.0
LicenseFile=..\LICENSE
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
  InstallDir: String;
  Args: String;
begin
  { DarsPackMcp.exe is a windowless stdio process an AI client (OpenCode,
    Claude Code, ...) spawns per session; it locks the MCP exe and the
    shared _internal DLLs, and the Restart Manager cannot close it
    gracefully (there is no window to send a close message to), so an
    upgrade stalls until it stops.
    Only the copy installed in THIS app folder is stopped: a portable
    build or a second install elsewhere keeps serving its session.
    Filtering is by ExecutablePath under the install dir, never by
    image name alone. Called from PrepareToInstall (the install or
    upgrade was confirmed) and from the uninstall step itself — never
    from InitializeUninstall, which runs before the user confirms and
    must not kill processes when the uninstall is cancelled. }
  InstallDir := ExpandConstant('{app}');
  Args := '-NoProfile -ExecutionPolicy Bypass -Command "'
    + 'Get-CimInstance Win32_Process -Filter ''Name="DarsPackMcp.exe"'' '
    + '| Where-Object { $_.ExecutablePath -like ''' + InstallDir + '\*'' } '
    + '| ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"';
  Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
       Args, '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;

function VersionPart(S: String; Index: Integer): Integer;
var
  P: Integer;
  Part: String;
begin
  Result := 0;
  while Index > 1 do
  begin
    P := Pos('.', S);
    if P = 0 then exit;
    Delete(S, 1, P);
    Index := Index - 1;
  end;
  P := Pos('.', S);
  if P > 0 then Part := Copy(S, 1, P - 1) else Part := S;
  if Part <> '' then Result := StrToIntDef(Part, 0);
end;

function IsOlderVersion(NewVersion, OldVersion: String): Boolean;
var
  I: Integer;
begin
  { True when NewVersion is numerically older than OldVersion
    (component-wise, missing components count as 0). }
  Result := False;
  for I := 1 to 4 do
  begin
    if VersionPart(NewVersion, I) < VersionPart(OldVersion, I) then
    begin
      Result := True;
      exit;
    end;
    if VersionPart(NewVersion, I) > VersionPart(OldVersion, I) then exit;
  end;
end;

function InstalledVersion: String;
begin
  { DisplayVersion of this app's existing install, when there is one
    (per-user installs register under HKCU). Empty when nothing is
    registered — a portable folder has no entry to compare against. }
  if not RegQueryStringValue(HKCU,
      'Software\Microsoft\Windows\CurrentVersion\Uninstall\{15da954e-9bf3-4804-85db-fe556307e417}_is1',
      'DisplayVersion', Result) then
    if not RegQueryStringValue(HKLM,
        'Software\Microsoft\Windows\CurrentVersion\Uninstall\{15da954e-9bf3-4804-85db-fe556307e417}_is1',
        'DisplayVersion', Result) then
      Result := '';
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Old: String;
begin
  Old := InstalledVersion;
  if (Old <> '') and IsOlderVersion('{#MyAppVersion}', Old) then
  begin
    { Returning a non-empty string aborts the install with this
      message — including silent installs, which must never quietly
      downgrade a newer installation. }
    Result := 'A newer version (' + Old + ') of DarsPack is already '
      + 'installed. This older version (' + '{#MyAppVersion}'
      + ') was not installed.';
    exit;
  end;
  StopMcpServer;
  Result := '';
end;

function InitializeUninstall(): Boolean;
begin
  { Deliberately no process stops here: this runs before the user can
    cancel the uninstall wizard, and a cancelled uninstall must leave
    a running MCP session untouched. }
  Result := True;
end;

procedure CurUninstallStepChanged(CurStep: TUninstallStep);
begin
  { The uninstall itself is under way (confirmed, files about to be
    removed): stop only this install's MCP copy so its locked files
    can be deleted. }
  if CurStep = usUninstall then
    StopMcpServer;
end;
