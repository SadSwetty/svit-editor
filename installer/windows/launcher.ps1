# Svit Editor Installer для Windows — запуск (його відкриває Svit Editor Setup.exe).
# Розпаковує готове середовище і відкриває те саме гарне вікно інсталятора, що й на Mac.
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch {}
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'

$RES = $PSScriptRoot
$DIR = Join-Path $env:USERPROFILE '.svit-editor'
$LOG = Join-Path $DIR 'install.log'
$UTF8 = New-Object System.Text.UTF8Encoding $false
New-Item -ItemType Directory -Force -Path $DIR | Out-Null

function LogW($m) { try { [IO.File]::AppendAllText($LOG, "$m`r`n", $UTF8) } catch {} }
function P($pct, $step, $msg) { }
LogW "=== $(Get-Date) launcher (Windows)"

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$script:notif = $null
function Notify($text) {
    try {
        if (-not $script:notif) {
            $script:notif = New-Object System.Windows.Forms.NotifyIcon
            $ico = Join-Path $RES 'icon.ico'
            $script:notif.Icon = if (Test-Path $ico) { New-Object System.Drawing.Icon $ico } else { [System.Drawing.SystemIcons]::Information }
            $script:notif.Visible = $true
        }
        $script:notif.ShowBalloonTip(6000, 'Svit Editor', $text, 'Info')
    } catch {}
}
function Notify-Close { try { if ($script:notif) { $script:notif.Dispose() } } catch {} }

# лише одне встановлення водночас: друга копія (повторний запуск Setup.exe, поки перша ще розпаковує)
# стирала файли з-під першої
$script:mutex = New-Object System.Threading.Mutex($false, 'Local\SvitEditorSetup')
$own = $false
try { $own = $script:mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $own = $true }
if (-not $own) {
    LogW 'інше встановлення вже йде — ця копія закривається'
    Notify 'Встановлення Svit Editor уже йде — зачекай, вікно інсталятора відкриється саме.'
    Start-Sleep -Seconds 6
    Notify-Close
    exit 0
}
Notify 'Готую Svit Editor — це може зайняти кілька хвилин, не запускай інсталятор вдруге.'

# запасний шлях: встановлення у видимому вікні PowerShell з поясненням
function Fallback($why) {
    LogW "fallback: $why"
    Notify-Close
    $w = (Join-Path $RES 'worker.ps1') -replace "'", "''"
    $r = $RES -replace "'", "''"
    $pf = (Join-Path $env:TEMP 'svit-editor-progress.txt') -replace "'", "''"
    $msg = $why -replace "'", "''"
    $cmd = "Write-Host '$msg'; Write-Host 'Встановлюю тут, у цьому вікні:'; Write-Host ''; " +
           "& '$w' cli '$r' '$pf'; Write-Host ''; Read-Host 'Натисни Enter, щоб закрити'"
    $enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($cmd))
    try { $script:mutex.ReleaseMutex() } catch {}
    Start-Process powershell.exe -ArgumentList "-NoProfile -ExecutionPolicy Bypass -EncodedCommand $enc"
    exit 0
}

. (Join-Path $RES 'runtime.ps1')

if (-not (Rt-Ok)) {
    $bundled = Test-Path (Join-Path $RES ("runtime\svit-runtime-{0}-win64.zip" -f (Rt-Want)))
    Notify $(if ($bundled) { 'Готую інсталятор — кілька секунд' } else { 'Завантажую компоненти Svit Editor — це кілька хвилин' })
    if (-not (Rt-Install 0 100)) { Fallback 'Не вдалося підготувати середовище Svit Editor.' }
}
Notify-Close

$want = Rt-Want
$pyw = Join-Path (Rt-Dir (Rt-Current)) 'pythonw.exe'
if (-not (Test-Path $pyw)) { $pyw = Rt-Py (Rt-Current) }
$o = Join-Path $DIR 'installer-ui.log'
try {
    $arg = '"' + (Join-Path $RES 'installer_ui.py') + '" "' + $RES + '"'
    $p = Start-Process -FilePath $pyw -ArgumentList $arg -PassThru -RedirectStandardOutput $o -RedirectStandardError "$o.err"
    $null = $p.Handle
    $p.WaitForExit()
    foreach ($f in @($o, "$o.err")) { if (Test-Path $f) { LogW ([IO.File]::ReadAllText($f, $UTF8)) } }
    if ($p.ExitCode -ne 0) {
        $tail = ''
        try { $tail = (Get-Content "$o.err" -Encoding UTF8 -Tail 1) } catch {}
        Fallback "Вікно інсталятора не відкрилось: $tail"
    }
} catch {
    Fallback "Вікно інсталятора не відкрилось: $_"
}
