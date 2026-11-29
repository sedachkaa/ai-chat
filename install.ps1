# Creates a desktop shortcut that starts AI-chat without a console window.
$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$desktop = [Environment]::GetFolderPath("Desktop")
$link = Join-Path $desktop "AI-chat.lnk"

$shell = New-Object -ComObject WScript.Shell
$sc = $shell.CreateShortcut($link)
$sc.TargetPath = Join-Path $root "run.vbs"
$sc.WorkingDirectory = $root
$sc.IconLocation = (Join-Path $root "icon-512.png") + ",0"
$sc.Description = "AI-chat with automatic model switching"
$sc.Save()

Write-Host "Shortcut created: $link"
