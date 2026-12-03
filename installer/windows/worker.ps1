# Svit Editor — робоча частина інсталятора для Windows (порт worker.sh).
# worker.ps1 <install|python|cli> <папка інсталятора> <файл прогресу>
# Пише в файл прогресу рядки:  P|відсоток|крок|повідомлення   E|код|текст   D|версія|режим
param([string]$Mode, [string]$Res, [string]$PF)

$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch {}
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'
$env:PIP_DISABLE_PIP_VERSION_CHECK = '1'

$RES = $Res
$DIR = Join-Path $env:USERPROFILE '.svit-editor'
$SCRIPTS = Join-Path $env:APPDATA 'Blackmagic Design\DaVinci Resolve\Support\Fusion\Scripts\Utility'
$LOG = Join-Path $DIR 'install.log'
$UTF8 = New-Object System.Text.UTF8Encoding $false
# Python для самого DaVinci (Workspace → Scripts): без нього DaVinci не запускає скрипти
$SYS_PY_URL = 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe'
# бібліотеки CUDA для розпізнавання мови на відеокарті NVIDIA
$GPU_PKGS = @('nvidia-cublas-cu12', 'nvidia-cudnn-cu12==9.*')
$VERSION = '?'
try { $VERSION = ([IO.File]::ReadAllText((Join-Path $RES 'payload\VERSION'))).Trim() } catch {}

New-Item -ItemType Directory -Force -Path $DIR | Out-Null
[IO.File]::WriteAllText($PF, '', $UTF8)

function LogW($m) { try { [IO.File]::AppendAllText($LOG, "$m`r`n", $UTF8) } catch {} }
LogW "=== $(Get-Date) $Mode $VERSION (Windows)"

# у видимому вікні (cli) — те саме блокування, що й у launcher.ps1: лише одне встановлення водночас
if ($Mode -eq 'cli') {
    $script:mutex = New-Object System.Threading.Mutex($false, 'Local\SvitEditorSetup')
    $own = $false
    try { $own = $script:mutex.WaitOne(30000) } catch [System.Threading.AbandonedMutexException] { $own = $true }
    if (-not $own) {
        LogW 'cli: інше встановлення вже йде'
        Write-Host 'Встановлення Svit Editor уже йде в іншому вікні — зачекай, поки воно завершиться.'
        exit 1
    }
}

function P([int]$pct, $step, $msg) {
    [IO.File]::AppendAllText($PF, "P|$pct|$step|$msg`n", $UTF8)
    if ($Mode -eq 'cli') { Write-Host "[$pct%] $msg" }
}
function Fail($code, $msg) {
    [IO.File]::AppendAllText($PF, "E|$code|$msg`n", $UTF8)
    LogW "ПОМИЛКА: $msg"
    if ($Mode -eq 'cli') { Write-Host "Помилка: $msg" }
    exit 1
}
function Done($kind) { [IO.File]::AppendAllText($PF, "D|$VERSION|$kind`n", $UTF8) }

function ArgStr([string[]]$a) {
    ($a | ForEach-Object { if ($_ -match '[\s"]') { '"' + ($_ -replace '"', '\"') + '"' } else { $_ } }) -join ' '
}
function Read-Shared($f) {
    try {
        $fs = [IO.File]::Open($f, 'Open', 'Read', 'ReadWrite')
        $sr = New-Object IO.StreamReader($fs, $UTF8)
        $t = $sr.ReadToEnd(); $sr.Close()
        return $t
    } catch { return '' }
}
function Start-Bg($exe, [string[]]$a, $out) {
    $p = Start-Process -FilePath $exe -ArgumentList (ArgStr $a) -NoNewWindow -PassThru `
        -RedirectStandardOutput $out -RedirectStandardError "$out.err"
    $null = $p.Handle   # інакше ExitCode іноді порожній
    return $p
}
function Run-Log($exe, [string[]]$a) {
    $o = Join-Path $DIR 'step.log'
    try {
        $p = Start-Bg $exe $a $o
        $p.WaitForExit()
        LogW (Read-Shared $o); LogW (Read-Shared "$o.err")
        return $p.ExitCode
    } catch { LogW "Run-Log: $_"; return 1 }
}

. (Join-Path $RES 'runtime.ps1')

# ---- Python для DaVinci: будь-який 64-бітний Python 3 у звичних місцях
function Find-SysPython {
    $c = @()
    foreach ($root in @((Join-Path $env:LOCALAPPDATA 'Programs\Python'), $env:ProgramFiles)) {
        if ($root -and (Test-Path $root)) {
            $c += Get-ChildItem $root -Directory -Filter 'Python3*' -ErrorAction SilentlyContinue |
                Sort-Object Name -Descending | ForEach-Object { Join-Path $_.FullName 'python.exe' }
        }
    }
    foreach ($x in $c) { if (Test-Path $x) { return $x } }
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        $p = & py.exe -3 -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $p) { return ([string]$p).Trim() }
    }
    return $null
}
function Install-SysPython([int]$from, [int]$to) {
    $exe = Join-Path $DIR 'python-installer.exe'
    if (-not (Rt-Download $SYS_PY_URL $exe $from ($to - 3) 'Завантажую Python для скриптів DaVinci')) { return $false }
    P ($to - 2) env 'Встановлюю Python для скриптів DaVinci'
    # тихо, лише для цього користувача — без прав адміністратора
    $p = Start-Process -FilePath $exe -ArgumentList '/quiet InstallAllUsers=0 PrependPath=1 Include_launcher=1 Include_test=0' -PassThru
    $null = $p.Handle
    $p.WaitForExit()
    LogW "Python для DaVinci: код $($p.ExitCode)"
    Remove-Item $exe -Force -ErrorAction SilentlyContinue
    return ($p.ExitCode -eq 0)
}

# ---------------------------------------------------------------- лише Python для DaVinci
if ($Mode -eq 'python') {
    if (-not (Install-SysPython 2 100)) {
        Start-Process 'https://www.python.org/downloads/windows/'
        Fail python 'Не вдалося встановити Python. Відкрив сторінку завантаження — встанови звідти й натисни «Спробувати ще раз».'
    }
    P 100 python 'Python встановлено'
    Done 'python'
    exit 0
}

# ---------------------------------------------------------------- встановлення / оновлення
P 2 check 'Перевіряю систему'
Start-Sleep -Milliseconds 300
$WAS_INSTALLED = (Test-Path (Join-Path $DIR 'VERSION')) -and (Test-Path (Join-Path $DIR 'app\ui.py'))

$sys = Find-SysPython
LogW "Python для DaVinci: $sys"
if (-not $sys) {
    if (-not (Install-SysPython 3 12)) {
        LogW 'Python для DaVinci не встановився — DaVinci може не бачити скриптів'
        P 12 env 'Python для DaVinci не встановився — встанови його з python.org пізніше'
        Start-Sleep -Seconds 2
    }
}

# готове середовище програми
if (-not (Rt-Install 13 45)) {
    if ($global:RT_FAIL -eq 'check') {
        Fail env "Середовище Svit Editor не запустилось на цьому комп'ютері. Найчастіше заважає антивірус — додай папку $DIR у винятки і спробуй ще раз. Подробиці: $LOG"
    } elseif ($global:RT_FAIL -eq 'extract') {
        Fail env "Не вдалося розпакувати середовище Svit Editor — найчастіше заважає антивірус. Додай папку $DIR у винятки антивіруса і спробуй ще раз. Подробиці: $LOG"
    }
    Fail env 'Не вдалося підготувати середовище Svit Editor. Перевір інтернет і спробуй ще раз.'
}
$RTN = Rt-Want
$PYR = Rt-Py (Rt-Current)

# відеокарта NVIDIA: бібліотеки CUDA (~1 ГБ) у середовище і перевірка
$HAS_NV = $false
try { $HAS_NV = [bool](Get-CimInstance Win32_VideoController -ErrorAction Stop | Where-Object { $_.Name -match 'NVIDIA' }) } catch {}
LogW "NVIDIA: $HAS_NV"
if ($HAS_NV -and -not $env:SVIT_NO_GPU) {
    & $PYR -c "import nvidia.cublas, nvidia.cudnn" 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        P 46 deps 'Знайшов відеокарту NVIDIA — ставлю прискорення (близько 1 ГБ)'
        & $PYR -m pip --version 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) { Run-Log $PYR @('-m', 'ensurepip') | Out-Null }
        $piplog = Join-Path $DIR 'pip.log'
        [IO.File]::WriteAllText($piplog, '', $UTF8)
        $p = Start-Bg $PYR (@('-m', 'pip', 'install', '--progress-bar', 'off', '--disable-pip-version-check',
                               '--only-binary=:all:') + $GPU_PKGS) $piplog
        $t = 0
        while (-not $p.HasExited) {
            $txt = Read-Shared $piplog
            $n = ([regex]::Matches($txt, '(?m)^(Collecting|Downloading)')).Count
            P ([Math]::Min(80, 46 + $n * 6)) deps ('Ставлю прискорення для NVIDIA · {0}:{1:00}' -f [Math]::Floor($t / 120), [Math]::Floor(($t / 2) % 60))
            Start-Sleep -Milliseconds 500; $t++
        }
        $p.WaitForExit()
        LogW (Read-Shared $piplog); LogW (Read-Shared "$piplog.err")
        if ($p.ExitCode -ne 0) { LogW 'CUDA-бібліотеки не встановились — розпізнавання піде на процесорі' }
    }
    P 82 deps 'Перевіряю відеокарту NVIDIA'
    $gc = Run-Log $PYR @((Join-Path $RES 'gpu_check.py'), (Join-Path $RES 'payload\app'))
    if ($gc -eq 0) { P 85 deps 'Відеокарта NVIDIA працює — розпізнавання буде швидким' }
    else { P 85 deps 'Відеокарта не відповіла — розпізнавання піде на процесорі' }
    Start-Sleep -Milliseconds 700
}

# модель мови (1,5 ГБ) не качаємо наперед — програма завантажить її, коли вперше знадобиться
$MODEL_DIR = Join-Path $env:USERPROFILE '.cache\huggingface\hub\models--Systran--faster-whisper-medium'
if (Test-Path (Join-Path $MODEL_DIR 'refs\main')) { P 92 model 'Модель мови вже на місці' }
else { P 92 model 'Модель мови завантажиться, коли вперше знадобиться' }

# файли програми
P 95 files 'Додаю Svit Editor у DaVinci'
New-Item -ItemType Directory -Force -Path $SCRIPTS -ErrorAction SilentlyContinue | Out-Null
if (-not (Test-Path $SCRIPTS)) { Fail files 'Не вдалося створити папку скриптів DaVinci.' }
$APP = Join-Path $DIR 'app'
Remove-Item -Recurse -Force $APP -ErrorAction SilentlyContinue
try {
    Copy-Item -Recurse -Force (Join-Path $RES 'payload\app') $APP -ErrorAction Stop
    Copy-Item -Force (Join-Path $RES 'payload\VERSION') (Join-Path $APP 'VERSION') -ErrorAction Stop
    Copy-Item -Force (Join-Path $RES 'payload\VERSION') (Join-Path $DIR 'VERSION') -ErrorAction Stop
} catch { LogW "$_"; Fail files 'Не вдалося скопіювати файли програми.' }
try {
    Copy-Item -Force (Join-Path $RES 'payload\resolve\Svit Editor.py') (Join-Path $SCRIPTS 'Svit Editor.py') -ErrorAction Stop
} catch { LogW "$_"; Fail files 'Не вдалося додати програму в DaVinci. Закрий DaVinci і спробуй ще раз.' }
# Svit Subs — окремий скрипт тієї ж родини; якщо не вийшло — Svit Editor однаково працює
try { Copy-Item -Force (Join-Path $RES 'payload\resolve\Svit Subs.py') (Join-Path $SCRIPTS 'Svit Subs.py') -ErrorAction Stop }
catch { LogW "Svit Subs: $_" }
Remove-Item -Force (Join-Path $SCRIPTS 'TikTok Editor.py') -ErrorAction SilentlyContinue

$CFG = Join-Path $DIR 'config.json'
if (-not (Test-Path $CFG)) { [IO.File]::WriteAllText($CFG, '{"api_key": ""}', $UTF8) }

# деінсталятор поруч з програмою + меню «Пуск»
try {
    Copy-Item -Force (Join-Path $RES 'uninstall.ps1') (Join-Path $DIR 'uninstall.ps1')
    Copy-Item -Force (Join-Path $RES 'icon.ico') (Join-Path $DIR 'icon.ico') -ErrorAction SilentlyContinue
    $un = '@powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0uninstall.ps1"'
    [IO.File]::WriteAllText((Join-Path $DIR 'Видалити Svit Editor.cmd'), $un + "`r`n", (New-Object System.Text.ASCIIEncoding))
    $sm = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Svit Editor'
    New-Item -ItemType Directory -Force -Path $sm | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $DIR 'logs') | Out-Null
    $ws = New-Object -ComObject WScript.Shell
    $lnk = $ws.CreateShortcut((Join-Path $sm 'Видалити Svit Editor.lnk'))
    $lnk.TargetPath = 'powershell.exe'
    $lnk.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$(Join-Path $DIR 'uninstall.ps1')`""
    if (Test-Path (Join-Path $DIR 'icon.ico')) { $lnk.IconLocation = (Join-Path $DIR 'icon.ico') }
    $lnk.Save()
    $lnk = $ws.CreateShortcut((Join-Path $sm 'Журнали Svit Editor.lnk'))
    $lnk.TargetPath = (Join-Path $DIR 'logs')
    $lnk.Save()
} catch { LogW "меню Пуск: $_" }

Start-Sleep -Milliseconds 300
P 100 done 'Готово'
Done $(if ($WAS_INSTALLED) { 'update' } else { 'install' })
if ($Mode -eq 'cli') { Write-Host "Svit Editor $VERSION готовий. Перезапусти DaVinci: Workspace → Scripts → Svit Editor (або Svit Subs)" }
exit 0
