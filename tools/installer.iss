[Setup]
AppName=Mitscreen
AppVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\Mitscreen
DefaultGroupName=Mitscreen
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
OutputDir=..\dist
OutputBaseFilename=Mitscreen-Setup-v{#AppVersion}
SetupIconFile=..\assets\mitscreen.ico
UninstallDisplayIcon={app}\Mitscreen.exe
Compression=lzma2
SolidCompression=yes

[Files]
Source: "..\dist\Mitscreen\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\Mitscreen"; Filename: "{app}\Mitscreen.exe"

[Run]
Filename: "{app}\Mitscreen.exe"; Description: "Launch Mitscreen"; Flags: nowait postinstall skipifsilent
