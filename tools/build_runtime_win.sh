#!/bin/bash
# Збирає готове середовище Svit Editor для Windows x64 (Python 3.11 + усі компоненти).
# Працює на Linux-машині GitHub: Python для Windows береться готовий (astral-sh/python-build-standalone),
# компоненти — готовими пакетами саме під Windows (pip --platform win_amd64), нічого не компілюється.
# Результат: dist-runtime/svit-runtime-<N>-win64.zip (папка python з python.exe усередині)
set -euo pipefail
cd "$(dirname "$0")/.."
RT="$(tr -d '[:space:]' < runtime/VERSION)"
OUT="dist-runtime"
WORK="$(mktemp -d)"
mkdir -p "$OUT"
REQ="runtime/requirements.txt"
PBS="astral-sh/python-build-standalone"
HOSTPY="${HOSTPY:-python3}"

# pip на Linux не бачить умов «лише для Windows» — додаємо такі залежності явно:
# pywebview на Windows працює через pythonnet (+ clr_loader, cffi); tqdm хоче colorama
WIN_EXTRA="pythonnet clr_loader cffi colorama"

assets="$(gh release view -R "$PBS" --json assets --jq '.assets[].name')"
name="$(echo "$assets" | grep -E '^cpython-3\.11\.[0-9]+\+[0-9]+-x86_64-pc-windows-msvc-install_only_stripped\.tar\.gz$' | sort -V | tail -1)"
[ -n "$name" ] || name="$(echo "$assets" | grep -E '^cpython-3\.11\.[0-9]+\+[0-9]+-x86_64-pc-windows-msvc-install_only\.tar\.gz$' | sort -V | tail -1)"
[ -n "$name" ] || { echo "::error::Не знайшов Python 3.11 для Windows"; exit 1; }
echo "== win64: $name"
gh release download -R "$PBS" -p "$name" -D "$WORK/dl" --clobber
dir="$WORK/win64"; mkdir -p "$dir"
tar -xzf "$WORK/dl/$name" -C "$dir"
test -f "$dir/python/python.exe"
site="$dir/python/Lib/site-packages"
mkdir -p "$site"

# пакети, що існують лише як вихідний код чистого Python, — заздалегідь у колеса
"$HOSTPY" -m pip wheel --no-cache-dir --no-deps -w "$WORK/purewheels" proxy_tools bottle >/dev/null

PIPX=("$HOSTPY" -m pip install --no-cache-dir --disable-pip-version-check --upgrade
  --target "$site" --platform win_amd64 --python-version 3.11 --implementation cp --abi cp311
  --only-binary=:all: --find-links "$WORK/purewheels")
"${PIPX[@]}" -r "$REQ" $WIN_EXTRA
# faster-whisper без залежностей: вони вже стоять
"${PIPX[@]}" --no-deps faster-whisper
# необов'язкові: фільтр тиші в розпізнаванні мови, маскування під браузер для TikTok
for opt in onnxruntime curl_cffi; do
  "${PIPX[@]}" "$opt" || echo "::warning::win64: $opt недоступний — середовище буде без нього"
done
"$HOSTPY" -m pip list --path "$site" --format freeze > "$OUT/requirements-win64.lock"
# перевірка: є все потрібне і саме під Windows
for m in webview faster_whisper ctranslate2 anthropic av numpy PIL yt_dlp pythonnet clr_loader; do
  [ -e "$site/$m" ] || [ -e "$site/$m.py" ] || ls -d "$site/$m"* >/dev/null 2>&1 || { echo "::error::нема $m"; exit 1; }
done
ls "$site"/ctranslate2/*.dll >/dev/null 2>&1 || { echo "::error::ctranslate2 не для Windows"; exit 1; }
ls "$site"/av/*.pyd >/dev/null 2>&1 || { echo "::error::av не для Windows"; exit 1; }
# прибираємо зайве
find "$dir" -type d \( -name __pycache__ -o -name tests -o -name test \) -prune -exec rm -rf {} + 2>/dev/null || true
rm -rf "$dir/python/include" "$dir/python/share" "$site/bin" 2>/dev/null || true
echo "$RT" > "$dir/python/SVIT_RUNTIME"
rm -f "$OUT/svit-runtime-$RT-win64.zip"
(cd "$dir" && zip -qr -9 "$OLDPWD/$OUT/svit-runtime-$RT-win64.zip" python)
bash tools/add_vcrt_win.sh "$OUT/svit-runtime-$RT-win64.zip"
ls -la "$OUT/svit-runtime-$RT-win64.zip"
