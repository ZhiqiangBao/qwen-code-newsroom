[CmdletBinding()]
param(
    [ValidatePattern('^\d{4}-\d{2}-\d{2}$')][string]$Date,
    [switch]$CollectOnly,
    [switch]$Check,
    [string]$PythonPath,
    [string]$NodePath,
    [string]$QwenCli,
    [string]$WriterConfig
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
if ($CollectOnly -and $Check) {
    throw 'Use either -CollectOnly or -Check.'
}

if (-not $PythonPath) {
    $PythonPath = (Get-Command python.exe -ErrorAction Stop).Source
}

if ($CollectOnly -or $Check) {
    $mode = if ($CollectOnly) { 'collect' } else { 'check' }
    $runArgs = @('-B', (Join-Path $PSScriptRoot '.qwen/tools/scheduled_run.py'), '--mode', $mode)
    if ($Date) { $runArgs += @('--date', $Date) }
    if ($CollectOnly) {
        & $PythonPath @runArgs
        exit $LASTEXITCODE
    }
}

if (-not $NodePath) {
    $NodePath = (Get-Command node.exe -ErrorAction Stop).Source
}
if (-not $QwenCli) {
    $qwenShim = Get-Command qwen -ErrorAction Stop
    $qwenPackage = Join-Path (Split-Path -Parent $qwenShim.Source) '../@qwen-code/qwen-code/cli-entry.js'
    $QwenCli = (Resolve-Path -LiteralPath $qwenPackage -ErrorAction Stop).ProviderPath
}
if (-not $WriterConfig) { $WriterConfig = $env:MONDAY_TIMES_WRITER_CONFIG }
if (-not $WriterConfig) { $WriterConfig = Join-Path $PSScriptRoot '.qwen/tools/writer.json' }

if ($Check) {
    $runArgs += @('--node', $NodePath, '--qwen-cli', $QwenCli, '--writer-config', $WriterConfig)
    & $PythonPath @runArgs
    exit $LASTEXITCODE
}

if ($Date) {
    $stamp = [datetime]::ParseExact($Date, 'yyyy-MM-dd', [cultureinfo]::InvariantCulture).ToString('yyyy-MM-dd')
} else {
    $today = (Get-Date).Date
    $stamp = $today.AddDays(-(([int]$today.DayOfWeek + 6) % 7)).ToString('yyyy-MM-dd')
}

$env:MONDAY_TIMES_WRITER_CONFIG = [System.IO.Path]::GetFullPath($WriterConfig)
$env:Path = (Split-Path -Parent $PythonPath) + [System.IO.Path]::PathSeparator + $env:Path
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$runDir = Join-Path $PSScriptRoot ('schedule/{0}/{1}-qwen-{2}' -f $stamp, (Get-Date -Format 'yyyyMMdd-HHmmss'), $PID)
New-Item -ItemType Directory -Path $runDir -Force | Out-Null
$log = Join-Path $runDir 'qwen.log'
$prompt = "Issue date: $stamp" + [Environment]::NewLine + "Project root for all desks: $PSScriptRoot" + [Environment]::NewLine + (Get-Content -LiteralPath (Join-Path $PSScriptRoot 'weekly_prompt.txt') -Raw -Encoding UTF8)

# Windows PowerShell represents native stderr as error records when merged.
$ErrorActionPreference = 'Continue'
& $NodePath $QwenCli -p $prompt --approval-mode auto-edit --exclude-tools agent task --allowed-mcp-server-names desk --max-wall-time 4h --output-format stream-json 2>&1 |
    ForEach-Object { $_.ToString() } | Out-File -LiteralPath $log -Encoding utf8
$qwenExit = $LASTEXITCODE
$ErrorActionPreference = 'Stop'
"qwen_exit=$qwenExit" | Add-Content -LiteralPath $log -Encoding utf8
Write-Output $log
if ($qwenExit -ne 0) { exit $qwenExit }

$deliveryLog = Join-Path $runDir 'delivery.json'
& $PythonPath -B (Join-Path $PSScriptRoot '.qwen/tools/delivery.py') --date $stamp |
    Out-File -LiteralPath $deliveryLog -Encoding utf8
$deliveryExit = $LASTEXITCODE
Write-Output $deliveryLog
exit $deliveryExit
