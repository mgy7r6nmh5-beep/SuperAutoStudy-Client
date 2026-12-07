; ============================================================
;  SuperAutoStudy - Inno Setup 6 installer script
;
;  IMPORTANT: keep this file pure ASCII.
;  (The launcher is launch.cmd - an ASCII-named copy - precisely
;   so that no non-ASCII literal is needed here. The user-facing
;   Chinese-named entry script is picked up by the SuperAutoStudy\*
;   wildcard in [Files] and is never referenced literally.)
;
;  Build: copy this file into dist-portable\ (the folder that contains the
;         SuperAutoStudy\ tree), then run:
;             ISCC.exe _setup.iss
;         Source paths below are relative to the script's own folder.
; ============================================================

#define MyAppName "SuperAutoStudy"
#define MyAppVersion "1.0.23"
#define MyAppPublisher "SuperAutoStudy"
#define MyAppExeName "launch.cmd"

[Setup]
; {{ is an escaped literal { for AppId
AppId={{DDB7F142-00BF-421F-A21D-85E3782A97A0}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
AllowNoIcons=yes
; Install per-user, no admin prompt needed.
PrivilegesRequired=lowest
OutputDir=.
OutputBaseFilename=SuperAutoStudy-Setup-1.0.23
SetupIconFile=SuperAutoStudy\app.ico
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayName={#MyAppName}
UninstallDisplayIcon={app}\app.ico
MinVersion=10.0
SetupLogging=yes
; OTA stops java/python/mysqld in the app dir; do not let RestartManager
; abort a silent install just because some leftover process is open.
CloseApplications=no
RestartApplications=no

[Languages]
Name: "chinese"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: checkedonce

[Files]
; Overwrite everything else, but keep live database and user settings.
;
; my.ini is deliberately NOT shipped: the copy inside the payload carries the
; packager's absolute basedir/datadir, and mysqld launched with it reads a
; datadir that only exists on the build machine. client/server.py rewrites
; my.ini from the real install root on every start (Services.ensure_my_ini).
Source: "SuperAutoStudy\*"; Excludes: "client\data.db,client\data.db-wal,client\data.db-shm,client\data.db.bak,client\ai-config.json,client\engine.log,client\settings.json,my.ini,diag-report.txt,*__pycache__*,*.pyc,app\live.log,app\app.log,app\boot.log,app\ai-config.json,app\ai-config.json.bak,app\quiz-dump\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; IconFilename: "{app}\app.ico"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; IconFilename: "{app}\app.ico"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent shellexec

[UninstallDelete]
Type: files; Name: "{app}\my.ini"
Type: files; Name: "{app}\app\live.log"
Type: files; Name: "{app}\app\app.log"
Type: files; Name: "{app}\app\boot.log"
