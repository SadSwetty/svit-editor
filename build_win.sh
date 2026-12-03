#!/bin/bash
# Збирає Svit Editor для Windows (на Linux): bash build_win.sh
#   dist-win/Svit Editor <версія> Windows.svpkg      — легкий пакет оновлення (zip папки installer, без середовища)
#   dist-win/Svit Editor <версія> Windows Setup.exe  — повний інсталятор (NSIS) з готовим середовищем усередині
# Потрібні: python3 + pillow, zip, makensis; готове середовище dist-runtime/svit-runtime-<N>-win64.zip
set -euo pipefail
cd "$(dirname "$0")"
VER="$(tr -d '[:space:]' < VERSION)"
RT="$(tr -d '[:space:]' < runtime/VERSION)"
MAJ="${VER%%.*}"; LABEL="$VER"
if [ "$MAJ" -ge 3 ] 2>/dev/null; then LABEL="$(( MAJ - 2 )).${VER#*.}"; fi
OUT="dist-win"
S="$OUT/installer"
rm -rf "$OUT" && mkdir -p "$S/payload/app/web" "$S/payload/resolve"

cp installer/res/installer_ui.py installer/res/installer.html installer/res/header.png "$S/"
cp installer/windows/launcher.ps1 installer/windows/runtime.ps1 installer/windows/worker.ps1 \
   installer/windows/uninstall.ps1 installer/windows/gpu_check.py "$S/"
python3 - "$S" <<'PY'
import sys
from PIL import Image
s = sys.argv[1]
im = Image.open("installer/res/icon.png").convert("RGBA")
t = im.copy(); t.thumbnail((256, 256)); t.save(f"{s}/icon.png")
im.save(f"{s}/icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
PY
cp app/web/style.css "$S/style.css"
cp -R app/web/fonts "$S/fonts"

cp app/*.py app/whatsnew.md "$S/payload/app/"
cp app/web/index.html app/web/i18n.js app/web/header.png app/web/style.css \
   app/web/subs.html app/web/subs.js app/web/subs.css "$S/payload/app/web/"
cp -R app/web/fonts "$S/payload/app/web/fonts"
python3 -c "from PIL import Image; im=Image.open('app/web/icon.png'); im.thumbnail((512,512)); im.save('$S/payload/app/web/icon.png')"
cp "resolve/Svit Editor.py" "resolve/Svit Subs.py" "$S/payload/resolve/"
cp VERSION "$S/payload/VERSION"
echo "$RT" > "$S/payload/RUNTIME"

# PowerShell 5.1 (вбудований у Windows) читає скрипти з кирилицею правильно лише з BOM; рядки — CRLF
python3 - "$S" <<'PY'
import sys
from pathlib import Path
for p in Path(sys.argv[1]).glob("*.ps1"):
    t = p.read_text(encoding="utf-8").lstrip("﻿").replace("\r\n", "\n").replace("\n", "\r\n")
    p.write_bytes(b"\xef\xbb\xbf" + t.encode("utf-8"))
PY

# легкий пакет оновлення: лише payload (файли програми) і маленький worker.ps1 для версій до 1.7.14,
# який передає роботу winupdate.py. Великих .ps1 тут немає: Windows Defender іноді помилково блокує їх
# під час розпакування оновлення. Нові версії .ps1 з пакета взагалі не розпаковують.
U="$OUT/svpkg/installer"
rm -rf "$OUT/svpkg" && mkdir -p "$U"
cp -R "$S/payload" "$U/payload"
python3 - "$U/worker.ps1" <<'PY'
import sys
from pathlib import Path
t = Path("installer/windows/update-worker.ps1").read_text(encoding="utf-8").replace("\r\n", "\n").replace("\n", "\r\n")
Path(sys.argv[1]).write_bytes(b"\xef\xbb\xbf" + t.encode("utf-8"))
PY
(cd "$OUT/svpkg" && zip -qr -9 "../Svit Editor $VER Windows.svpkg" installer)
rm -rf "$OUT/svpkg"
echo "$OUT/Svit Editor $VER Windows.svpkg"

# повний інсталятор: готове середовище всередині
RTZ="${SVIT_RUNTIME_DIR:-dist-runtime}/svit-runtime-$RT-win64.zip"
if [ -f "$RTZ" ]; then
  makensis -V2 -INPUTCHARSET UTF8 -DVER="$VER" -DLABEL="$LABEL" -DSRC="$PWD/$S" -DRTZIP="$(cd "$(dirname "$RTZ")" && pwd)/$(basename "$RTZ")" \
    -DICON="$PWD/$S/icon.ico" -DOUT="$PWD/$OUT/Svit Editor $VER Windows Setup.exe" installer/windows/setup.nsi
  ls -la "$OUT/Svit Editor $VER Windows Setup.exe"
else
  echo "УВАГА: немає готового середовища $RTZ — повний інсталятор не зібрано"
fi
