Unicode true
!define DISPLAY_NAME "文件快速检索工具"
Name "${DISPLAY_NAME} ${WISEFILES_VERSION}"
OutFile "..\artifacts\WiseFiles-${WISEFILES_VERSION}-Windows-x64-Setup.exe"
InstallDir "$LOCALAPPDATA\Programs\WiseFiles"
RequestExecutionLevel user
SetCompressor lzma
VIProductVersion "${WISEFILES_VERSION}.0"
ShowInstDetails show
ShowUninstDetails show

!include "MUI2.nsh"
!include "x64.nsh"
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"
!insertmacro MUI_LANGUAGE "SimpChinese"
VIAddVersionKey /LANG=2052 "ProductName" "${DISPLAY_NAME}"
VIAddVersionKey /LANG=2052 "FileDescription" "${DISPLAY_NAME} ${WISEFILES_VERSION} 安装包"
VIAddVersionKey /LANG=2052 "FileVersion" "${WISEFILES_VERSION}"
VIAddVersionKey /LANG=2052 "ProductVersion" "${WISEFILES_VERSION}"

Function .onInit
  SetShellVarContext current
  ${IfNot} ${RunningX64}
    MessageBox MB_OK|MB_ICONSTOP "${DISPLAY_NAME} 需要 64 位 Windows 环境。"
    Abort
  ${EndIf}
FunctionEnd

Section "${DISPLAY_NAME}"
  SetOutPath "$INSTDIR"
  SetOverwrite on
  File /r "..\build\win-stage\*.*"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  CreateDirectory "$SMPROGRAMS\${DISPLAY_NAME}"
  CreateShortcut "$SMPROGRAMS\${DISPLAY_NAME}\${DISPLAY_NAME}.lnk" "$INSTDIR\runtime\pythonw.exe" '-B "$INSTDIR\run.py"'
  CreateShortcut "$SMPROGRAMS\${DISPLAY_NAME}\Uninstall.lnk" "$INSTDIR\Uninstall.exe"
  CreateShortcut "$DESKTOP\${DISPLAY_NAME}.lnk" "$INSTDIR\runtime\pythonw.exe" '-B "$INSTDIR\run.py"'
  Delete "$SMPROGRAMS\WiseFiles\WiseFiles.lnk"
  Delete "$SMPROGRAMS\WiseFiles\Uninstall.lnk"
  RMDir "$SMPROGRAMS\WiseFiles"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\WiseFiles" "DisplayName" "${DISPLAY_NAME}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\WiseFiles" "DisplayVersion" "${WISEFILES_VERSION}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\WiseFiles" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\WiseFiles" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\WiseFiles" "NoModify" 1
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\WiseFiles" "NoRepair" 1
SectionEnd

Section "Uninstall"
  SetShellVarContext current
  ExecWait '"$INSTDIR\runtime\pythonw.exe" -B "$INSTDIR\run.py" --cold-unregister'
  Delete "$SMPROGRAMS\${DISPLAY_NAME}\${DISPLAY_NAME}.lnk"
  Delete "$SMPROGRAMS\${DISPLAY_NAME}\Uninstall.lnk"
  RMDir "$SMPROGRAMS\${DISPLAY_NAME}"
  Delete "$DESKTOP\${DISPLAY_NAME}.lnk"
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\WiseFiles"
  !include "..\build\windows-uninstall-files.nsh"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
SectionEnd
