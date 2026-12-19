param([string]$Root)
$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
Add-Type -AssemblyName System.IO.Compression.FileSystem
$client = New-Object Net.WebClient
$stage = Join-Path $PSScriptRoot 'runtime'
$archive = Join-Path $PSScriptRoot 'package.zip'
try {
    foreach ($line in Get-Content -LiteralPath (Join-Path $PSScriptRoot 'runtime.lock')) {
        $hash, $url = $line.Split(' ')
        Write-Output "Downloading $([IO.Path]::GetFileName($url))"
        $client.DownloadFile($url, $archive)
        if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $hash) {
            throw 'Download failed integrity verification.'
        }
        [IO.Compression.ZipFile]::ExtractToDirectory($archive, $stage)
    }
    & (Join-Path $stage 'python.exe') -B -c 'import sqlite3, mistune, PyQt6.QtWidgets'
    if ($LASTEXITCODE -ne 0) { throw 'Python or Qt could not load.' }
    $dest = Join-Path $Root 'runtime'
    # Mark a new install before copying so a failed copy can be retried.
    $marker = Join-Path $Root 'install.ini'
    [IO.Directory]::CreateDirectory($Root) | Out-Null
    if (-not [IO.File]::Exists($marker)) {
        [IO.File]::WriteAllLines($marker, @('[App]', 'Id=AIManagerPublic'))
    }
    foreach ($file in [IO.Directory]::EnumerateFiles($stage, '*', 'AllDirectories')) {
        $to = $dest + $file.Substring($stage.Length)
        [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($to)) | Out-Null
        [IO.File]::Copy($file, $to, $true)
    }
} finally {
    $client.Dispose()
}
