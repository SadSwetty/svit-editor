; Svit Film — інсталятор для Windows (NSIS). Збирається на Linux у build_win.sh:
;   makensis -DVER=3.6 -DBUNDLE=<SvitFilm.ofx.bundle> -DICON=<.ico> -DOUT=<exe> svitfilm.nsi
; Ставить плагін у C:\Program Files\Common Files\OFX\Plugins\SvitFilm.ofx.bundle — звідти його бере DaVinci.
; Тихий режим для кнопки оновлення: Setup.exe /S
Unicode true
ManifestDPIAware true
!include "MUI2.nsh"

Name "Svit Film ${VER}"
OutFile "${OUT}"
RequestExecutionLevel admin
InstallDir "$COMMONFILES64\OFX\Plugins\SvitFilm.ofx.bundle"
BrandingText "Svit Film ${VER} · SadSvit"
SetCompressor /SOLID lzma

!define UNINST_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\SvitFilm"
!define BIN "$INSTDIR\Contents\Win64\SvitFilm.ofx"

!define MUI_ICON "${ICON}"
!define MUI_UNICON "${ICON}"
!define MUI_ABORTWARNING
!define MUI_WELCOMEPAGE_TITLE "Svit Film ${VER}"
!define MUI_WELCOMEPAGE_TEXT "Емуляція плівки для DaVinci Resolve від SadSvit.$\r$\n$\r$\nПлагін з'явиться в DaVinci: Effects → OpenFX → Svit → Svit Film.$\r$\n$\r$\nЯкщо DaVinci зараз відкритий — нічого страшного, але після встановлення його треба буде перезапустити."
!define MUI_FINISHPAGE_TITLE "Svit Film встановлено"
!define MUI_FINISHPAGE_TEXT "Перезапусти DaVinci Resolve.$\r$\n$\r$\nЯкщо Svit Film не видно: Preferences → System → Video Plugins → галочка біля SvitFilm → перезапуск.$\r$\n$\r$\nДе шукати: Effects → OpenFX → Svit → Svit Film (на кліп в Edit або на ноду в Color)."

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "Ukrainian"

VIProductVersion "0.0.0.0"
VIAddVersionKey /LANG=${LANG_UKRAINIAN} "ProductName" "Svit Film"
VIAddVersionKey /LANG=${LANG_UKRAINIAN} "CompanyName" "SadSvit"
VIAddVersionKey /LANG=${LANG_UKRAINIAN} "FileDescription" "Svit Film ${VER} — інсталятор"
VIAddVersionKey /LANG=${LANG_UKRAINIAN} "FileVersion" "${VER}"
VIAddVersionKey /LANG=${LANG_UKRAINIAN} "ProductVersion" "${VER}"
VIAddVersionKey /LANG=${LANG_UKRAINIAN} "LegalCopyright" "SadSvit"

Section "Svit Film"
  SetRegView 64
  SetOverwrite on
  SetOutPath "$INSTDIR\Contents\Win64"
  ; якщо DaVinci відкритий, старий SvitFilm.ofx зайнятий — його можна перейменувати (не видалити),
  ; новий кладемо поруч, а старий прибирається після перезапуску
  Delete "${BIN}.old"
  IfFileExists "${BIN}" 0 +2
    Rename "${BIN}" "${BIN}.old"
  File "${BUNDLE}\Contents\Win64\SvitFilm.ofx"
  Delete "${BIN}.old"   ; якщо ще зайнятий — приберемо наступним разом

  SetOutPath "$INSTDIR\Contents\Resources"
  File "${BUNDLE}\Contents\Resources\*.*"

  WriteUninstaller "$INSTDIR\Uninstall Svit Film.exe"
  WriteRegStr HKLM "${UNINST_KEY}" "DisplayName" "Svit Film (DaVinci Resolve)"
  WriteRegStr HKLM "${UNINST_KEY}" "DisplayVersion" "${VER}"
  WriteRegStr HKLM "${UNINST_KEY}" "Publisher" "SadSvit"
  WriteRegStr HKLM "${UNINST_KEY}" "DisplayIcon" "$INSTDIR\Uninstall Svit Film.exe"
  WriteRegStr HKLM "${UNINST_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKLM "${UNINST_KEY}" "UninstallString" '"$INSTDIR\Uninstall Svit Film.exe"'
  WriteRegStr HKLM "${UNINST_KEY}" "QuietUninstallString" '"$INSTDIR\Uninstall Svit Film.exe" /S'
  WriteRegDWORD HKLM "${UNINST_KEY}" "NoModify" 1
  WriteRegDWORD HKLM "${UNINST_KEY}" "NoRepair" 1

  ; DaVinci кешує список плагінів — скидаємо, щоб він перечитав нову версію
  SetShellVarContext current
  Delete "$APPDATA\Blackmagic Design\DaVinci Resolve\Support\OFXPluginCacheV2.xml"
SectionEnd

Section "Uninstall"
  SetRegView 64
  Delete /REBOOTOK "$INSTDIR\Contents\Win64\SvitFilm.ofx"
  Delete /REBOOTOK "$INSTDIR\Contents\Win64\SvitFilm.ofx.old"
  RMDir /r "$INSTDIR\Contents\Resources"
  Delete "$INSTDIR\Uninstall Svit Film.exe"
  RMDir "$INSTDIR\Contents\Win64"
  RMDir "$INSTDIR\Contents"
  RMDir /REBOOTOK "$INSTDIR"
  DeleteRegKey HKLM "${UNINST_KEY}"
  SetShellVarContext current
  Delete "$APPDATA\Blackmagic Design\DaVinci Resolve\Support\OFXPluginCacheV2.xml"
SectionEnd
