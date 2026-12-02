# Видалення Svit Editor з Windows.
Add-Type -AssemblyName System.Windows.Forms
$DIR = Join-Path $env:USERPROFILE '.svit-editor'
$SCRIPTS = Join-Path $env:APPDATA 'Blackmagic Design\DaVinci Resolve\Support\Fusion\Scripts\Utility'
$a = [System.Windows.Forms.MessageBox]::Show(
    "Видалити Svit Editor і Svit Subs з цього комп'ютера?`n`nБуде видалено програму, налаштування, ключ і модель мови. Змонтовані таймлайни в DaVinci і готові відео залишаться.",
    'Svit Editor', 'YesNo', 'Warning', 'Button2')
if ([string]$a -ne 'Yes') { exit 0 }
foreach ($n in @('Svit Editor.py', 'Svit Subs.py', 'TikTok Editor.py')) {
    Remove-Item -Force (Join-Path $SCRIPTS $n) -ErrorAction SilentlyContinue
}
Remove-Item -Recurse -Force (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Svit Editor') -ErrorAction SilentlyContinue
Get-ChildItem (Join-Path $env:USERPROFILE '.cache\huggingface\hub') -Filter 'models--Systran--faster-whisper-*' -Directory -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
foreach ($d in @((Join-Path $env:ProgramData 'Blackmagic Design\DaVinci Resolve\Support\LUT\Svit Editor'),
                 (Join-Path $env:APPDATA 'Blackmagic Design\DaVinci Resolve\Support\LUT\Svit Editor'),
                 (Join-Path $env:LOCALAPPDATA 'SvitEditor'))) {
    Remove-Item -Recurse -Force $d -ErrorAction SilentlyContinue
}
Remove-Item -Recurse -Force $DIR -ErrorAction SilentlyContinue
$left = Test-Path $DIR
$msg = 'Svit Editor видалено. Перезапусти DaVinci, щоб він зник з меню.'
if ($left) { $msg += "`n`nЧастину файлів не вдалося видалити, бо програма ще відкрита. Закрий її і видали папку $DIR вручну." }
[System.Windows.Forms.MessageBox]::Show($msg, 'Svit Editor') | Out-Null
