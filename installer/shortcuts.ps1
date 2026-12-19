param([string]$Root, [string]$Desktop, [string]$Programs, [string]$Action)
$ErrorActionPreference = 'Stop'
$exe = Join-Path $Root 'runtime\pythonw.exe'
$shell = New-Object -ComObject WScript.Shell
foreach ($base in @($Programs, $Desktop)) {
    $paths = @('AI Manager + Widget.lnk', 'AI Manager + Widget\AI Manager + Widget.lnk', 'Applications\AI Manager + Widget.lnk')
    if ($Action -eq 'remove') {
        $paths += @('AI Manager.lnk', 'AI Manager\AI Manager.lnk', 'Applications\AI Manager.lnk')
    }
    foreach ($name in $paths) {
        $path = Join-Path $base $name
        $dir = Split-Path -Parent $path
        if (Test-Path -LiteralPath $dir) {
            if ((Get-Item -Force -LiteralPath $dir).Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
        }
        if (Test-Path -LiteralPath $path) {
            if ($shell.CreateShortcut($path).TargetPath -eq $exe) {
                if ($Action -eq 'remove') { Remove-Item -LiteralPath $path }
                else { break }
            }
            continue
        }
        if ($Action -ne 'install') { continue }
        [IO.Directory]::CreateDirectory($dir) | Out-Null
        $tmp = Join-Path $dir (([guid]::NewGuid().ToString()) + '.lnk')
        $link = $shell.CreateShortcut($tmp)
        $link.TargetPath = $exe
        $link.Arguments = '-B "' + (Join-Path $Root 'main.py') + '"'
        $link.IconLocation = (Join-Path $Root 'assets\icon.ico') + ',0'
        $link.WorkingDirectory = $Root
        $link.Description = 'AI Manager + Widget'
        $link.Save()
        try { [IO.File]::Move($tmp, $path) }
        finally { if ([IO.File]::Exists($tmp)) { [IO.File]::Delete($tmp) } }
        break
    }
}
