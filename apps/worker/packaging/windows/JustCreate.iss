; Windows installer (Inno Setup 6). Built by packaging/windows/build.ps1, which passes:
;   /DAppVersion=0.1.0  /DSourceDir=<PyInstaller bundle>  /DOutputDir=<folder>  /DExtensionId=<Chrome Web Store id>
;   /DSign  (+ /Sjc=<signtool command>)  when a code-signing certificate is configured
;
; Per-user install (no admin prompt) to %LOCALAPPDATA%\Programs\JustCreate. After copying it runs
; `JustCreate.exe register` (host manifest + Chrome/Edge registry, external install, start at login),
; starts the app, and on a normal (not silent) install offers to open the Web Store page.
; Silent runs (/VERYSILENT, what the auto-updater uses) close the running app, replace it and start it again.
; The uninstaller runs `JustCreate.exe unregister` and stops the app; the library in %USERPROFILE%\JustCreate stays.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef SourceDir
  #define SourceDir "..\..\build\dist\JustCreate"
#endif
#ifndef OutputDir
  #define OutputDir "..\..\build\installer"
#endif
#ifndef ExtensionId
  #define ExtensionId ""
#endif
#if ExtensionId == ""
  #define StoreUrl "https://chromewebstore.google.com/search/JustCreate"
#else
  #define StoreUrl "https://chromewebstore.google.com/detail/" + ExtensionId
#endif

[Setup]
AppId={{6F1B8C52-3A0E-4D57-9C1B-7E2A4D9F0C11}
AppName=JustCreate
AppVersion={#AppVersion}
AppVerName=JustCreate {#AppVersion}
AppPublisher=JustCreate
VersionInfoVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\JustCreate
DisableDirPage=yes
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename=JustCreate-Setup-{#AppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\JustCreate.exe
UninstallDisplayName=JustCreate
CloseApplications=force
RestartApplications=no
#ifdef Sign
SignTool=jc
SignedUninstaller=yes
#endif

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\JustCreate"; Filename: "{app}\JustCreate.exe"

[Run]
Filename: "{app}\JustCreate.exe"; Parameters: "register"; Flags: runhidden waituntilterminated; StatusMsg: "Connecting JustCreate to Chrome and Edge..."
Filename: "{app}\JustCreate.exe"; Parameters: "--background"; Flags: nowait runasoriginaluser
Filename: "{#StoreUrl}"; Description: "Open the Chrome Web Store to add the JustCreate extension"; Flags: shellexec postinstall skipifsilent nowait runasoriginaluser

[UninstallRun]
Filename: "{app}\JustCreate.exe"; Parameters: "unregister"; Flags: runhidden waituntilterminated; RunOnceId: "Unregister"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM JustCreate.exe"; Flags: runhidden waituntilterminated; RunOnceId: "StopApp"

[Messages]
FinishedHeadingLabel=One last step: the browser extension
FinishedLabel=JustCreate is installed and running in the background.%n%nNext time you open Chrome it will ask about the JustCreate extension: click "Enable extension".%n%nOr add it now: tick the box below, then click "Add to Chrome" on the page that opens.
