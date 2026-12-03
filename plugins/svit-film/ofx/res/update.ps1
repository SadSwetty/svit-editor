# Оновлення Svit Film для Windows: запускається кнопкою «Update Svit Film» у самому плагіні.
# Перевіряє релізи svit-film-* на GitHub, у яких є Windows-інсталятор, питає, завантажує його
# і запускає тихо (Windows попросить дозволу адміністратора). Після цього треба перезапустити DaVinci.
param([string]$Cur = '0')
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch {}
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$REPO = 'SadSwetty/svit-editor'

# журнал — той самий, що в плагіна: %LOCALAPPDATA%\Svit Film\Svit Film.log
$LOGF = Join-Path $env:LOCALAPPDATA 'Svit Film\Svit Film.log'
function Log($m) {
    try {
        New-Item -ItemType Directory -Force -Path (Split-Path $LOGF) | Out-Null
        [IO.File]::AppendAllText($LOGF, ("{0} [update] {1}`r`n" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $m), (New-Object System.Text.UTF8Encoding $false))
    } catch {}
}
Log "кнопка Update: встановлено $Cur"

# Скрипт працює у фоні без власного вікна — Windows ховає такі повідомлення під DaVinci.
# Тому всі вікна показуємо від імені невидимої форми «поверх усіх вікон».
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.StartPosition = 'CenterScreen'
$owner.Size = New-Object System.Drawing.Size(1, 1)
$owner.Opacity = 0
$owner.Show(); $owner.Activate()
function Ask($t, $buttons, $icon) {
    $owner.Activate()
    return [string][System.Windows.Forms.MessageBox]::Show($owner, $t, 'Svit Film', $buttons, $icon)
}
function Say($t, $icon = 'Information') { Ask $t 'OK' $icon | Out-Null }

# будь-яка несподівана помилка — у журнал і на екран, а не тихо
trap {
    Log "ПОМИЛКА: $_"
    try { Say "Оновлення не вдалося: $_" 'Warning' } catch {}
    exit 1
}

# уже перевіряє — другий раз не відкриваємо
$mutex = New-Object System.Threading.Mutex($false, 'Local\SvitFilmUpdate')
if (-not $mutex.WaitOne(0)) { Log 'вже запущено — пропускаю'; exit 0 }
function ToVer($s) { try { return [version]($(if ($s -match '^\d+$') { "$s.0" } else { $s })) } catch { return [version]'0.0' } }

try {
    $rels = Invoke-RestMethod -TimeoutSec 20 -Headers @{ 'Accept' = 'application/vnd.github+json'; 'User-Agent' = 'SvitFilm' } `
        -Uri "https://api.github.com/repos/$REPO/releases?per_page=100"
} catch {
    Log "GitHub: $_"
    Say "Не вдалося зв'язатися з GitHub. Перевір інтернет і спробуй ще раз." 'Warning'; exit 1
}

# найновіша версія, у якої вже є Windows-інсталятор
$best = $null; $bestV = [version]'0.0'; $asset = $null
foreach ($r in $rels) {
    if ($r.tag_name -notmatch '^svit-film-(\d+(\.\d+)*)$') { continue }
    $v = $Matches[1]
    $a = $r.assets | Where-Object { $_.name -eq "Svit.Film.$v.Windows.Setup.exe" } | Select-Object -First 1
    if (-not $a) { continue }
    if ((ToVer $v) -gt $bestV) { $best = $v; $bestV = ToVer $v; $asset = $a }
}
if (-not $best) { Say 'На GitHub ще немає Windows-версії Svit Film.'; exit 0 }
if ($bestV -le (ToVer $Cur)) { Say "У тебе остання версія Svit Film ($Cur)."; exit 0 }

Log "на GitHub є $best"
$a = Ask "Вийшла Svit Film $best (у тебе $Cur). Оновити зараз?" 'YesNo' 'Question'
if ($a -ne 'Yes') { Log 'користувач відмовився'; exit 0 }

$exe = Join-Path $env:TEMP "Svit.Film.$best.Windows.Setup.exe"
try {
    Invoke-WebRequest -UseBasicParsing -TimeoutSec 300 -Uri $asset.browser_download_url -OutFile $exe
} catch {
    Say "Не вдалося завантажити Svit Film $best. Спробуй пізніше." 'Warning'; exit 1
}
try {
    # /S — тихо, без вікон майстра; Windows покаже запит дозволу адміністратора
    $p = Start-Process -FilePath $exe -ArgumentList '/S' -Verb RunAs -Wait -PassThru
    if ($p.ExitCode -ne 0) { throw "exit $($p.ExitCode)" }
} catch {
    Log "інсталятор: $_"
    Say 'Оновлення скасовано або не вдалося.' 'Warning'; exit 1
} finally {
    Remove-Item $exe -Force -ErrorAction SilentlyContinue
}
Remove-Item (Join-Path $env:APPDATA 'Blackmagic Design\DaVinci Resolve\Support\OFXPluginCacheV2.xml') -Force -ErrorAction SilentlyContinue
Log "оновлено до $best"
Say "Svit Film оновлено до $best.`n`nПерезапусти DaVinci Resolve, щоб нова версія запрацювала."
