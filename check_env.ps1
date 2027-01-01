# FFmpeg Tools: проверка и автоматическая установка компонентов перед запуском.
# Вызывается из FFMPEGtools.bat. Если всё на месте — запускает программу.
# Если чего-то нет — показывает окно с перечнем и кнопками «Обновить» / «Нет».
# -Install запускает установку в отдельном видимом окне.
#
# Обнаружение Python идёт по официальным механизмам Windows:
#   * реестр PEP 514 (HKCU/HKLM\Software\Python\...\InstallPath);
#   * Python install manager (PEP 773): %LOCALAPPDATA%\Python и pymanager;
#   * Microsoft Store пакеты PythonSoftwareFoundation.Python.*;
#   * стандартные папки установщика python.org и conda;
#   * launcher'ы py.exe (старый и новый), PATH.
# Зависимости программы ставятся в отдельное окружение venv
# (%LOCALAPPDATA%\FFmpegTools\venv), а не в --user чужого интерпретатора.

param(
    [switch]$CheckOnly,
    [switch]$Install,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$AppArgs = @()
)

$ErrorActionPreference = 'SilentlyContinue'

# Чтобы winget/pip/python не сыпали кракозябрами в консоль и лог.
try {
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [Console]::OutputEncoding = $utf8NoBom
    $OutputEncoding = $utf8NoBom
} catch { }
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
} catch { }

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$entry = Join-Path $root 'FFmpegTools.py'
$installLog = Join-Path $env:TEMP 'ffmpegtools_install.log'
$venvDir = Join-Path $env:LOCALAPPDATA 'FFmpegTools\venv'

$ffmpegDirs = @(
    'C:\ffmpeg\bin',
    'C:\Program Files\ffmpeg\bin',
    'C:\Program Files (x86)\ffmpeg\bin',
    (Join-Path $env:LOCALAPPDATA 'FFmpegTools\ffmpeg\bin'),
    (Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links'),
    (Join-Path $env:USERPROFILE 'scoop\shims'),
    (Join-Path $env:ProgramData 'chocolatey\bin')
)

$script:ProbePath = Join-Path $env:TEMP 'ffmpegtools_probe.py'

# ---- запуск процессов с таймаутом и захватом вывода --------------------

function ConvertTo-Arg {
    param([string]$Value)
    if ($null -eq $Value -or $Value.Length -eq 0) { return '""' }
    if ($Value -notmatch '[\s"]') { return $Value }
    $escaped = $Value -replace '(\\*)"', '$1$1\"'
    $escaped = $escaped -replace '(\\+)$', '$1$1'
    return '"' + $escaped + '"'
}

function Invoke-Captured {
    param(
        [string]$FilePath,
        [string[]]$Arguments = @(),
        [int]$TimeoutMs = 15000
    )
    $result = [pscustomobject]@{
        ExitCode = -1
        StdOut = ''
        StdErr = ''
        TimedOut = $false
        Error = ''
    }
    if (-not $FilePath) { $result.Error = 'пустой путь'; return $result }
    try {
        if (-not (Test-Path -LiteralPath $FilePath -PathType Leaf)) {
            $result.Error = 'файл не найден'
            return $result
        }
    } catch {
        $result.Error = 'файл не найден'
        return $result
    }

    $process = $null
    try {
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $FilePath
        $argLine = @()
        foreach ($arg in $Arguments) { $argLine += (ConvertTo-Arg ([string]$arg)) }
        $psi.Arguments = ($argLine -join ' ')
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.WorkingDirectory = $env:TEMP
        $enc = New-Object System.Text.UTF8Encoding($false)
        $psi.StandardOutputEncoding = $enc
        $psi.StandardErrorEncoding = $enc

        $process = New-Object System.Diagnostics.Process
        $process.StartInfo = $psi
        [void]$process.Start()
        $outTask = $process.StandardOutput.ReadToEndAsync()
        $errTask = $process.StandardError.ReadToEndAsync()
        if (-not $process.WaitForExit($TimeoutMs)) {
            $result.TimedOut = $true
            try { $process.Kill() } catch { }
            try { [void]$process.WaitForExit(2000) } catch { }
        } else {
            $process.WaitForExit()
        }
        try { $result.ExitCode = $process.ExitCode } catch { }
        try {
            if ($outTask.Wait(2000)) { $result.StdOut = [string]$outTask.Result }
        } catch { }
        try {
            if ($errTask.Wait(2000)) { $result.StdErr = [string]$errTask.Result }
        } catch { }
    } catch {
        $result.Error = $_.Exception.Message
    } finally {
        if ($process) { try { $process.Dispose() } catch { } }
    }
    return $result
}

# ---- Probe-скрипт для Python -------------------------------------------

function Initialize-Probe {
    $code = @'
import sys, struct, json
info = {
    "executable": sys.executable,
    "major": int(sys.version_info[0]),
    "minor": int(sys.version_info[1]),
    "patch": int(sys.version_info[2]),
    "bits": int(struct.calcsize("P") * 8),
    "tkinter": False,
    "venv": False,
    "pillow": False,
    "dnd": False,
    "prefix": sys.prefix,
    "base_prefix": sys.base_prefix,
}
try:
    import tkinter
    info["tkinter"] = True
except Exception:
    pass
try:
    import venv
    import ensurepip
    info["venv"] = True
except Exception:
    pass
try:
    import PIL
    info["pillow"] = True
except Exception:
    pass
try:
    import tkinterdnd2
    info["dnd"] = True
except Exception:
    pass
print(json.dumps(info))
'@
    try {
        $enc = New-Object System.Text.UTF8Encoding($false)
        [IO.File]::WriteAllText($script:ProbePath, $code, $enc)
    } catch { }
}

function Get-PythonProbe {
    param([string]$Exe, [int]$TimeoutMs = 25000)
    if (-not $Exe) { return $null }
    $run = Invoke-Captured -FilePath $Exe -Arguments @($script:ProbePath) -TimeoutMs $TimeoutMs
    if ($run.TimedOut -or $run.ExitCode -ne 0) { return $null }
    $line = ($run.StdOut -split "\r?\n" | Where-Object { $_.Trim().StartsWith('{') } | Select-Object -Last 1)
    if (-not $line) { return $null }
    try {
        return ($line | ConvertFrom-Json)
    } catch {
        return $null
    }
}

# ---- PATH и поиск ffmpeg/ffprobe ---------------------------------------

function Update-Path {
    $parts = New-Object System.Collections.ArrayList
    $seen = @{}
    foreach ($scope in @('Machine', 'User')) {
        $value = [Environment]::GetEnvironmentVariable('Path', $scope)
        if (-not $value) { continue }
        foreach ($item in ($value -split ';')) {
            $p = $item.Trim()
            if (-not $p) { continue }
            $key = $p.ToLowerInvariant()
            if (-not $seen.ContainsKey($key)) {
                $seen[$key] = $true
                [void]$parts.Add($p)
            }
        }
    }
    $extra = @(
        (Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links'),
        (Join-Path $env:LOCALAPPDATA 'Python\bin'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Launcher'),
        (Join-Path $env:LOCALAPPDATA 'FFmpegTools\ffmpeg\bin')
    )
    foreach ($p in $extra) {
        if (-not (Test-Path -LiteralPath $p)) { continue }
        $key = $p.ToLowerInvariant()
        if (-not $seen.ContainsKey($key)) {
            $seen[$key] = $true
            [void]$parts.Add($p)
        }
    }
    $env:Path = ($parts -join ';')
}

function Find-CommandPath {
    param([string]$Name)
    $cmd = Get-Command $Name -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $cmd) { return $null }
    if ($cmd.Source) { return [string]$cmd.Source }
    if ($cmd.Path) { return [string]$cmd.Path }
    return $null
}

function Find-Tool {
    param([string]$Name)
    $onPath = Find-CommandPath $Name
    if ($onPath -and (Test-Path -LiteralPath $onPath -PathType Leaf)) {
        return $onPath
    }
    foreach ($dir in $ffmpegDirs) {
        if (-not $dir) { continue }
        $candidate = Join-Path $dir ($Name + '.exe')
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    }
    # Портативная установка winget: %LOCALAPPDATA%\Microsoft\WinGet\Packages\Gyan.FFmpeg...\...\bin\ffmpeg.exe
    $packages = Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Packages'
    if (Test-Path -LiteralPath $packages) {
        $pkgDirs = Get-ChildItem -LiteralPath $packages -Directory -Filter 'Gyan.FFmpeg*' -ErrorAction SilentlyContinue
        foreach ($pkg in $pkgDirs) {
            $found = Get-ChildItem -LiteralPath $pkg.FullName -Filter ($Name + '.exe') -File -Recurse -ErrorAction SilentlyContinue |
                Select-Object -First 1
            if ($found) { return $found.FullName }
        }
    }
    return $null
}

# ---- Кандидаты Python ---------------------------------------------------

function Add-Candidate {
    param(
        [System.Collections.ArrayList]$List,
        [System.Collections.Hashtable]$Seen,
        [string]$Path
    )
    if (-not $Path) { return }
    $p = $Path.Trim().Trim('"')
    if (-not $p) { return }
    if ([IO.Path]::GetFileName($p).ToLowerInvariant() -eq 'pythonw.exe') {
        $p = Join-Path (Split-Path -Parent $p) 'python.exe'
    }
    try {
        if (-not (Test-Path -LiteralPath $p -PathType Leaf)) { return }
        $p = [IO.Path]::GetFullPath($p)
    } catch { return }
    $key = $p.ToLowerInvariant()
    if ($Seen.ContainsKey($key)) { return }
    $Seen[$key] = $true
    [void]$List.Add($p)
}

# Смотрит python.exe в корне и на 1-2 уровнях вглубь, пропуская служебные
# папки (bin с shim'ами pymanager, Lib, Scripts и т.п.).
function Add-PythonTree {
    param(
        [System.Collections.ArrayList]$List,
        [System.Collections.Hashtable]$Seen,
        [string]$Root,
        [int]$Levels = 1
    )
    if (-not $Root) { return }
    if (-not (Test-Path -LiteralPath $Root -PathType Container)) { return }
    Add-Candidate $List $Seen (Join-Path $Root 'python.exe')
    if ($Levels -le 0) { return }
    $skip = @('bin', 'scripts', 'lib', 'libs', 'dlls', 'include', 'tcl', 'tools', 'doc', 'help', 'idle', 'pycache', '__pycache__')
    $dirs = @(Get-ChildItem -LiteralPath $Root -Directory -ErrorAction SilentlyContinue)
    foreach ($d in $dirs) {
        if ($skip -contains $d.Name.ToLowerInvariant()) { continue }
        Add-Candidate $List $Seen (Join-Path $d.FullName 'python.exe')
        if ($Levels -gt 1) {
            $subs = @(Get-ChildItem -LiteralPath $d.FullName -Directory -ErrorAction SilentlyContinue)
            foreach ($s in $subs) {
                if ($skip -contains $s.Name.ToLowerInvariant()) { continue }
                Add-Candidate $List $Seen (Join-Path $s.FullName 'python.exe')
            }
        }
    }
}

function Add-RegistryCandidates {
    param(
        [System.Collections.ArrayList]$List,
        [System.Collections.Hashtable]$Seen
    )
    $roots = @(
        'HKCU:\Software\Python',
        'HKLM:\Software\Python',
        'HKLM:\Software\WOW6432Node\Python',
        'HKCU:\Software\WOW6432Node\Python'
    )
    foreach ($rootKey in $roots) {
        if (-not (Test-Path -LiteralPath $rootKey)) { continue }
        $companies = @(Get-ChildItem -LiteralPath $rootKey -ErrorAction SilentlyContinue)
        foreach ($company in $companies) {
            $tags = @(Get-ChildItem -LiteralPath $company.PSPath -ErrorAction SilentlyContinue)
            foreach ($tag in $tags) {
                $ipPath = Join-Path $tag.PSPath 'InstallPath'
                if (-not (Test-Path -LiteralPath $ipPath)) { continue }
                $ipKey = Get-Item -LiteralPath $ipPath -ErrorAction SilentlyContinue
                if (-not $ipKey) { continue }
                foreach ($valueName in @('ExecutablePath', 'WindowedExecutablePath', '')) {
                    $value = $ipKey.GetValue($valueName)
                    if (-not $value) { continue }
                    $text = [string]$value
                    if ($text -match '\.exe"?$') {
                        Add-Candidate $List $Seen $text
                    } else {
                        Add-Candidate $List $Seen (Join-Path $text 'python.exe')
                    }
                }
                $defaultDir = $ipKey.GetValue('')
                if ($defaultDir) {
                    Add-Candidate $List $Seen (Join-Path ([string]$defaultDir) 'python.exe')
                }
            }
        }
    }
}

function Add-StoreCandidates {
    param(
        [System.Collections.ArrayList]$List,
        [System.Collections.Hashtable]$Seen
    )
    # Пакеты Microsoft Store: PythonSoftwareFoundation.Python.3.12_...
    if (Get-Command Get-AppxPackage -ErrorAction SilentlyContinue) {
        $pkgs = @(Get-AppxPackage -Name 'PythonSoftwareFoundation.Python.*' -ErrorAction SilentlyContinue)
        foreach ($pkg in $pkgs) {
            if ($pkg.InstallLocation) {
                Add-PythonTree $List $Seen ([string]$pkg.InstallLocation) 1
            }
        }
    }
    # Видимые папки-алиасы Store-пакетов (не нулевые заглушки в корне WindowsApps).
    $wa = Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps'
    if (Test-Path -LiteralPath $wa) {
        $dirs = @(Get-ChildItem -LiteralPath $wa -Directory -Filter 'PythonSoftwareFoundation.Python.*' -ErrorAction SilentlyContinue)
        foreach ($d in $dirs) {
            Add-PythonTree $List $Seen $d.FullName 0
        }
    }
}

function Add-PathPythonCandidates {
    param(
        [System.Collections.ArrayList]$List,
        [System.Collections.Hashtable]$Seen
    )
    foreach ($name in @('python', 'python3')) {
        $cmds = @(Get-Command $name -All -ErrorAction SilentlyContinue)
        foreach ($cmd in $cmds) {
            $src = $null
            if ($cmd.Source) { $src = [string]$cmd.Source }
            elseif ($cmd.Path) { $src = [string]$cmd.Path }
            if (-not $src) { continue }
            # Заглушка Microsoft Store в корне WindowsApps: запуск открывает магазин.
            if ($src -like '*\WindowsApps\*') { continue }
            # Глобальные алиасы pymanager (python.exe в Python\bin) при отсутствии
            # рантайма сами запускают установку — проверять их как рантайм нельзя.
            $binDir = Join-Path $env:LOCALAPPDATA 'Python\bin'
            if ($src.StartsWith($binDir, [StringComparison]::OrdinalIgnoreCase)) { continue }
            Add-Candidate $List $Seen $src
        }
    }
}

function Add-LauncherCandidates {
    param(
        [System.Collections.ArrayList]$List,
        [System.Collections.Hashtable]$Seen
    )
    foreach ($launcher in @(Get-LauncherPaths)) {
        $r = Invoke-Captured -FilePath $launcher -Arguments @('list', '-f', 'exe') -TimeoutMs 7000
        if (-not $r.TimedOut -and $r.ExitCode -eq 0) {
            $matches = [regex]::Matches($r.StdOut, '[A-Za-z]:\\[^\r\n"'']*?python\.exe')
            foreach ($m in $matches) { Add-Candidate $List $Seen $m.Value }
            continue
        }
        # Старый py.exe (PEP 397) не знает list, зато умеет -0p.
        $r2 = Invoke-Captured -FilePath $launcher -Arguments @('-0p') -TimeoutMs 7000
        if (-not $r2.TimedOut -and $r2.ExitCode -eq 0) {
            $matches = [regex]::Matches($r2.StdOut, '[A-Za-z]:\\[^\r\n"'']*?python\.exe')
            foreach ($m in $matches) { Add-Candidate $List $Seen $m.Value }
        }
    }
}

function Add-PathCandidate {
    param(
        [System.Collections.ArrayList]$List,
        [System.Collections.Hashtable]$Seen,
        [string]$Path
    )
    if (-not $Path) { return }
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return }
    $key = $Path.ToLowerInvariant()
    if ($Seen.ContainsKey($key)) { return }
    $Seen[$key] = $true
    [void]$List.Add($Path)
}

function Get-LauncherPaths {
    $list = New-Object System.Collections.ArrayList
    $seen = @{}
    foreach ($name in @('pymanager', 'py')) {
        $cmds = @(Get-Command $name -All -ErrorAction SilentlyContinue)
        foreach ($cmd in $cmds) {
            $src = $null
            if ($cmd.Source) { $src = [string]$cmd.Source }
            elseif ($cmd.Path) { $src = [string]$cmd.Path }
            if (-not $src) { continue }
            if ($src -notmatch '\.exe$') { continue }
            Add-PathCandidate $list $seen $src
        }
    }
    $fixed = @(
        (Join-Path $env:LOCALAPPDATA 'Python\bin\pymanager.exe'),
        (Join-Path $env:LOCALAPPDATA 'Python\bin\py.exe'),
        (Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps\pymanager.exe'),
        (Join-Path $env:WINDIR 'py.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Launcher\py.exe')
    )
    foreach ($p in $fixed) { Add-PathCandidate $list $seen $p }

    # Команды Python install manager лежат в папке MSIX-пакета под WindowsApps.
    $wa = Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps'
    if (Test-Path -LiteralPath $wa) {
        $dirs = @(Get-ChildItem -LiteralPath $wa -Directory -Filter 'PythonSoftwareFoundation.PythonManager_*' -ErrorAction SilentlyContinue)
        foreach ($d in $dirs) {
            foreach ($exe in @('pymanager.exe', 'py.exe')) {
                Add-PathCandidate $list $seen (Join-Path $d.FullName $exe)
            }
        }
    }
    # Если install_dir/global_dir переопределены в конфиге pymanager.
    $cfg = Join-Path $env:APPDATA 'Python\pymanager.json'
    if (Test-Path -LiteralPath $cfg) {
        try {
            $json = Get-Content -LiteralPath $cfg -Raw -Encoding UTF8 | ConvertFrom-Json
            $globalDir = $json.global_dir
            if ($globalDir) {
                foreach ($exe in @('pymanager.exe', 'py.exe')) {
                    Add-PathCandidate $list $seen (Join-Path ([string]$globalDir) $exe)
                }
            }
        } catch { }
    }
    return $list
}

function Get-PythonCandidatePaths {
    $list = New-Object System.Collections.ArrayList
    $seen = @{}

    # 1. Реестр PEP 514.
    Add-RegistryCandidates $list $seen

    # 2. Стандартные папки установщика python.org.
    $programsPython = Join-Path $env:LOCALAPPDATA 'Programs\Python'
    if (Test-Path -LiteralPath $programsPython) {
        $dirs = @(Get-ChildItem -LiteralPath $programsPython -Directory -Filter 'Python*' -ErrorAction SilentlyContinue)
        foreach ($d in $dirs) { Add-PythonTree $list $seen $d.FullName 0 }
    }
    foreach ($base in @($env:ProgramFiles, ${env:ProgramFiles(x86)})) {
        if (-not $base) { continue }
        if (-not (Test-Path -LiteralPath $base)) { continue }
        $dirs = @(Get-ChildItem -LiteralPath $base -Directory -Filter 'Python*' -ErrorAction SilentlyContinue)
        foreach ($d in $dirs) {
            if ($d.Name -like 'PythonSoftwareFoundation*') { continue }
            Add-PythonTree $list $seen $d.FullName 0
        }
    }
    foreach ($dir in @('C:\Python313', 'C:\Python312', 'C:\Python311', 'C:\Python310')) {
        Add-PythonTree $list $seen $dir 0
    }

    # 3. Python install manager (PEP 773).
    $pmRoot = Join-Path $env:LOCALAPPDATA 'Python'
    if (Test-Path -LiteralPath $pmRoot) {
        # bin пропускаем: python.exe там может быть shim'ом, который при
        # отсутствии рантайма сам запускает установку.
        Add-PythonTree $list $seen $pmRoot 2
    }
    $cfg = Join-Path $env:APPDATA 'Python\pymanager.json'
    if (Test-Path -LiteralPath $cfg) {
        try {
            $json = Get-Content -LiteralPath $cfg -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($json.install_dir) {
                Add-PythonTree $list $seen ([string]$json.install_dir) 2
            }
        } catch { }
    }

    # 4. Conda/Miniconda.
    $condaDirs = @(
        (Join-Path $env:USERPROFILE 'miniconda3'),
        (Join-Path $env:USERPROFILE 'anaconda3'),
        (Join-Path $env:LOCALAPPDATA 'miniconda3'),
        (Join-Path $env:LOCALAPPDATA 'anaconda3'),
        (Join-Path $env:LOCALAPPDATA 'Continuum\anaconda3'),
        (Join-Path $env:ProgramData 'miniconda3'),
        (Join-Path $env:ProgramData 'anaconda3'),
        'C:\ProgramData\Anaconda3'
    )
    foreach ($d in $condaDirs) { Add-PythonTree $list $seen $d 0 }

    # 5. Microsoft Store (MSIX-пакеты).
    Add-StoreCandidates $list $seen

    # 6. PATH (кроме заглушек WindowsApps).
    Add-PathPythonCandidates $list $seen

    # 7. Установленные рантаймы через launcher'ы: py -0p / py list -f exe.
    Add-LauncherCandidates $list $seen

    return $list
}

# ---- Выбор подходящего Python ------------------------------------------

function Get-PythonRuntime {
    $candidates = @(Get-PythonCandidatePaths)
    $records = New-Object System.Collections.ArrayList
    $seenReal = @{}

    foreach ($cand in $candidates) {
        $probe = Get-PythonProbe $cand
        if (-not $probe) { continue }
        $real = ''
        if ($probe.executable) { $real = [string]$probe.executable }
        if (-not $real) { continue }
        try {
            $real = [IO.Path]::GetFullPath($real)
        } catch { continue }
        try {
            if (-not (Test-Path -LiteralPath $real -PathType Leaf)) { continue }
        } catch { continue }
        $key = $real.ToLowerInvariant()
        if ($seenReal.ContainsKey($key)) { continue }
        $seenReal[$key] = $true

        $major = [int]$probe.major
        $minor = [int]$probe.minor
        $patch = 0
        try { $patch = [int]$probe.patch } catch { $patch = 0 }
        $version = [version]("{0}.{1}.{2}" -f $major, $minor, $patch)
        $dir = Split-Path -Parent $real
        $pythonw = Join-Path $dir 'pythonw.exe'
        if (-not (Test-Path -LiteralPath $pythonw -PathType Leaf)) { $pythonw = $real }

        $record = [pscustomobject]@{
            Path = $real
            Pythonw = $pythonw
            Version = $version
            Major = $major
            Minor = $minor
            Bits = [int]$probe.bits
            Tkinter = [bool]$probe.tkinter
            Venv = [bool]$probe.venv
            Pillow = [bool]$probe.pillow
            Dnd = [bool]$probe.dnd
            Prefix = [string]$probe.prefix
            BasePrefix = [string]$probe.base_prefix
        }
        [void]$records.Add($record)
    }

    $usable = @($records | Where-Object {
        $_.Tkinter -and $_.Bits -eq 64 -and $_.Version -ge [version]'3.10'
    })
    $selected = $null
    if ($usable.Count -gt 0) {
        $selected = $usable |
            Sort-Object @{ Expression = { $_.Version }; Descending = $true },
                        @{ Expression = { $_.Venv }; Descending = $true } |
            Select-Object -First 1
    }
    return [pscustomobject]@{
        Selected = $selected
        All = $records
    }
}

function Find-PyManager {
    $launchers = @(Get-LauncherPaths)
    # Сначала явный pymanager.exe — он не конфликтует со старым py.exe.
    foreach ($path in $launchers) {
        if ([IO.Path]::GetFileName($path).ToLowerInvariant() -eq 'pymanager.exe') {
            return $path
        }
    }
    foreach ($path in $launchers) {
        if ([IO.Path]::GetFileName($path).ToLowerInvariant() -ne 'py.exe') { continue }
        $r = Invoke-Captured -FilePath $path -Arguments @('list', '-f', 'exe') -TimeoutMs 6000
        if (-not $r.TimedOut -and $r.ExitCode -eq 0) { return $path }
        $r2 = Invoke-Captured -FilePath $path -Arguments @('list', '--format=exe') -TimeoutMs 6000
        if (-not $r2.TimedOut -and $r2.ExitCode -eq 0) { return $path }
    }
    return $null
}

# ---- venv и зависимости ------------------------------------------------

function Get-VenvInfo {
    $py = Join-Path $venvDir 'Scripts\python.exe'
    $pyw = Join-Path $venvDir 'Scripts\pythonw.exe'
    $info = [pscustomobject]@{
        Exists = $false
        Usable = $false
        Python = $py
        Pythonw = $pyw
        Probe = $null
    }
    if (-not (Test-Path -LiteralPath $py -PathType Leaf)) { return $info }
    $info.Exists = $true
    $probe = Get-PythonProbe $py
    if (-not $probe) { return $info }
    $info.Probe = $probe
    $isVenv = ([string]$probe.prefix -ne [string]$probe.base_prefix)
    $versionOk = ([int]$probe.major -eq 3 -and [int]$probe.minor -ge 10)
    $bitsOk = ([int]$probe.bits -eq 64)
    $info.Usable = ($isVenv -and $versionOk -and $bitsOk -and [bool]$probe.tkinter)
    return $info
}

function Initialize-AppVenv {
    param([string]$BasePython)
    if (-not $BasePython) { return $null }
    $info = Get-VenvInfo
    if (-not $info.Usable) {
        Write-Host 'Создаю отдельное окружение Python для программы (venv)...' -ForegroundColor Yellow
        if (Test-Path -LiteralPath $venvDir) {
            try {
                Remove-Item -LiteralPath $venvDir -Recurse -Force -ErrorAction Stop
            } catch {
                Write-Host ('Не удалось удалить старое окружение: ' + $_.Exception.Message) -ForegroundColor DarkYellow
            }
        }
        $parent = Split-Path -Parent $venvDir
        if (-not (Test-Path -LiteralPath $parent)) {
            New-Item -ItemType Directory -Path $parent -Force | Out-Null
        }
        & $BasePython -m venv $venvDir 2>&1 | ForEach-Object { Write-Host $_ }
        $code = $LASTEXITCODE
        Write-Host ("Создание venv: код возврата $code") -ForegroundColor DarkGray
        $info = Get-VenvInfo
        if (-not $info.Usable) {
            Write-Host 'Окружение venv не создалось или в нём нет tkinter.' -ForegroundColor DarkYellow
            return $null
        }
    }

    $venvPython = Join-Path $venvDir 'Scripts\python.exe'
    & $venvPython -m pip --version *> $null
    if ($LASTEXITCODE -ne 0) {
        Write-Host 'Включаю pip в окружении (ensurepip)...' -ForegroundColor Yellow
        & $venvPython -m ensurepip --upgrade 2>&1 | ForEach-Object { Write-Host $_ }
    }

    Write-Host 'Устанавливаю/обновляю библиотеки Pillow и tkinterdnd2 в окружение программы...' -ForegroundColor Yellow
    & $venvPython -m pip install --upgrade --disable-pip-version-check pillow tkinterdnd2 2>&1 |
        ForEach-Object { Write-Host $_ }
    $pipCode = $LASTEXITCODE
    Write-Host ("pip: код возврата $pipCode") -ForegroundColor DarkGray

    $info = Get-VenvInfo
    if ($info.Usable -and $info.Probe -and $info.Probe.pillow -and $info.Probe.dnd) {
        return $info
    }
    return $null
}

function Install-DepsToBase {
    param([string]$BasePython)
    if (-not $BasePython) { return $false }
    Write-Host 'Ставлю библиотеки в базовый Python (запасной вариант)...' -ForegroundColor Yellow
    & $BasePython -m pip --version *> $null
    if ($LASTEXITCODE -ne 0) {
        & $BasePython -m ensurepip --upgrade 2>&1 | ForEach-Object { Write-Host $_ }
    }
    & $BasePython -m pip install --user --upgrade --disable-pip-version-check pillow tkinterdnd2 2>&1 |
        ForEach-Object { Write-Host $_ }
    $code = $LASTEXITCODE
    Write-Host ("pip (--user): код возврата $code") -ForegroundColor DarkGray
    $probe = Get-PythonProbe $BasePython
    return [bool]($probe -and $probe.pillow -and $probe.dnd)
}

function Initialize-AppEnvironment {
    param($Status)
    if (-not $Status -or -not $Status.Python) { return $false }
    $venv = Initialize-AppVenv $Status.Python.Path
    if ($venv) { return $true }
    return (Install-DepsToBase $Status.Python.Path)
}

# ---- Общий статус -------------------------------------------------------

function Get-Status {
    $runtime = Get-PythonRuntime
    $base = $runtime.Selected
    $missing = New-Object System.Collections.ArrayList
    $launchPython = $null
    $launchPythonw = $null
    $launchMode = ''
    $venvInfo = Get-VenvInfo

    if (-not $base) {
        [void]$missing.Add('Python (3.10+, 64-бит)')
        [void]$missing.Add('tkinter (Tcl/Tk в составе Python)')
        [void]$missing.Add('Pillow')
        [void]$missing.Add('tkinterdnd2')
    } else {
        if ($venvInfo.Usable -and $venvInfo.Probe -and $venvInfo.Probe.pillow -and $venvInfo.Probe.dnd) {
            # Штатный режим: отдельное окружение программы полностью готово.
            $launchPython = $venvInfo.Python
            if (Test-Path -LiteralPath $venvInfo.Pythonw -PathType Leaf) {
                $launchPythonw = $venvInfo.Pythonw
            } else {
                $launchPythonw = $venvInfo.Python
            }
            $launchMode = 'venv'
        } elseif ($base.Pillow -and $base.Dnd) {
            # Запасной режим: библиотеки уже есть в базовом Python.
            $launchPython = $base.Path
            $launchPythonw = $base.Pythonw
            $launchMode = 'base'
        } elseif ($venvInfo.Usable -and $venvInfo.Probe) {
            # Окружение есть, но библиотек в нём не хватает — ставим в него.
            if (-not $venvInfo.Probe.pillow) { [void]$missing.Add('Pillow') }
            if (-not $venvInfo.Probe.dnd) { [void]$missing.Add('tkinterdnd2') }
            $launchPython = $venvInfo.Python
            if (Test-Path -LiteralPath $venvInfo.Pythonw -PathType Leaf) {
                $launchPythonw = $venvInfo.Pythonw
            } else {
                $launchPythonw = $venvInfo.Python
            }
            $launchMode = 'venv'
        } else {
            if (-not $base.Pillow) { [void]$missing.Add('Pillow') }
            if (-not $base.Dnd) { [void]$missing.Add('tkinterdnd2') }
            $launchPython = $base.Path
            $launchPythonw = $base.Pythonw
            $launchMode = 'base'
        }
    }

    $ffmpeg = Find-Tool 'ffmpeg'
    $ffprobe = Find-Tool 'ffprobe'
    if (-not $ffmpeg) { [void]$missing.Add('ffmpeg') }
    if (-not $ffprobe) { [void]$missing.Add('ffprobe') }

    return [pscustomobject]@{
        Missing = $missing
        Python = $base
        Runtime = $runtime
        VenvInfo = $venvInfo
        LaunchPython = $launchPython
        LaunchPythonw = $launchPythonw
        LaunchMode = $launchMode
        Ffmpeg = $ffmpeg
        Ffprobe = $ffprobe
    }
}

function Write-StatusDetails {
    param($Status)
    if ($Status.Python) {
        Write-Host ("Базовый Python: {0} ({1}, {2}-бит, tkinter: да, venv: {3})" -f `
            $Status.Python.Path, $Status.Python.Version, $Status.Python.Bits,
            $(if ($Status.Python.Venv) { 'да' } else { 'нет' })) -ForegroundColor DarkGray
    } else {
        Write-Host 'Подходящий Python (3.10+, 64-бит, tkinter) не найден.' -ForegroundColor DarkYellow
        if ($Status.Runtime -and $Status.Runtime.All) {
            foreach ($rec in @($Status.Runtime.All)) {
                Write-Host ("  найден, но не подходит: {0} {1}, {2}-бит, tkinter: {3}" -f `
                    $rec.Path, $rec.Version, $rec.Bits, $(if ($rec.Tkinter) { 'да' } else { 'нет' })) -ForegroundColor DarkGray
            }
        }
    }
    if ($Status.VenvInfo.Exists) {
        Write-Host ("Окружение venv: {0} (рабочее: {1})" -f $venvDir, $(if ($Status.VenvInfo.Usable) { 'да' } else { 'нет' })) -ForegroundColor DarkGray
    } else {
        Write-Host ("Окружение venv: ещё не создано ({0})" -f $venvDir) -ForegroundColor DarkGray
    }
    Write-Host ("ffmpeg: {0}" -f $(if ($Status.Ffmpeg) { $Status.Ffmpeg } else { 'не найден' })) -ForegroundColor DarkGray
    Write-Host ("ffprobe: {0}" -f $(if ($Status.Ffprobe) { $Status.Ffprobe } else { 'не найден' })) -ForegroundColor DarkGray
}

# ---- Установка Python ---------------------------------------------------

function Find-Winget {
    $cmd = Get-Command 'winget.exe' -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $cmd) {
        $cmd = Get-Command 'winget' -ErrorAction SilentlyContinue | Select-Object -First 1
    }
    if (-not $cmd) { return $null }
    if ($cmd.Source) { return [string]$cmd.Source }
    if ($cmd.Path) { return [string]$cmd.Path }
    return $null
}

function Invoke-Winget {
    param([string[]]$WingetArgs)
    $winget = Find-Winget
    if (-not $winget) {
        Write-Host 'winget не найден.' -ForegroundColor Yellow
        return 127
    }
    Write-Host ('> winget ' + ($WingetArgs -join ' ')) -ForegroundColor DarkGray
    & $winget @WingetArgs 2>&1 | ForEach-Object { Write-Host $_ }
    $code = $LASTEXITCODE
    Write-Host ("winget: код возврата $code") -ForegroundColor DarkGray
    return $code
}

function Install-PyManagerRuntime {
    param([string]$Manager)
    if (-not $Manager) { return $false }
    Write-Host ("Python install manager: {0}" -f $Manager) -ForegroundColor Cyan
    # Необязательная проверка конфигурации; ошибки не мешают установке рантайма.
    & $Manager install --configure -y 2>&1 | ForEach-Object { Write-Host $_ }
    Write-Host ("configure: код возврата $LASTEXITCODE") -ForegroundColor DarkGray

    foreach ($tag in @('3.13', 'default')) {
        Write-Host ("Устанавливаю Python ({0}) через Python install manager..." -f $tag) -ForegroundColor Yellow
        & $Manager install $tag 2>&1 | ForEach-Object { Write-Host $_ }
        $code = $LASTEXITCODE
        Write-Host ("Установка Python {0}: код возврата {1}" -f $tag, $code) -ForegroundColor DarkGray
        Update-Path
        if ($code -eq 0) {
            $rt = Get-PythonRuntime
            if ($rt.Selected) { return $true }
        }
    }
    return $false
}

function Install-Python {
    Write-Host ''
    Write-Host '--- Python ---' -ForegroundColor Cyan
    $rt = Get-PythonRuntime
    if ($rt.Selected) { return $rt.Selected }

    $winget = Find-Winget
    $manager = Find-PyManager

    # 1. Официальный современный путь: Python install manager (PEP 773).
    if (-not $manager -and $winget) {
        Write-Host 'Устанавливаю Python install manager через winget...' -ForegroundColor Yellow
        [void](Invoke-Winget @('install', '9NQ7512CXL7T', '-e', '--accept-package-agreements', '--accept-source-agreements', '--disable-interactivity'))
        Update-Path
        $manager = Find-PyManager
    }
    if (-not $manager) {
        Write-Host 'Пробую установить Python install manager из официального appinstaller...' -ForegroundColor Yellow
        if (Get-Command Add-AppxPackage -ErrorAction SilentlyContinue) {
            try {
                Add-AppxPackage -AppInstallerFile 'https://www.python.org/ftp/python/pymanager/pymanager.appinstaller' -ErrorAction Stop
            } catch {
                Write-Host ('appinstaller: ' + $_.Exception.Message) -ForegroundColor DarkYellow
            }
        }
        Update-Path
        $manager = Find-PyManager
    }
    if ($manager) {
        if (Install-PyManagerRuntime $manager) {
            $rt = Get-PythonRuntime
            if ($rt.Selected) { return $rt.Selected }
        }
    }

    # 2. Классический установщик python.org через winget (user-scope, без admin).
    if ($winget) {
        Write-Host 'Пробую установить Python 3.13 через winget (для текущего пользователя)...' -ForegroundColor Yellow
        [void](Invoke-Winget @('install', '--id', 'Python.Python.3.13', '-e', '--scope', 'user',
            '--source', 'winget', '--silent', '--accept-source-agreements',
            '--accept-package-agreements', '--disable-interactivity'))
        Update-Path
        $rt = Get-PythonRuntime
        if ($rt.Selected) { return $rt.Selected }
    }

    # 3. Прямая загрузка официального установщика с python.org.
    Write-Host 'Скачиваю официальный установщик Python 3.13 с python.org...' -ForegroundColor Yellow
    if (Install-PythonFromPythonOrg) {
        Update-Path
        $rt = Get-PythonRuntime
        if ($rt.Selected) { return $rt.Selected }
    }
    return $null
}

function Get-UrlText {
    param([string]$Url, [int]$TimeoutSec = 30)
    $oldProgress = $ProgressPreference
    $ProgressPreference = 'SilentlyContinue'
    try {
        $response = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec $TimeoutSec -ErrorAction Stop
        return [string]$response.Content
    } catch {
        Write-Host ('Не удалось получить ' + $Url + ': ' + $_.Exception.Message) -ForegroundColor DarkYellow
        return $null
    } finally {
        $ProgressPreference = $oldProgress
    }
}

function Save-UrlToFile {
    param([string]$Url, [string]$OutFile, [int]$TimeoutSec = 600)
    $oldProgress = $ProgressPreference
    $ProgressPreference = 'SilentlyContinue'
    try {
        Invoke-WebRequest -Uri $Url -OutFile $OutFile -UseBasicParsing -TimeoutSec $TimeoutSec -ErrorAction Stop
        return $true
    } catch {
        Write-Host ('Ошибка загрузки ' + $Url + ': ' + $_.Exception.Message) -ForegroundColor Red
        return $false
    } finally {
        $ProgressPreference = $oldProgress
    }
}

function Install-PythonFromPythonOrg {
    $index = Get-UrlText 'https://www.python.org/ftp/python/' 30
    if (-not $index) { return $false }
    $found = [regex]::Matches($index, 'href="(3\.13\.(\d+))/"')
    $versions = @()
    foreach ($m in $found) {
        $versions += [pscustomobject]@{
            Version = [string]$m.Groups[1].Value
            Patch = [int]$m.Groups[2].Value
        }
    }
    if ($versions.Count -eq 0) {
        Write-Host 'В каталоге python.org не найдена ветка 3.13.' -ForegroundColor Red
        return $false
    }
    $latest = ($versions | Sort-Object Patch -Descending | Select-Object -First 1).Version
    $url = "https://www.python.org/ftp/python/$latest/python-$latest-amd64.exe"
    $outFile = Join-Path $env:TEMP ("python-" + $latest + "-amd64.exe")
    $logFile = Join-Path $env:TEMP 'ffmpegtools_python_install.log'
    Write-Host ("Версия {0}: {1}" -f $latest, $url) -ForegroundColor DarkGray
    if (-not (Save-UrlToFile $url $outFile 600)) { return $false }

    try {
        $sig = Get-AuthenticodeSignature -FilePath $outFile -ErrorAction Stop
        if ($sig.Status -ne 'Valid') {
            Write-Host ('Подпись установщика недействительна: ' + $sig.Status) -ForegroundColor Red
            Remove-Item -LiteralPath $outFile -Force
            return $false
        }
        $subject = ''
        if ($sig.SignerCertificate) { $subject = [string]$sig.SignerCertificate.Subject }
        if ($subject -notmatch 'Python Software Foundation') {
            Write-Host ('Установщик подписан не Python Software Foundation: ' + $subject) -ForegroundColor Red
            Remove-Item -LiteralPath $outFile -Force
            return $false
        }
        Write-Host ("Подпись проверена: " + $subject) -ForegroundColor Green

        # Официальные тихие ключи установщика python.org (раздел 4.11.3 документации).
        $argLine = '/quiet InstallAllUsers=0 PrependPath=1 Include_test=0 ' +
                   'Include_tcltk=1 Include_pip=1 Include_launcher=1 ' +
                   'InstallLauncherAllUsers=0 Include_doc=0 ' +
                   '/log "' + $logFile + '"'
        $proc = Start-Process -FilePath $outFile -ArgumentList $argLine -Wait -PassThru
        $code = $proc.ExitCode
        Write-Host ("Установщик python.org: код возврата {0}" -f $code) -ForegroundColor DarkGray
        Remove-Item -LiteralPath $outFile -Force
        return ($code -eq 0 -or $code -eq 3010)
    } catch {
        Write-Host ('Ошибка установки Python: ' + $_.Exception.Message) -ForegroundColor Red
        try { Remove-Item -LiteralPath $outFile -Force } catch { }
        return $false
    }
}

# ---- Установка ffmpeg ---------------------------------------------------

function Install-Ffmpeg {
    Write-Host ''
    Write-Host '--- ffmpeg ---' -ForegroundColor Cyan
    if ((Find-Tool 'ffmpeg') -and (Find-Tool 'ffprobe')) { return $true }

    $winget = Find-Winget
    if ($winget) {
        Write-Host 'Устанавливаю ffmpeg через winget...' -ForegroundColor Yellow
        [void](Invoke-Winget @('install', '--id', 'Gyan.FFmpeg', '-e', '--source', 'winget',
            '--silent', '--accept-source-agreements', '--accept-package-agreements',
            '--disable-interactivity'))
        Update-Path
        if ((Find-Tool 'ffmpeg') -and (Find-Tool 'ffprobe')) { return $true }
    }

    # Запасной путь: официальная сборка gyan.dev (ссылка с ffmpeg.org) + SHA-256.
    Write-Host 'Скачиваю сборку ffmpeg с gyan.dev (release essentials)...' -ForegroundColor Yellow
    $zipUrl = 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip'
    $shaUrl = $zipUrl + '.sha256'
    $zipFile = Join-Path $env:TEMP 'ffmpegtools_ffmpeg.zip'
    $extractDir = Join-Path $env:TEMP ('ffmpegtools_ffmpeg_' + [guid]::NewGuid().ToString('N'))
    if (-not (Save-UrlToFile $zipUrl $zipFile 900)) { return $false }
    try {
        $shaText = Get-UrlText $shaUrl 30
        if (-not $shaText) { throw 'не удалось получить SHA-256' }
        $expected = (($shaText.Trim() -split '\s+')[0]).ToLowerInvariant()
        $actual = (Get-FileHash -LiteralPath $zipFile -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($expected -notmatch '^[0-9a-f]{64}$' -or $actual -ne $expected) {
            throw ('SHA-256 не совпадает: ожидалось ' + $expected + ', получено ' + $actual)
        }
        Write-Host 'SHA-256 архива ffmpeg совпадает.' -ForegroundColor Green
        New-Item -ItemType Directory -Path $extractDir -Force | Out-Null
        Expand-Archive -LiteralPath $zipFile -DestinationPath $extractDir -Force -ErrorAction Stop
        $ffmpegExe = Get-ChildItem -LiteralPath $extractDir -Filter 'ffmpeg.exe' -File -Recurse -ErrorAction Stop |
            Select-Object -First 1
        $ffprobeExe = Get-ChildItem -LiteralPath $extractDir -Filter 'ffprobe.exe' -File -Recurse -ErrorAction Stop |
            Select-Object -First 1
        if (-not $ffmpegExe -or -not $ffprobeExe) { throw 'в архиве нет ffmpeg.exe/ffprobe.exe' }
        $dest = Join-Path $env:LOCALAPPDATA 'FFmpegTools\ffmpeg\bin'
        if (-not (Test-Path -LiteralPath $dest)) {
            New-Item -ItemType Directory -Path $dest -Force | Out-Null
        }
        Copy-Item -LiteralPath $ffmpegExe.FullName -Destination (Join-Path $dest 'ffmpeg.exe') -Force
        Copy-Item -LiteralPath $ffprobeExe.FullName -Destination (Join-Path $dest 'ffprobe.exe') -Force
        Remove-Item -LiteralPath $extractDir -Recurse -Force
        Remove-Item -LiteralPath $zipFile -Force
        Update-Path
        return [bool]((Test-Path -LiteralPath (Join-Path $dest 'ffmpeg.exe')) -and
                      (Test-Path -LiteralPath (Join-Path $dest 'ffprobe.exe')))
    } catch {
        Write-Host ('Не удалось установить ffmpeg вручную: ' + $_.Exception.Message) -ForegroundColor Red
        try { Remove-Item -LiteralPath $extractDir -Recurse -Force } catch { }
        try { Remove-Item -LiteralPath $zipFile -Force } catch { }
        return $false
    }
}

# ---- Установка всех компонентов ----------------------------------------

function Install-Components {
    param($Missing)

    Write-Host ''
    Write-Host '=== FFmpeg Tools: установка компонентов ===' -ForegroundColor Cyan
    Update-Path

    $status = Get-Status
    Write-StatusDetails $status

    if (-not $status.Python) {
        $selected = Install-Python
        Update-Path
        $status = Get-Status
        if (-not $selected -or -not $status.Python) {
            Write-Host 'Python не найден после установки.' -ForegroundColor Red
            return 'Python не удалось установить автоматически. Подробности — в логе установки.'
        }
    }
    Write-Host ("Выбран Python: {0} ({1})" -f $status.Python.Path, $status.Python.Version) -ForegroundColor Green

    $envOk = Initialize-AppEnvironment $status
    Update-Path
    $status = Get-Status
    if (-not $envOk -and $status.Missing.Count -gt 0) {
        $libsLeft = @($status.Missing | Where-Object { $_ -eq 'Pillow' -or $_ -eq 'tkinterdnd2' })
        if ($libsLeft.Count -gt 0) {
            Write-Host ('Библиотеки не установились: ' + ($libsLeft -join ', ')) -ForegroundColor Red
        }
    }

    if (-not $status.Ffmpeg -or -not $status.Ffprobe) {
        [void](Install-Ffmpeg)
    }

    Write-Host ''
    Write-Host 'Проверяю результат...' -ForegroundColor Cyan
    $final = Get-Status
    Write-StatusDetails $final
    if ($final.Missing.Count -eq 0) {
        Write-Host 'OK: все компоненты найдены.' -ForegroundColor Green
        return $null
    }
    $text = 'Не удалось установить: ' + ($final.Missing -join ', ')
    Write-Host $text -ForegroundColor Red
    return $text
}

# ---- Запуск программы и окно с недостающими ----------------------------

function Start-App {
    param($Status)
    if (-not $Status.LaunchPythonw) { return $false }
    try {
        # Если ffmpeg найден в портативной папке winget/нашей папке, а не в PATH,
        # передаём эту папку приложению через PATH текущего процесса.
        foreach ($tool in @($Status.Ffmpeg, $Status.Ffprobe)) {
            if (-not $tool) { continue }
            $dir = Split-Path -Parent $tool
            if ($dir -and ($env:Path -notlike ($dir + '*'))) {
                $env:Path = $dir + ';' + $env:Path
            }
        }
        $argLine = '"' + $entry + '"'
        foreach ($a in $AppArgs) { $argLine += ' ' + (ConvertTo-Arg ([string]$a)) }
        $exe = $Status.LaunchPythonw
        try {
            Start-Process -FilePath $exe -ArgumentList $argLine -WorkingDirectory $root -ErrorAction Stop | Out-Null
        } catch {
            if (-not $Status.LaunchPython) { throw }
            Start-Process -FilePath $Status.LaunchPython -ArgumentList $argLine -WorkingDirectory $root -ErrorAction Stop | Out-Null
        }
        return $true
    } catch {
        return $false
    }
}

function Show-Missing {
    param($Missing)
    $form = New-Object System.Windows.Forms.Form
    $form.Text = 'FFmpeg Tools — проверка компонентов'
    $form.FormBorderStyle = 'FixedDialog'
    $form.StartPosition = 'CenterScreen'
    $form.MaximizeBox = $false
    $form.MinimizeBox = $false
    $form.TopMost = $true
    $form.ClientSize = New-Object System.Drawing.Size(560, 340)
    $form.Font = New-Object System.Drawing.Font('Segoe UI', 9)

    $icon = New-Object System.Windows.Forms.Label
    $icon.Text = '?'
    $icon.Font = New-Object System.Drawing.Font('Segoe UI', 22, [System.Drawing.FontStyle]::Bold)
    $icon.ForeColor = [System.Drawing.Color]::FromArgb(0, 120, 215)
    $icon.AutoSize = $false
    $icon.TextAlign = 'MiddleCenter'
    $icon.Size = New-Object System.Drawing.Size(48, 48)
    $icon.Location = New-Object System.Drawing.Point(18, 18)
    $form.Controls.Add($icon)

    $title = New-Object System.Windows.Forms.Label
    $title.Text = 'Не найдены компоненты:'
    $title.Font = New-Object System.Drawing.Font('Segoe UI', 11, [System.Drawing.FontStyle]::Bold)
    $title.AutoSize = $false
    $title.Size = New-Object System.Drawing.Size(470, 26)
    $title.Location = New-Object System.Drawing.Point(76, 18)
    $form.Controls.Add($title)

    $list = New-Object System.Windows.Forms.Label
    $list.Text = (($Missing | ForEach-Object { '  •  ' + $_ }) -join "`r`n")
    $list.AutoSize = $false
    $list.Size = New-Object System.Drawing.Size(470, 120)
    $list.Location = New-Object System.Drawing.Point(76, 48)
    $form.Controls.Add($list)

    $note = New-Object System.Windows.Forms.Label
    $note.Text = ('«Обновить» — установит недостающее в папку пользователя (без прав администратора):' + "`r`n" +
        'Python (python.org / Python install manager), библиотеки в отдельное окружение и ffmpeg.')
    $note.AutoSize = $false
    $note.Size = New-Object System.Drawing.Size(510, 52)
    $note.Location = New-Object System.Drawing.Point(22, 190)
    $form.Controls.Add($note)

    $tip = New-Object System.Windows.Forms.ToolTip
    $tip.SetToolTip($icon, ('Проверяются: Python 3.10+ (64-бит, tkinter), Pillow, tkinterdnd2, ffmpeg, ffprobe.' + "`r`n" +
        'Python ищется в реестре PEP 514, Python install manager, Microsoft Store, стандартных папках и PATH.'))

    $yes = New-Object System.Windows.Forms.Button
    $yes.Text = 'Обновить'
    $yes.Size = New-Object System.Drawing.Size(130, 32)
    $yes.Location = New-Object System.Drawing.Point(250, 278)
    $yes.DialogResult = [System.Windows.Forms.DialogResult]::Yes
    $form.Controls.Add($yes)

    $no = New-Object System.Windows.Forms.Button
    $no.Text = 'Нет'
    $no.Size = New-Object System.Drawing.Size(130, 32)
    $no.Location = New-Object System.Drawing.Point(398, 278)
    $no.DialogResult = [System.Windows.Forms.DialogResult]::No
    $form.Controls.Add($no)

    $form.AcceptButton = $yes
    $form.CancelButton = $no
    return $form.ShowDialog()
}

# ---- Точка входа --------------------------------------------------------

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Initialize-Probe
Update-Path

# ---- режим установки: отдельное видимое окно ---------------------------

if ($Install) {
    $ErrorActionPreference = 'Continue'
    try { Start-Transcript -Path $installLog -Force | Out-Null } catch { }

    $errorText = $null
    try {
        $status = Get-Status
        $errorText = Install-Components $status.Missing
        if ($errorText) { Write-Host $errorText -ForegroundColor Red }
    } catch {
        $errorText = 'Ошибка установки: ' + $_.Exception.Message
        Write-Host $errorText -ForegroundColor Red
    }

    Write-Host ''
    Write-Host 'Окно закроется через несколько секунд...' -ForegroundColor DarkGray
    try { Stop-Transcript | Out-Null } catch { }
    if ($errorText) { Start-Sleep -Seconds 8 } else { Start-Sleep -Seconds 3 }
    exit 0
}

# ---- обычная проверка ------------------------------------------------

$status = Get-Status
if ($CheckOnly) {
    if ($status.Missing.Count -eq 0) {
        Write-Output 'OK: все компоненты найдены'
    } else {
        Write-Output ('НЕ НАЙДЕНО: ' + ($status.Missing -join ', '))
    }
    exit 0
}

if ($status.Missing.Count -eq 0) {
    [void](Start-App $status)
    exit 0
}

$answer = Show-Missing $status.Missing
if ($answer -ne [System.Windows.Forms.DialogResult]::Yes) {
    exit 0
}

# Установку запускаем отдельным видимым PowerShell, чтобы было видно прогресс.
$errorText = $null
try {
    $self = Join-Path $root 'check_env.ps1'
    $proc = Start-Process -FilePath 'powershell.exe' `
        -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"' + $self + '"'), '-Install') `
        -WorkingDirectory $root -PassThru -Wait -ErrorAction Stop
} catch {
    $errorText = Install-Components $status.Missing
}

$status = Get-Status
if ($status.Missing.Count -eq 0) {
    [void](Start-App $status)
    exit 0
}

$tail = 'Установить автоматически не удалось.'
if ($errorText) { $tail = $errorText }
if (Test-Path -LiteralPath $installLog) {
    $tail += "`r`n`r`nПодробности: $installLog"
}
$message = ('После обновления всё ещё не найдено:' + "`r`n`r`n" +
    (($status.Missing | ForEach-Object { '  •  ' + $_ }) -join "`r`n") + "`r`n`r`n" + $tail)
[void][System.Windows.Forms.MessageBox]::Show(
    $message,
    'FFmpeg Tools — компоненты не найдены',
    [System.Windows.Forms.MessageBoxButtons]::OK,
    [System.Windows.Forms.MessageBoxIcon]::Warning
)
exit 0
