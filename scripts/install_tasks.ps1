<#
.SYNOPSIS
    Register Windows 11 Scheduled Tasks for Personal AI Manager (current user, windowless pythonw.exe).
#>

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$PythonW = Join-Path $ProjectRoot ".venv\Scripts\pythonw.exe"

if (-not (Test-Path $PythonW)) {
    throw "Virtual environment pythonw.exe not found at: $PythonW"
}

$CurrentUser = $env:USERNAME
$Principal = New-ScheduledTaskPrincipal `
    -UserId $CurrentUser `
    -LogonType Interactive `
    -RunLevel Limited

$BatchSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30)

$BotSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 2)

# 1. AIManager_Sync: Every 2 hours from 07:15 to 21:15 (15m before 07:30 Morning Brief & 21:30 Evening Review)
$SyncTriggers = @(
    "07:15", "09:15", "11:15", "13:15", "15:15", "17:15", "19:15", "21:15"
) | ForEach-Object {
    New-ScheduledTaskTrigger -Daily -At $_
}
$SyncAction = New-ScheduledTaskAction `
    -Execute $PythonW `
    -Argument "scripts\run_sync.py --notify" `
    -WorkingDirectory $ProjectRoot
Register-ScheduledTask `
    -TaskName "AIManager_Sync" `
    -Action $SyncAction `
    -Trigger $SyncTriggers `
    -Principal $Principal `
    -Settings $BatchSettings `
    -Description "Sync LMS, Google Calendar, Gmail, parse docs, summarize AI, update Obsidian, and send Telegram alerts." `
    -Force | Out-Null

# 2. AIManager_MorningBrief: Daily at 07:30
$MorningTrigger = New-ScheduledTaskTrigger -Daily -At "07:30"
$MorningAction = New-ScheduledTaskAction `
    -Execute $PythonW `
    -Argument "scripts\run_sync.py --brief morning --send-telegram" `
    -WorkingDirectory $ProjectRoot
Register-ScheduledTask `
    -TaskName "AIManager_MorningBrief" `
    -Action $MorningAction `
    -Trigger $MorningTrigger `
    -Principal $Principal `
    -Settings $BatchSettings `
    -Description "Generate and push Morning Brief to Telegram daily at 07:30." `
    -Force | Out-Null

# 3. AIManager_EveningReview: Daily at 21:30
$EveningTrigger = New-ScheduledTaskTrigger -Daily -At "21:30"
$EveningAction = New-ScheduledTaskAction `
    -Execute $PythonW `
    -Argument "scripts\run_sync.py --brief evening --send-telegram" `
    -WorkingDirectory $ProjectRoot
Register-ScheduledTask `
    -TaskName "AIManager_EveningReview" `
    -Action $EveningAction `
    -Trigger $EveningTrigger `
    -Principal $Principal `
    -Settings $BatchSettings `
    -Description "Generate and push Evening Review to Telegram daily at 21:30." `
    -Force | Out-Null

# 4. AIManager_TelegramBot: At user logon
$BotTrigger = New-ScheduledTaskTrigger -AtLogOn -User $CurrentUser
$BotAction = New-ScheduledTaskAction `
    -Execute $PythonW `
    -Argument "scripts\run_bot.py" `
    -WorkingDirectory $ProjectRoot
Register-ScheduledTask `
    -TaskName "AIManager_TelegramBot" `
    -Action $BotAction `
    -Trigger $BotTrigger `
    -Principal $Principal `
    -Settings $BotSettings `
    -Description "Run Personal AI Manager Telegram bot in background at logon." `
    -Force | Out-Null

Write-Output "Registered 4 Scheduled Tasks for user '$CurrentUser':"
Get-ScheduledTask -TaskName "AIManager_*" | Select-Object TaskName, State | Format-Table -AutoSize
