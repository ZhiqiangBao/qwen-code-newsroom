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

$mode = 'candidate'
if ($CollectOnly) { $mode = 'collect' }
if ($Check) { $mode = 'check' }
$runArgs = @('-B', (Join-Path $PSScriptRoot '.qwen/tools/scheduled_run.py'), '--mode', $mode)
if ($Date) { $runArgs += @('--date', $Date) }

if (-not $CollectOnly) {
    if (-not $NodePath) {
        $NodePath = (Get-Command node.exe -ErrorAction SilentlyContinue).Source
    }
    if (-not $QwenCli) {
        $qwenShim = Get-Command qwen -ErrorAction SilentlyContinue
        if ($qwenShim -and $qwenShim.Source) {
            $qwenPackage = Join-Path (Split-Path -Parent $qwenShim.Source) '../@qwen-code/qwen-code/cli-entry.js'
            if (Test-Path -LiteralPath $qwenPackage -PathType Leaf) {
                $QwenCli = (Resolve-Path -LiteralPath $qwenPackage).ProviderPath
            }
        }
    }
    if (-not $WriterConfig) {
        $WriterConfig = $env:MONDAY_TIMES_WRITER_CONFIG
    }
    if (-not $WriterConfig) {
        $WriterConfig = Join-Path $PSScriptRoot '.qwen/tools/writer.json'
    }
    if ($NodePath) { $runArgs += @('--node', $NodePath) }
    if ($QwenCli) { $runArgs += @('--qwen-cli', $QwenCli) }
    if ($WriterConfig) { $runArgs += @('--writer-config', $WriterConfig) }
}

function Resume-PendingWeeklyIssue {
    # The daily collector keeps its own exit status. A resume uses the already
    # installed weekly task and its independent five-hour budget and lock.
    $now = Get-Date
    $daysSinceMonday = (([int]$now.DayOfWeek + 6) % 7)
    $monday = $now.Date.AddDays(-$daysSinceMonday)
    $stamp = $monday.ToString('yyyy-MM-dd')
    $issue = Join-Path (Join-Path $PSScriptRoot 'schedule') $stamp
    $pendingPath = Join-Path $issue 'candidate-pending.json'
    if (-not (Test-Path -LiteralPath $pendingPath -PathType Leaf)) { return }
    $task = Get-ScheduledTask -TaskName 'MondayTimes' -TaskPath '\' -ErrorAction Stop
    if ($task.State -ne 'Ready') { return }
    $arguments = [string]$task.Actions[0].Arguments
    $wrapper = Join-Path $PSScriptRoot 'weekly_issue.ps1'
    if (-not $arguments.Contains($wrapper) -or $arguments -match '(?i)(?:^|\s)-(?:Date|CollectOnly|Check)(?:\s|$)') { return }
    $info = Get-ScheduledTaskInfo -TaskName 'MondayTimes' -TaskPath '\' -ErrorAction Stop
    $lastRun = [datetime]$info.LastRunTime
    if ($lastRun -lt $monday -or $lastRun -gt $now) { return }
    $pending = Get-Content -LiteralPath $pendingPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($pending.edition -ne $stamp -or $pending.mode -ne 'candidate' -or -not $pending.updated_at) { return }
    $pendingTime = ([datetimeoffset]::Parse([string]$pending.updated_at)).LocalDateTime
    $officialRun = $null
    $deliveredAfterPending = $false
    foreach ($file in @(Get-ChildItem -LiteralPath $issue -Filter 'run.json' -Recurse -File -ErrorAction Stop)) {
        try {
            $run = Get-Content -LiteralPath $file.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($run.edition -ne $stamp -or $run.mode -ne 'candidate' -or -not $run.started_at) { continue }
            $started = ([datetimeoffset]::Parse([string]$run.started_at)).LocalDateTime
            if ($run.lock_acquired -eq $true -and $run.owner_pid -and $run.owner_identity -and
                [math]::Abs(($started - $lastRun).TotalSeconds) -le 120 -and $pendingTime -ge $started) {
                $officialRun = $run
            }
            if ($run.status -eq 'succeeded' -and $run.outcome -eq 'delivered' -and $run.github -and $run.desktop -and $run.updated_at) {
                $finished = ([datetimeoffset]::Parse([string]$run.updated_at)).LocalDateTime
                if ($finished -ge $pendingTime) { $deliveredAfterPending = $true }
            }
        } catch { continue }
    }
    if (-not $officialRun -or $deliveredAfterPending) { return }
    Start-ScheduledTask -TaskName 'MondayTimes' -TaskPath '\' -ErrorAction Stop
}

& $PythonPath @runArgs
$runExitCode = $LASTEXITCODE
if ($CollectOnly -and -not $Date) {
    try { Resume-PendingWeeklyIssue } catch { Write-Verbose "Weekly resume not started: $($_.Exception.Message)" }
}
exit $runExitCode
