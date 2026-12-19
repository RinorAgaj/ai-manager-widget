Unicode true
RequestExecutionLevel user
SetCompressor /SOLID zlib
CRCCheck force
Name "AI Manager + Widget"
OutFile "..\release\AI Manager + Widget Setup.exe"
Icon "..\assets\icon.ico"
UninstallIcon "..\assets\icon.ico"
VIProductVersion "5.0.0.0"
VIAddVersionKey "ProductName" "AI Manager + Widget"
VIAddVersionKey "FileDescription" "AI Manager + Widget"
VIAddVersionKey "LegalCopyright" "AI Manager Contributors"
VIAddVersionKey "FileVersion" "5.0.0"
VIAddVersionKey "ProductVersion" "5.0.0"
!include MUI2.nsh
!include FileFunc.nsh
!include LogicLib.nsh
!define MUI_ABORTWARNING
!define MUI_WELCOMEPAGE_TITLE "AI Manager + Widget"
!define MUI_WELCOMEPAGE_TEXT "Install for your Windows account, upgrade or repair an existing installation.$\r$\n$\r$\nClose this edition of AI Manager + Widget first. Settings, notes, repositories and optional tools are kept.$\r$\n$\r$\nSetup adds shortcuts without replacing another application's shortcuts."
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_LICENSE "..\LICENSE"
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN "$INSTDIR\AIManagerPublic.exe"
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"

Var Isolated
Var RegKey
Var Desk
Var Menu
!macro Initialize
  SetShellVarContext current
  StrCpy $Isolated 0
  StrCpy $INSTDIR "$LOCALAPPDATA\Programs\AIManagerPublic"
  StrCpy $Desk "$DESKTOP"
  StrCpy $Menu "$SMPROGRAMS"
  StrCpy $RegKey "Software\Microsoft\Windows\CurrentVersion\Uninstall\AIManagerPublic"
  ${GetParameters} $0
  ClearErrors
  ${GetOptions} $0 "/ISOLATED" $1
  ${IfNot} ${Errors}
    StrCpy $Isolated 1
    StrCpy $INSTDIR "$TEMP\AIManagerPublic-QA\install"
    StrCpy $Desk "$TEMP\AIManagerPublic-QA\desktop"
    StrCpy $Menu "$TEMP\AIManagerPublic-QA\programs"
    StrCpy $RegKey "Software\AIManagerPublic-InstallerQA\Registration"
    IfFileExists "$TEMP\AIManagerPublic-QA\fixture.txt" +2
    Abort
  ${EndIf}
  System::Call 'kernel32::OpenMutexW(i 0x100000,i 0,w "Local\AIManagerPublicSingleInstance")p.r0'
  ${If} $0 != 0
    System::Call 'kernel32::CloseHandle(p r0)'
    MessageBox MB_OK|MB_ICONEXCLAMATION "Exit AI Manager + Widget from the tray before continuing." /SD IDOK
    Abort
  ${EndIf}
  System::Call 'kernel32::GetFileAttributesW(w "$INSTDIR") i.r0'
  ${If} $0 != -1
    IntOp $1 $0 & 0x400
    ${If} $1 != 0
      Abort
    ${EndIf}
  ${EndIf}
!macroend

Function .onInit
  !insertmacro Initialize
  IfFileExists "$INSTDIR\*.*" 0 ready
  ReadINIStr $1 "$INSTDIR\install.ini" "App" "Id"
  ${If} $1 != "AIManagerPublic"
    MessageBox MB_OK "The destination is occupied. No files were replaced." /SD IDOK
    Abort
  ${EndIf}
  ready:
FunctionEnd

Function un.onInit
  !insertmacro Initialize
  ReadINIStr $1 "$INSTDIR\install.ini" "App" "Id"
  ${If} $1 != "AIManagerPublic"
    Abort
  ${EndIf}
FunctionEnd

!macro Links mode
  InitPluginsDir
  File /oname=$PLUGINSDIR\links.ps1 "shortcuts.ps1"
  nsExec::ExecToLog '"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$PLUGINSDIR\links.ps1" "$INSTDIR" "$Desk" "$Menu" "${mode}"'
  Pop $0
  ${If} $0 != 0
    MessageBox MB_OK "Windows could not update shortcuts. Application location is $INSTDIR." /SD IDOK
  ${EndIf}
!macroend

Section
  SetOutPath "$INSTDIR"
  WriteINIStr "$INSTDIR\install.ini" "App" "Id" "AIManagerPublic"
  WriteINIStr "$INSTDIR\install.ini" "App" "Version" "5.0.0"
  SetOverwrite on
  File /r "..\dist\AIManagerPublic\*"
  File "..\LICENSE"
  File "..\README.md"
  File "..\NOTICE.md"
  SetOutPath "$INSTDIR\licenses"
  File "..\licenses\*"
  SetOutPath "$INSTDIR"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  WriteRegStr HKCU "$RegKey" "DisplayName" "AI Manager + Widget"
  WriteRegStr HKCU "$RegKey" "DisplayVersion" "5.0.0"
  WriteRegStr HKCU "$RegKey" "Publisher" "AI Manager Contributors"
  WriteRegStr HKCU "$RegKey" "DisplayIcon" "$INSTDIR\AIManagerPublic.exe"
  WriteRegStr HKCU "$RegKey" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "$RegKey" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegDWORD HKCU "$RegKey" "NoModify" 1
  WriteRegDWORD HKCU "$RegKey" "NoRepair" 1
  !insertmacro Links install
SectionEnd

Section "Uninstall"
  !insertmacro Links remove
  ${If} $Isolated == 0
    ReadRegStr $0 HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "AIManagerPublic"
    ${If} $0 == '"$INSTDIR\AIManagerPublic.exe" --startup'
      DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "AIManagerPublic"
    ${EndIf}
  ${EndIf}
  DeleteRegKey HKCU "$RegKey"
  ${If} $Isolated == 1
    DeleteRegKey /ifempty HKCU "Software\AIManagerPublic-InstallerQA"
  ${EndIf}
  !include "..\build\remove.nsh"
  Delete "$INSTDIR\install.ini"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
SectionEnd
