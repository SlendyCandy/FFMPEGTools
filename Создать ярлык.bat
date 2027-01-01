@echo off
setlocal
set "ROOT=%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$root=$env:ROOT; if ($root.Length -gt 3) { $root=$root.TrimEnd('\') }; $shell=New-Object -ComObject WScript.Shell; $path=[IO.Path]::Combine([Environment]::GetFolderPath('Desktop'),'FFmpeg Tools.lnk'); $lnk=$shell.CreateShortcut($path); $lnk.TargetPath=[IO.Path]::Combine($root,'FFMPEGtools.bat'); $lnk.WorkingDirectory=$root; $lnk.IconLocation=[IO.Path]::Combine($root,'ffmpegtools.ico')+',0'; $lnk.Description='FFmpeg Tools'; $lnk.Save(); Write-Host ('Shortcut created: ' + $path)"
timeout /t 3 >nul
exit /b