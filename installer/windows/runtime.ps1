# Svit Editor для Windows — готове середовище (Python 3.11 + усі компоненти), без pip.
# Підключається з launcher.ps1 і worker.ps1. Потрібні: $RES, $DIR, $LOG, $UTF8, функції P і LogW.
# Середовище лежить у ~/.svit-editor/runtime/<папка>/python, назва чинної папки — у runtime/current
# (номер середовища — у python\SVIT_RUNTIME). Кожне розпакування — у нову порожню папку: на Windows не можна
# перейменувати чи стерти папку, яку тримає програма або антивірус, і через залишки розпакування падало.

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
function Rt-Have($n) {
    if (-not $n) { return '' }
    try { return ([IO.File]::ReadAllText((Join-Path (Rt-Dir $n) 'SVIT_RUNTIME'))).Trim() } catch { return '' }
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
    $c = Rt-Current
    return ($c -and ((Rt-Have $c) -eq $w) -and (Rt-Check (Rt-Dir $c)))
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

# розпаковує $zip у нову папку runtime\<назва>; повертає назву або ''
function Rt-Extract($zip, $want) {
    $name = "$want-" + (Get-Date -Format 'MMddHHmmss')
    $new = Join-Path $RT_ROOT $name
    try {
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [IO.Compression.ZipFile]::ExtractToDirectory($zip, $new)
        return $name
    } catch {
        LogW "середовище: розпакування (.NET) не вдалося: $_"
    }
    Remove-Item -Recurse -Force $new -ErrorAction SilentlyContinue
    # запасний спосіб — tar.exe, що є в Windows 10/11
    $tar = Join-Path $env:SystemRoot 'System32\tar.exe'
    if (Test-Path $tar) {
        $name = $name + 't'
        $new = Join-Path $RT_ROOT $name
        try {
            New-Item -ItemType Directory -Force -Path $new | Out-Null
            $p = Start-Process -FilePath $tar -ArgumentList ('-xf "' + $zip + '" -C "' + $new + '"') -WindowStyle Hidden -PassThru `
                -RedirectStandardError (Join-Path $DIR 'tar-err.txt')
            $null = $p.Handle; $p.WaitForExit()
            if ($p.ExitCode -eq 0 -and (Test-Path (Join-Path $new 'python\python.exe'))) { return $name }
            $e = ''; try { $e = ([IO.File]::ReadAllText((Join-Path $DIR 'tar-err.txt'))).Trim() } catch {}
            if ($e.Length -gt 2000) { $e = $e.Substring(0, 2000) }
            LogW "середовище: розпакування (tar, код $($p.ExitCode)) не вдалося: $e"
        } catch { LogW "середовище: tar: $_" }
        Remove-Item -Recurse -Force $new -ErrorAction SilentlyContinue
    }
    return ''
}

# Rt-Install <від %> <до %> — ставить середовище з інсталятора або завантажує з GitHub. $true — готово.
function Rt-Install([int]$from, [int]$to) {
    $global:RT_FAIL = ''
    $want = Rt-Want
    if (-not $want) { LogW "середовище: немає $(Join-Path $RES 'payload\RUNTIME') — пакет неповний"; return $false }
    if (Rt-Ok) { P $to env 'Середовище вже на місці'; return $true }
    New-Item -ItemType Directory -Force -Path $RT_ROOT | Out-Null
    # уже розпаковане раніше (будь-яка папка з цим номером) — лише робимо чинним
    foreach ($d in (Get-ChildItem $RT_ROOT -Directory -ErrorAction SilentlyContinue)) {
        if (((Rt-Have $d.Name) -eq $want) -and (Rt-Check (Rt-Dir $d.Name))) {
            [IO.File]::WriteAllText((Join-Path $RT_ROOT 'current'), $d.Name, $UTF8)
            P $to env 'Середовище вже на місці'
            return $true
        }
    }
    $free = 0
    try { $free = [int]((Get-PSDrive -Name ($DIR.Substring(0,1)) -ErrorAction Stop).Free / 1MB) } catch {}
    LogW "середовище: вільно на диску $($DIR.Substring(0,1)): $free МБ"
    $tmp = Join-Path $DIR 'runtime-download.zip'
    $sources = @()
    $bundled = Join-Path $RES "runtime\svit-runtime-$want-win64.zip"
    if (Test-Path $bundled) { $sources += 'bundled' }
    $sources += 'web'
    $name = ''
    foreach ($src in $sources) {
        if ($src -eq 'bundled') {
            $zip = $bundled
        } else {
            $url = "https://github.com/$RT_REPO/releases/download/runtime-$want/svit-runtime-$want-win64.zip"
            LogW "середовище: завантажую $url"
            if (-not (Rt-Download $url $tmp $from ($to - 4) 'Завантажую готове середовище')) {
                Remove-Item $tmp -Force -ErrorAction SilentlyContinue
                if (-not $global:RT_FAIL) { $global:RT_FAIL = 'download' }
                break
            }
            $zip = $tmp
        }
        P ($to - 3) env 'Розпаковую середовище'
        $name = Rt-Extract $zip $want
        if (-not $name) { $global:RT_FAIL = 'extract'; continue }
        P ($to - 1) env 'Перевіряю середовище'
        if (Rt-Check (Rt-Dir $name)) { break }
        LogW 'середовище: не запустилось на цьому комп''ютері'
        $global:RT_FAIL = 'check'
        Remove-Item -Recurse -Force (Join-Path $RT_ROOT $name) -ErrorAction SilentlyContinue
        $name = ''
    }
    Remove-Item $tmp, (Join-Path $DIR 'tar-err.txt') -Force -ErrorAction SilentlyContinue
    if (-not $name) { return $false }
    [IO.File]::WriteAllText((Join-Path $RT_ROOT 'current'), $name, $UTF8)
    $global:RT_FAIL = ''
    # старі середовища прибираємо, якщо вони зараз не зайняті (інакше — наступного разу)
    Get-ChildItem $RT_ROOT -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -ne $name } |
        ForEach-Object { Remove-Item -Recurse -Force $_.FullName -ErrorAction SilentlyContinue }
    LogW "середовище $want (win64, папка $name): OK"
    P $to env 'Середовище готове'
    return $true
}
