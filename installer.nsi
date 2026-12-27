; ============================================================
; LanCollabTaskPool Runtime 安装器（NSIS 3 + MUI2）
; 构建：scripts\build-installer.bat（先组装 dist\staging 再编译本脚本）
; 安装路径：目录选择页（默认 %LOCALAPPDATA%\Programs\LanCollabTaskPool）
; 数据存储路径：自定义页（默认 %USERPROFILE%\.config\lan-collab-runtime），
;               写入用户级环境变量 LANCOLLAB_DATA_DIR，应用 runtime_config_root() 读取
; ============================================================
Unicode true
!include "MUI2.nsh"
!include "nsDialogs.nsh"

Name "LanCollab Runtime"
OutFile "dist\LanCollabTaskPool-Setup-1.0.0.exe"
InstallDir "$LOCALAPPDATA\Programs\LanCollabTaskPool"
RequestExecutionLevel user
ManifestDPIAware true
SetCompressor /SOLID lzma
SetCompressorDictSize 64

VIProductVersion "1.0.0.0"
VIAddVersionKey "ProductName" "LanCollab Runtime"
VIAddVersionKey "FileDescription" "LanCollab TaskPool Runtime 安装器"
VIAddVersionKey "FileVersion" "1.0.0.0"
VIAddVersionKey "ProductVersion" "1.0.0"
VIAddVersionKey "LegalCopyright" "LanCollab"

Var DataDirValue
Var InputDataDir
Var BrowseBtnDataDir

Function .onInit
    StrCpy $DataDirValue "$PROFILE\.config\lan-collab-runtime"
FunctionEnd

; ---------- 页面 ----------
Page directory            ; 安装路径选择
Page custom DataDirPageCreate DataDirPageLeave   ; 数据存储路径选择
Page instfiles
!insertmacro MUI_LANGUAGE "SimpChinese"

; ---------- 数据存储路径自定义页 ----------
Function DataDirPageCreate
    nsDialogs::Create 1018
    Pop $0
    ${NSD_CreateLabel} 0 0 100% 24u "数据存储路径：注册表、项目登记、日志与密钥都保存在这里。"
    Pop $0
    ${NSD_CreateText} 0 28u 74% 24u "$DataDirValue"
    Pop $InputDataDir
    ${NSD_CreateButton} 78% 27u 22% 26u "浏览..."
    Pop $BrowseBtnDataDir
    ${NSD_OnClick} $BrowseBtnDataDir DataDirBrowse
    nsDialogs::Show
FunctionEnd

Function DataDirBrowse
    nsDialogs::SelectFolderDialog "选择数据存储目录" "$DataDirValue"
    Pop $0
    ${If} $0 != "error"
    ${AndIf} $0 != ""
        StrCpy $DataDirValue $0
        ${NSD_SetText} $InputDataDir $DataDirValue
    ${EndIf}
FunctionEnd

Function DataDirPageLeave
    ${NSD_GetText} $InputDataDir $DataDirValue
    ${If} $DataDirValue == ""
        MessageBox MB_OK|MB_ICONSTOP "数据存储路径不能为空。"
        Abort
    ${EndIf}
FunctionEnd

; ---------- 安装 ----------
Section "主程序" SecMain
    SetOutPath "$INSTDIR"
    File /r "dist\staging\*.*"

    ; 用户级环境变量 + 广播，让新进程立即读到数据目录
    WriteRegStr HKCU "Environment" "LANCOLLAB_DATA_DIR" "$DataDirValue"
    System::Call 'user32::SendMessageTimeoutW(p 65535, i 26, i 0, w "Environment", i 2, i 1000, *l .r0)'
    System::Free $0

    ; 预建数据目录（应用自身也会兜底创建）
    CreateDirectory "$DataDirValue"

    ; 快捷方式：桌面 + 开始菜单
    CreateDirectory "$SMPROGRAMS\LanCollabTaskPool"
    CreateShortCut "$DESKTOP\LanCollab Runtime.lnk" "$INSTDIR\run-runtime.bat" "" "$INSTDIR\run-runtime.bat" 0 SW_SHOWNORMAL
    CreateShortCut "$SMPROGRAMS\LanCollabTaskPool\LanCollab Runtime.lnk" "$INSTDIR\run-runtime.bat" "" "$INSTDIR\run-runtime.bat" 0 SW_SHOWNORMAL
    CreateShortCut "$SMPROGRAMS\LanCollabTaskPool\卸载 LanCollab Runtime.lnk" "$INSTDIR\uninstall.exe"

    ; 卸载器 + 控制面板注册项
    WriteUninstaller "$INSTDIR\uninstall.exe"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\LanCollabTaskPool" "DisplayName" "LanCollab Runtime"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\LanCollabTaskPool" "DisplayVersion" "1.0.0"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\LanCollabTaskPool" "Publisher" "LanCollab"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\LanCollabTaskPool" "InstallLocation" "$INSTDIR"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\LanCollabTaskPool" "DisplayIcon" "$INSTDIR\run-runtime.bat,0"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\LanCollabTaskPool" "UninstallString" '"$INSTDIR\uninstall.exe"'
SectionEnd

; ---------- 卸载 ----------
Section "Uninstall"
    Delete "$DESKTOP\LanCollab Runtime.lnk"
    Delete "$SMPROGRAMS\LanCollabTaskPool\*.lnk"
    RMDir "$SMPROGRAMS\LanCollabTaskPool"
    RMDir /r "$INSTDIR\python"
    RMDir /r "$INSTDIR\runtime"
    Delete "$INSTDIR\run-runtime.bat"
    Delete "$INSTDIR\uninstall.exe"
    RMDir "$INSTDIR"
    DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\LanCollabTaskPool"
    MessageBox MB_OK "程序文件已移除。$\r$\n数据存储目录与 LANCOLLAB_DATA_DIR 环境变量已保留，如需清理请手动删除。"
SectionEnd