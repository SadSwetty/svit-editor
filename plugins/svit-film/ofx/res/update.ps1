# Оновлення Svit Film для Windows: запускається кнопкою «Update Svit Film» у самому плагіні.
# Перевіряє релізи svit-film-* на GitHub, у яких є Windows-інсталятор, питає, завантажує його
# і запускає тихо (Windows попросить дозволу адміністратора). Після цього треба перезапустити DaVinci.
param([string]$Cur = '0')
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch {}
Add-Type -AssemblyName System.Windows.Forms
$REPO = 'SadSwetty/svit-editor'

# уже перевіряє — другий раз не відкриваємо
$mutex = New-Object System.Threading.Mutex($false, 'Local\SvitFilmUpdate')
if (-not $mutex.WaitOne(0)) { exit 0 }

function Say($t, $icon = 'Information') { [System.Windows.Forms.MessageBox]::Show($t, 'Svit Film', 'OK', $icon) | Out-Null }
function ToVer($s) { try { return [version]($(if ($s -match '^\d+$') { "$s.0" } else { $s })) } catch { return [version]'0.0' } }

try {
    $rels = Invoke-RestMethod -TimeoutSec 20 -Headers @{ 'Accept' = 'application/vnd.github+json'; 'User-Agent' = 'SvitFilm' } `
        -Uri "https://api.github.com/repos/$REPO/releases?per_page=100"
} catch {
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

$a = [System.Windows.Forms.MessageBox]::Show("Вийшла Svit Film $best (у тебе $Cur). Оновити зараз?", 'Svit Film', 'YesNo', 'Question')
if ([string]$a -ne 'Yes') { exit 0 }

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
    Say 'Оновлення скасовано або не вдалося.' 'Warning'; exit 1
} finally {
    Remove-Item $exe -Force -ErrorAction SilentlyContinue
}
Remove-Item (Join-Path $env:APPDATA 'Blackmagic Design\DaVinci Resolve\Support\OFXPluginCacheV2.xml') -Force -ErrorAction SilentlyContinue
Say "Svit Film оновлено до $best.`n`nПерезапусти DaVinci Resolve, щоб нова версія запрацювала."
