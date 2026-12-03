# Svit Editor — оновлення для версій до 1.7.14 (вони запускають worker.ps1 з пакета оновлення).
# Уся робота — у Python (payload\app\winupdate.py): великий worker.ps1 Windows Defender іноді помилково блокує.
param([string]$Mode, [string]$Res, [string]$PF)
$root = Join-Path $env:USERPROFILE '.svit-editor\runtime'
$cur = ''
try { $cur = ([IO.File]::ReadAllText((Join-Path $root 'current'))).Trim() } catch {}
$py = Join-Path $root "$cur\python\python.exe"
& $py (Join-Path $Res 'payload\app\winupdate.py') $Res $PF
exit $LASTEXITCODE
