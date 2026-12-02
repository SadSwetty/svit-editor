; Svit Editor Setup.exe для Windows (NSIS). Збирається на Linux у build_win.sh:
;   makensis -DVER=3.7.2 -DLABEL=1.7.2 -DSRC=<папка installer> -DRTZIP=<svit-runtime-N-win64.zip> -DICON=<.ico> -DOUT=<exe> setup.nsi
; Це лише обгортка: розпаковує інсталятор у %LOCALAPPDATA%\SvitEditor\setup (з прогресом)
; і відкриває гарне вікно інсталятора (launcher.ps1 → installer_ui.py), як на Mac.
; Права адміністратора не потрібні: усе ставиться в папку користувача.
Unicode true
ManifestDPIAware true
!include "MUI2.nsh"

Name "Svit Editor ${LABEL}"
OutFile "${OUT}"
RequestExecutionLevel user
SetCompressor lzma
BrandingText "Svit Editor ${LABEL} · SadSvit"
AutoCloseWindow true
ShowInstDetails nevershow
!define SETUP "$LOCALAPPDATA\SvitEditor\setup"

!define MUI_ICON "${ICON}"
!define MUI_INSTFILESPAGE_FINISHHEADER_TEXT "Svit Editor"
!define MUI_INSTFILESPAGE_FINISHHEADER_SUBTEXT "Відкриваю інсталятор"
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_LANGUAGE "Ukrainian"

VIProductVersion "0.0.0.0"
VIAddVersionKey /LANG=${LANG_UKRAINIAN} "ProductName" "Svit Editor"
VIAddVersionKey /LANG=${LANG_UKRAINIAN} "CompanyName" "SadSvit"
VIAddVersionKey /LANG=${LANG_UKRAINIAN} "FileDescription" "Svit Editor ${LABEL} — інсталятор"
VIAddVersionKey /LANG=${LANG_UKRAINIAN} "FileVersion" "${LABEL}"
VIAddVersionKey /LANG=${LANG_UKRAINIAN} "ProductVersion" "${LABEL}"
VIAddVersionKey /LANG=${LANG_UKRAINIAN} "LegalCopyright" "SadSvit"

Section "Svit Editor"
  DetailPrint "Розпаковую інсталятор Svit Editor ${LABEL}"
  RMDir /r "${SETUP}"
  SetOutPath "${SETUP}\installer"
  ; увесь інсталятор (без готового середовища — воно лежить окремо, у RTZIP).
  ; Увага: не використовувати File /x runtime — NSIS не розрізняє регістр і викидає payload\RUNTIME
  File /r "${SRC}/*.*"
  ; готове середовище вже стиснуте — не стискаємо вдруге (швидше розпаковується)
  SetCompress off
  SetOutPath "${SETUP}\installer\runtime"
  File "${RTZIP}"
  SetCompress auto
  ; без вікна консолі
  ExecShell "" "powershell.exe" '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "${SETUP}\installer\launcher.ps1"' SW_HIDE
SectionEnd
