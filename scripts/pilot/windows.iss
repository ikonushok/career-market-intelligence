[Setup]
AppName=CMI
AppVersion=0.1.0rc7
DefaultDirName={localappdata}\Programs\CMI
PrivilegesRequired=lowest
OutputDir={#Output}
OutputBaseFilename={#Tag}-Setup
Compression=lzma2
[Files]
Source: "{#Source}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion
[Icons]
Name: "{userprograms}\CMI"; Filename: "{app}\CMI.exe"
