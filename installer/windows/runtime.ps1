# Svit Editor для Windows — готове середовище (Python 3.11 + усі компоненти), без pip.
# Підключається з launcher.ps1 і worker.ps1. Потрібні: $RES, $DIR, $LOG, $UTF8, функції P і LogW.
# Середовище лежить у ~/.svit-editor/runtime/<номер>/python, а номер чинного — у runtime/current.
# Окрема папка на кожен номер: на Windows не можна перейменувати папку, з якої зараз працює програма.

$RT_REPO = 'SadSwetty/svit-editor'
$RT_ROOT = Join-Path $DIR 'runtime'

function Rt-Want {
    try { return ([IO.File]::ReadAllText((Join-Path $RES 'payload\RUNTIME'))).Trim() } catch { return '' }
}
function Rt-Dir($n) { return (Join-Path $RT_ROOT "$n\python") }
function Rt-Py($n) { return (Join-Path (Rt-Dir $n) 'python.exe') }
function Rt-Current {
    try { return ([IO.File]::ReadAllText((Join-Path $RT_ROOT 'current'))).Trim() } catch { return '' }
}
function Rt-Check($pyDir) {
    $py = Join-Path $pyDir 'python.exe'
    if (-not (Test-Path $py)) { return $false }
    $err = Join-Path $env:TEMP ("svit-rtcheck-" + [guid]::NewGuid().ToString('N') + '.txt')
    try {
        $p = Start-Process -FilePath $py -ArgumentList '-c "import webview, faster_whisper, anthropic, av, numpy, PIL"' `
            -WindowStyle Hidden -PassThru -RedirectStandardError $err -RedirectStandardOutput "$err.out"
        $null = $p.Handle
        if (-not $p.WaitForExit(180000)) { try { $p.Kill() } catch {}; LogW 'середовище: перевірка зависла (3 хв) — можливо, антивірус'; return $false }
        if ($p.ExitCode -eq 0) { return $true }
        $msg = ''
        try { $msg = ([IO.File]::ReadAllText($err)).Trim() } catch {}
        if ($msg.Length -gt 3000) { $msg = $msg.Substring($msg.Length - 3000) }
        LogW ("середовище: перевірка (код $($p.ExitCode)): " + $msg)
        return $false
    } catch {
        LogW "середовище: перевірка не запустилась: $_"
        return $false
    } finally {
        Remove-Item $err, "$err.out" -Force -ErrorAction SilentlyContinue
    }
}
function Rt-Ok {
    $w = Rt-Want
    if (-not $w) { return $false }
    return ((Rt-Current) -eq $w) -and (Rt-Check (Rt-Dir $w))
}

# завантаження з прогресом
function Rt-Download($url, $out, [int]$from, [int]$to, $label) {
    $fs = $null; $resp = $null
    try {
        $req = [Net.HttpWebRequest]::Create($url)
        $req.UserAgent = 'SvitEditor'
        $req.Timeout = 30000
        $req.ReadWriteTimeout = 60000
        $resp = $req.GetResponse()
        $total = $resp.ContentLength
        $in = $resp.GetResponseStream()
        $fs = [IO.File]::Create($out)
        $buf = New-Object byte[] 1048576
        $got = 0; $last = [DateTime]::Now
        while (($n = $in.Read($buf, 0, $buf.Length)) -gt 0) {
            $fs.Write($buf, 0, $n); $got += $n
            if (([DateTime]::Now - $last).TotalMilliseconds -gt 400) {
                $last = [DateTime]::Now
                $pct = if ($total -gt 0) { $from + [int](($to - $from) * $got / $total) } else { $from }
                $mb = if ($total -gt 0) { " · {0} з {1} МБ" -f [int]($got / 1MB), [int]($total / 1MB) } else { " · {0} МБ" -f [int]($got / 1MB) }
                P $pct env ($label + $mb)
            }
        }
        $fs.Close(); $resp.Close()
        return $true
    } catch {
        LogW "завантаження $url : $_"
        try { if ($fs) { $fs.Close() } } catch {}
        try { if ($resp) { $resp.Close() } } catch {}
        return $false
    }
}

# Rt-Install <від %> <до %> — ставить середовище з інсталятора або завантажує з GitHub. $true — готово.
function Rt-Install([int]$from, [int]$to) {
    $want = Rt-Want
    if (-not $want) { LogW "середовище: немає $(Join-Path $RES 'payload\RUNTIME') — пакет неповний"; return $false }
    if (Rt-Ok) { P $to env 'Середовище вже на місці'; return $true }
    New-Item -ItemType Directory -Force -Path $RT_ROOT | Out-Null
    $dst = Join-Path $RT_ROOT $want
    if (Rt-Check (Rt-Dir $want)) {
        # уже розпаковане раніше — лише робимо чинним
        [IO.File]::WriteAllText((Join-Path $RT_ROOT 'current'), $want, $UTF8)
        P $to env 'Середовище вже на місці'
        return $true
    }
    $zip = Join-Path $RES "runtime\svit-runtime-$want-win64.zip"
    $tmp = Join-Path $DIR 'runtime-download.zip'
    if (-not (Test-Path $zip)) {
        $url = "https://github.com/$RT_REPO/releases/download/runtime-$want/svit-runtime-$want-win64.zip"
        LogW "середовище: завантажую $url"
        if (-not (Rt-Download $url $tmp $from ($to - 4) 'Завантажую готове середовище')) {
            Remove-Item $tmp -Force -ErrorAction SilentlyContinue
            return $false
        }
        $zip = $tmp
    }
    P ($to - 3) env 'Розпаковую середовище'
    $new = "$dst-new"
    Remove-Item -Recurse -Force $new -ErrorAction SilentlyContinue
    try {
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [IO.Compression.ZipFile]::ExtractToDirectory($zip, $new)
    } catch {
        LogW "середовище: архів пошкоджений: $_"
        $global:RT_FAIL = 'extract'
        Remove-Item -Recurse -Force $new -ErrorAction SilentlyContinue
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
        return $false
    }
    P ($to - 1) env 'Перевіряю середовище'
    if (-not (Rt-Check (Join-Path $new 'python'))) {
        LogW 'середовище: не запустилось на цьому комп''ютері'
        $global:RT_FAIL = 'check'
        Remove-Item -Recurse -Force $new -ErrorAction SilentlyContinue
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
        return $false
    }
    Remove-Item -Recurse -Force $dst -ErrorAction SilentlyContinue
    try { Rename-Item $new $want -ErrorAction Stop } catch { LogW "середовище: $_"; return $false }
    [IO.File]::WriteAllText((Join-Path $RT_ROOT 'current'), $want, $UTF8)
    Remove-Item $tmp -Force -ErrorAction SilentlyContinue
    # старі середовища прибираємо, якщо вони зараз не зайняті (інакше — наступного разу)
    Get-ChildItem $RT_ROOT -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -ne $want } |
        ForEach-Object { Remove-Item -Recurse -Force $_.FullName -ErrorAction SilentlyContinue }
    LogW "середовище $want (win64): OK"
    P $to env 'Середовище готове'
    return $true
}
