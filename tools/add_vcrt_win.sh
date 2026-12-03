#!/bin/bash
# Додає Microsoft Visual C++ Runtime (msvcp140*.dll, vcruntime140*.dll, concrt140.dll) поруч із python.exe
# у готовому середовищі для Windows. Без цього розпізнавання мови (ctranslate2, onnxruntime) не запускається
# на комп'ютерах, де «Visual C++ Redistributable» не встановлений (його зазвичай ставлять ігри чи DaVinci).
# Microsoft дозволяє класти ці бібліотеки поруч із програмою (app-local).
# Використання: tools/add_vcrt_win.sh <svit-runtime-N-win64.zip>   — змінює архів на місці, якщо треба.
set -euo pipefail
ZIP="$(realpath "$1")"
HOSTPY="${HOSTPY:-python3}"
NEED="msvcp140.dll msvcp140_1.dll msvcp140_2.dll vcruntime140.dll vcruntime140_1.dll concrt140.dll"
if unzip -l "$ZIP" | awk '{print $4}' | grep -qx "python/msvcp140.dll"; then
  echo "VC++ runtime уже є в $(basename "$ZIP")"; exit 0
fi
W="$(mktemp -d)"
"$HOSTPY" -m pip download --no-cache-dir --disable-pip-version-check --no-deps --only-binary=:all: \
  --platform win_amd64 --python-version 3.11 --implementation cp -d "$W/dl" msvc-runtime
mkdir -p "$W/x" "$W/stage/python"
unzip -q -o "$W"/dl/*.whl -d "$W/x"
for d in $NEED; do
  f="$(find "$W/x" -iname "$d" | head -1)"
  [ -n "$f" ] || { echo "::error::у msvc-runtime немає $d"; find "$W/x" -iname "*.dll"; exit 1; }
  cp "$f" "$W/stage/python/$d"
done
# лише 64-бітні бібліотеки
for d in $NEED; do
  file "$W/stage/python/$d" | grep -q "x86-64" || { echo "::error::$d не x64: $(file "$W/stage/python/$d")"; exit 1; }
done
(cd "$W/stage" && zip -q -9 "$ZIP" python/*.dll)
unzip -l "$ZIP" | grep -iE "python/(msvcp|vcruntime|concrt)"
rm -rf "$W"
