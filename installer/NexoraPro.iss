#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif

#define MyAppName "Nexora Pro"
#define MyAppExeName "NexoraPro.exe"
#define MyAppPublisher "Nexora"

[Setup]
AppId={{A7A942F1-51C0-4D47-920E-8D4F6F9B8D10}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\Nexora Pro
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64
ArchitecturesInstallIn64BitMode=x64
CloseApplications=yes
RestartApplications=no
OutputDir=..\installer-output
OutputBaseFilename=NexoraPro-Setup
SetupIconFile=..\assets\nexora.ico
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\assets\nexora.ico
; User data is stored in %LOCALAPPDATA%\NexoraPro and remains separate from this install folder.

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Messages]
SetupWindowTitle=نصب Nexora Pro
WelcomeLabel1=به برنامه نصب Nexora Pro خوش آمدید
WelcomeLabel2=این ویزارد شما را در نصب Nexora Pro روی رایانه راهنمایی می‌کند.%n%nبرای ادامه روی «بعدی» کلیک کنید.
SelectDirLabel3=مسیر نصب برنامه را انتخاب کنید:
SelectDirBrowseLabel=برای انتخاب پوشه دیگری روی مرور کلیک کنید.
SelectDirDesc=برنامه در پوشه انتخاب‌شده نصب خواهد شد.
ReadyLabel1=آماده نصب Nexora Pro هستیم.
ReadyLabel2=برای شروع نصب روی «نصب» کلیک کنید.
FinishedHeadingLabel=نصب Nexora Pro کامل شد
FinishedLabel=برنامه با موفقیت نصب شد.%n%nمی‌توانید آن را از منوی Start یا میانبر دسکتاپ اجرا کنید.
FinishedLabelNoIcons=برنامه با موفقیت نصب شد.
ButtonNext=بعدی >
ButtonBack=< قبلی
ButtonInstall=نصب
ButtonCancel=لغو
ButtonFinish=پایان

[Tasks]
Name: "desktopicon"; Description: "ایجاد میانبر روی دسکتاپ"; GroupDescription: "میانبرها:"

[Files]
Source: "..\dist\NexoraPro.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\assets\nexora.ico"; DestDir: "{app}\assets"; Flags: ignoreversion
Source: "..\assets\nexora-logo.png"; DestDir: "{app}\assets"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\Nexora Pro"; Filename: "{app}\NexoraPro.exe"; WorkingDir: "{app}"; IconFilename: "{app}\assets\nexora.ico"
Name: "{autodesktop}\Nexora Pro"; Filename: "{app}\NexoraPro.exe"; WorkingDir: "{app}"; IconFilename: "{app}\assets\nexora.ico"; Tasks: desktopicon

[Run]
Filename: "{app}\NexoraPro.exe"; Description: "اجرای Nexora Pro"; Flags: postinstall nowait skipifsilent
