#!/bin/bash
# Збирає Svit Film для Windows (x64) на Linux: компілятор Zig робить Windows-DLL (.ofx),
# makensis (NSIS) — звичайний інсталятор Svit.Film.<версія>.Windows.Setup.exe.
# Відеокарта NVIDIA — CUDA: ядра компілюються clang'ом у PTX (gen_cuda_src.py), без CUDA SDK.
set -euo pipefail
cd "$(dirname "$0")"
VER="$(tr -d '[:space:]' < VERSION)"
ZIG="${ZIG:-python3 -m ziglang}"
python3 gen_metal_src.py
python3 gen_cuda_src.py "${CLANG:-clang++}"
[ -d openfx/include ] || git clone -q --depth 1 https://github.com/AcademySoftwareFoundation/openfx openfx
B="build-win/SvitFilm.ofx.bundle"
rm -rf build-win && mkdir -p "$B/Contents/Win64" "$B/Contents/Resources" build-win/obj
$ZIG c++ -target x86_64-windows-gnu -std=c++17 -O3 -ffast-math -fno-finite-math-only -shared \
  -DSVIT_VERSION="\"$VER\"" -Iopenfx/include -Isrc src/SvitFilm.cpp -o build-win/obj/SvitFilm.ofx
cp build-win/obj/SvitFilm.ofx "$B/Contents/Win64/SvitFilm.ofx"
cp res/update.ps1 "$B/Contents/Resources/"
cp ../logo/svit-film-icon-256.png "$B/Contents/Resources/com.sadsvit.SvitFilm.png"
echo "OK: $B"

if [ "${SKIP_INSTALLER:-}" != "1" ]; then
  makensis -V2 -INPUTCHARSET UTF8 \
    -DVER="$VER" -DBUNDLE="$PWD/$B" -DICON="$PWD/../logo/svit-film-icon.ico" \
    -DOUT="$PWD/build-win/Svit.Film.$VER.Windows.Setup.exe" install-win/svitfilm.nsi
  ls -la "build-win/Svit.Film.$VER.Windows.Setup.exe"
fi
