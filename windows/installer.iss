; One installer for every Windows PC (Intel/AMD and ARM): iscc windows\installer.iss
; after windows\build.py. Installs for the current user, without administrator rights.
#define Version Trim(FileRead(FileOpen(SourcePath + "version.txt")))
#define ActualVersion "26.12.0"
#define Payload SourcePath + "..\build\payload"

[Setup]
AppId={{7E0B2C52-6A0E-4B57-9D3B-0F2B1D6C8A41}
AppName=Family Finance
AppVersion={#Version}
AppVerName=Family Finance {#Version}
AppPublisher=redrob2
VersionInfoVersion={#Version}
DefaultDirName={autopf}\Family Finance
DisableProgramGroupPage=yes
DisableDirPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible or arm64
ArchitecturesInstallIn64BitMode=x64compatible or arm64
MinVersion=10.0.17763
AppMutex=FamilyFinanceWindowsApp
CloseApplications=no
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\app\windows\icon.ico
OutputDir=..\build
OutputBaseFilename=FamilyFinance-Setup-{#Version}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern

[Messages]
WelcomeLabel2=This installs [name/ver] on your PC, with everything it needs.%n%nIt works with Actual Budget for Windows. Your data stays on this PC, and updating keeps it.

[Tasks]
Name: desktop; Description: "Add a desktop shortcut"
Name: actual; Description: "Also download and install Actual Budget {#ActualVersion} (about 125 MB, from its official GitHub page)"; Check: not ActualInstalled

[InstallDelete]
Type: filesandordirs; Name: "{app}\app"
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\node"

[Files]
Source: "{#Payload}\app\*"; DestDir: "{app}\app"; Flags: recursesubdirs createallsubdirs ignoreversion
Source: "{#Payload}\x64\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion; Check: not IsArm64
Source: "{#Payload}\arm64\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion; Check: IsArm64

[Icons]
Name: "{autoprograms}\Family Finance"; Filename: "{app}\python\pythonw.exe"; Parameters: """{app}\app\windows\launch.py"" --installed"; WorkingDir: "{app}\app"; IconFilename: "{app}\app\windows\icon.ico"
Name: "{autodesktop}\Family Finance"; Filename: "{app}\python\pythonw.exe"; Parameters: """{app}\app\windows\launch.py"" --installed"; WorkingDir: "{app}\app"; IconFilename: "{app}\app\windows\icon.ico"; Tasks: desktop

[Run]
Filename: "{tmp}\ActualSetup.exe"; StatusMsg: "Installing Actual Budget..."; Tasks: actual; Check: ActualDownloaded
Filename: "{app}\python\pythonw.exe"; Parameters: """{app}\app\windows\launch.py"" --installed"; WorkingDir: "{app}\app"; Description: "Open Family Finance"; Flags: postinstall nowait skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}"

[Code]
var
  DownloadPage: TDownloadWizardPage;

function ActualInstalled: Boolean;
begin
  Result := FileExists(ExpandConstant('{localappdata}\Programs\desktop-electron\Actual.exe')) or
            FileExists(ExpandConstant('{localappdata}\Programs\Actual\Actual.exe')) or
            FileExists(ExpandConstant('{commonpf64}\Actual\Actual.exe'));
end;

function ActualDownloaded: Boolean;
begin
  Result := FileExists(ExpandConstant('{tmp}\ActualSetup.exe'));
end;

procedure InitializeWizard;
begin
  DownloadPage := CreateDownloadPage('Downloading Actual Budget', 'From github.com/actualbudget/actual', nil);
end;

{ The download is checked against its published SHA-256; if it fails, the rest still installs }
function NextButtonClick(CurPageID: Integer): Boolean;
var
  Arch, Hash: String;
begin
  Result := True;
  if (CurPageID <> wpReady) or not WizardIsTaskSelected('actual') then Exit;
  if IsArm64 then begin
    Arch := 'arm64';
    Hash := 'dcb2d3938ff8f653f2ec16ee1c1de303e19c77722dcf1521e96d15ed26449b75';
  end else begin
    Arch := 'x64';
    Hash := 'd87ecfbf23f592065759a1e87ac148fad8b42fdbb0afc3375c179acdc2fd037c';
  end;
  DownloadPage.Clear;
  DownloadPage.Add('https://github.com/actualbudget/actual/releases/download/v{#ActualVersion}/Actual-windows-' + Arch + '.exe', 'ActualSetup.exe', Hash);
  DownloadPage.Show;
  try
    try
      DownloadPage.Download;
    except
      DeleteFile(ExpandConstant('{tmp}\ActualSetup.exe'));
      SuppressibleMsgBox('Actual could not be downloaded, so only Family Finance will be installed.' + #13#10 + 'You can get Actual later from actualbudget.org.' + #13#10#13#10 + GetExceptionMessage, mbInformation, MB_OK, IDOK);
    end;
  finally
    DownloadPage.Hide;
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Data: String;
begin
  if CurUninstallStep <> usPostUninstall then Exit;
  Data := ExpandConstant('{localappdata}\Family Finance');
  if DirExists(Data) and (SuppressibleMsgBox('Also delete your Family Finance data on this PC (accounts, plans, settings and receipts)?' + #13#10#13#10 + Data + #13#10#13#10 + 'This cannot be undone. Your budget in Actual is not affected. Choose No to keep it for a later install.', mbConfirmation, MB_YESNO or MB_DEFBUTTON2, IDNO) = IDYES) then
    DelTree(Data, True, True, True);
end;
