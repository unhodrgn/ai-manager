<#
.SYNOPSIS
    Unregister all Personal AI Manager Windows Scheduled Tasks.
#>

$ErrorActionPreference = "Stop"

$TaskNames = @(
    "AIManager_Sync",
    "AIManager_MorningBrief",
    "AIManager_EveningReview",
    "AIManager_TelegramBot"
)

foreach ($TaskName in $TaskNames) {
    $Existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -ne $Existing) {
        if ($Existing.State -eq "Running") {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        }
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Output "Removed task: $TaskName"
    }
    else {
        Write-Output "Task not found (skipped): $TaskName"
    }
}
