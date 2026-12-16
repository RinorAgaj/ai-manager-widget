# AI Manager - visible terminal host for one native agent launch.
#
# Python writes a private, short-lived spec (exe, exact argument string, cwd,
# title, record path). This host deletes the spec as soon as it is read, starts
# the CLI in THIS console with the exact command line (no PowerShell native
# argument re-quoting, no shell parsing of the prompt), records started/exited
# lifecycle evidence for AI Manager, and keeps the terminal open (-NoExit).
param([Parameter(Mandatory = $true)][string]$SpecPath)
$ErrorActionPreference = 'Stop'
$spec = Get-Content -LiteralPath $SpecPath -Raw -Encoding UTF8 | ConvertFrom-Json
Remove-Item -LiteralPath $SpecPath -Force -ErrorAction SilentlyContinue

function Write-Record($state, $extra) {
    if (-not $spec.record) { return }
    $data = @{ state = $state; at = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds(); host_pid = $PID }
    if ($extra) { foreach ($k in $extra.Keys) { $data[$k] = $extra[$k] } }
    $tmp = $spec.record + '.' + [guid]::NewGuid().ToString('N') + '.tmp'
    [IO.File]::WriteAllText($tmp, ($data | ConvertTo-Json -Compress), [Text.UTF8Encoding]::new($false))
    Move-Item -LiteralPath $tmp -Destination $spec.record -Force
}

try { $Host.UI.RawUI.WindowTitle = $spec.title } catch { }
try {
    Set-Location -LiteralPath $spec.cwd
    Write-Host ('AI Manager: ' + $spec.summary) -ForegroundColor Cyan
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $spec.exe
    $psi.Arguments = $spec.arguments
    $psi.UseShellExecute = $false
    $psi.WorkingDirectory = $spec.cwd
    $child = [System.Diagnostics.Process]::Start($psi)
    Write-Record 'started' @{ pid = $child.Id }
    $restoreCtrlC = [Console]::TreatControlCAsInput
    try {
        # Ctrl+C belongs to the agent's TUI while it runs, not to this host.
        [Console]::TreatControlCAsInput = $true
        $child.WaitForExit()
    } finally {
        [Console]::TreatControlCAsInput = $restoreCtrlC
    }
    $code = $child.ExitCode
    Write-Record 'exited' @{ pid = $child.Id; exit_code = $code }
    if ($code -ne 0) { Write-Host ('Agent exited with code ' + $code + '. Review the output above.') -ForegroundColor Yellow }
    Write-Host 'Agent session ended. This terminal stays open.' -ForegroundColor Cyan
} catch {
    Write-Record 'failed' @{ error = $_.Exception.Message }
    Write-Host ('AI Manager launch failed: ' + $_.Exception.Message) -ForegroundColor Red
}
