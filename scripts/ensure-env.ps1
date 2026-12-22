# AccOps Windows 宿主机运行环境自检与依赖自动补齐脚本（兼容 Windows PowerShell 5.1 与 PowerShell 7）
# 策略：优先使用 Scoop 管理与安装依赖；若本机未安装 Scoop，则先自动下载安装 Scoop。
#
# 用法：
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\ensure-env.ps1
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\ensure-env.ps1 -CheckOnly
#   . "$PSScriptRoot\ensure-env.ps1"; Ensure-HostEnv

[CmdletBinding()]
param(
    [Alias('CheckOnly')]
    [switch]$EnvCheckOnly,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$EnvExtraArgs
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
} catch {}

try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
} catch {}

$script:MinComposeVersion = if ($env:ACCOPS_MIN_COMPOSE_VERSION) { $env:ACCOPS_MIN_COMPOSE_VERSION } else { '2.20.0' }
$script:ComposeDownloadVersion = if ($env:ACCOPS_COMPOSE_VERSION) { $env:ACCOPS_COMPOSE_VERSION } else { 'v2.32.4' }
$script:DockerWaitSeconds = 180
if ($env:ACCOPS_DOCKER_WAIT_SECONDS) {
    $parsedWait = 0
    if ([int]::TryParse($env:ACCOPS_DOCKER_WAIT_SECONDS, [ref]$parsedWait) -and $parsedWait -gt 0) {
        $script:DockerWaitSeconds = $parsedWait
    }
}
$script:AutoInstall = ($env:ACCOPS_AUTO_INSTALL -ne '0')
$script:MissingDeps = New-Object System.Collections.Generic.List[string]

function Write-AccInfo {
    param([string]$Message)
    Write-Host ("  • " + $Message) -ForegroundColor Cyan
}

function Write-AccOk {
    param([string]$Message)
    Write-Host ("  ✓ " + $Message) -ForegroundColor Green
}

function Write-AccWarn {
    param([string]$Message)
    Write-Host ("  ! " + $Message) -ForegroundColor Yellow
}

function Write-AccErr {
    param([string]$Message)
    Write-Host ("  ✗ " + $Message) -ForegroundColor Red
}

function Invoke-NativeCapture {
    param(
        [Parameter(Mandatory = $true)]
        [string]$FilePath,
        [string[]]$Arguments = @()
    )
    $oldPref = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $global:LASTEXITCODE = 0
        $raw = & $FilePath @Arguments 2>&1
        $code = $LASTEXITCODE
        if ($null -eq $code) { $code = 0 }
        $lines = @()
        if ($null -ne $raw) {
            $lines = @($raw | ForEach-Object { $_.ToString() })
        }
        return [pscustomobject]@{
            ExitCode = [int]$code
            Output   = ($lines -join "`n").Trim()
            Lines    = $lines
        }
    } catch {
        return [pscustomobject]@{
            ExitCode = 1
            Output   = $_.Exception.Message
            Lines    = @($_.Exception.Message)
        }
    } finally {
        $ErrorActionPreference = $oldPref
    }
}

function Invoke-NativeStream {
    param(
        [Parameter(Mandatory = $true)]
        [string]$FilePath,
        [string[]]$Arguments = @()
    )
    $oldPref = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $global:LASTEXITCODE = 0
        & $FilePath @Arguments
        $code = $LASTEXITCODE
        if ($null -eq $code) { return 0 }
        return [int]$code
    } catch {
        Write-AccWarn $_.Exception.Message
        return 1
    } finally {
        $ErrorActionPreference = $oldPref
    }
}

function Join-SafePath {
    param(
        [string]$Base,
        [string]$Child
    )
    if ([string]::IsNullOrWhiteSpace($Base) -or [string]::IsNullOrWhiteSpace($Child)) {
        return $null
    }
    return (Join-Path $Base $Child)
}

function Refresh-HostPath {
    $seen = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    $merged = New-Object System.Collections.Generic.List[string]

    $addDir = {
        param([string]$Dir)
        if ([string]::IsNullOrWhiteSpace($Dir)) { return }
        $trimmed = $Dir.Trim().TrimEnd('\')
        if ([string]::IsNullOrWhiteSpace($trimmed)) { return }
        if (-not (Test-Path -LiteralPath $trimmed -PathType Container)) { return }
        if ($seen.Add($trimmed)) {
            $merged.Add($trimmed)
        }
    }

    if ($env:PATH) {
        foreach ($entry in ($env:PATH -split ';')) {
            & $addDir $entry
        }
    }

    foreach ($scope in @('User', 'Machine')) {
        try {
            $regPath = [Environment]::GetEnvironmentVariable('Path', $scope)
            if ($regPath) {
                foreach ($entry in ($regPath -split ';')) {
                    & $addDir $entry
                }
            }
        } catch {}
    }

    $extraDirs = @(
        (Join-SafePath $env:USERPROFILE 'scoop\shims'),
        (Join-SafePath $env:ProgramData 'scoop\shims'),
        (Join-SafePath $env:ProgramFiles 'Docker\Docker\resources\bin'),
        (Join-SafePath $env:ProgramFiles 'Git\cmd'),
        (Join-SafePath $env:ProgramFiles 'Git\mingw64\bin'),
        (Join-SafePath $env:ProgramFiles 'Rancher Desktop\resources\resources\win32\bin'),
        (Join-SafePath $env:LOCALAPPDATA 'Programs\Rancher Desktop\resources\resources\win32\bin'),
        (Join-SafePath $env:USERPROFILE '.docker\cli-plugins')
    )
    foreach ($dir in $extraDirs) {
        & $addDir $dir
    }

    $env:PATH = ($merged -join ';')
}

function Get-WindowsArch {
    $raw = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
    if ($raw -and $raw.ToUpperInvariant().Contains('ARM64')) {
        return [pscustomobject]@{
            HostArch    = 'arm64'
            ComposeArch = 'aarch64'
        }
    }
    return [pscustomobject]@{
        HostArch    = 'amd64'
        ComposeArch = 'x86_64'
    }
}

function Test-VersionGte {
    param(
        [string]$Actual,
        [string]$Required
    )
    if ([string]::IsNullOrWhiteSpace($Actual) -or [string]::IsNullOrWhiteSpace($Required)) {
        return $false
    }
    $aMatch = [regex]::Match($Actual, '(\d+)\.(\d+)(?:\.(\d+))?')
    $rMatch = [regex]::Match($Required, '(\d+)\.(\d+)(?:\.(\d+))?')
    if (-not $aMatch.Success -or -not $rMatch.Success) {
        return $false
    }
    $aMaj = [int]$aMatch.Groups[1].Value
    $aMin = [int]$aMatch.Groups[2].Value
    $aPat = if ($aMatch.Groups[3].Success) { [int]$aMatch.Groups[3].Value } else { 0 }

    $rMaj = [int]$rMatch.Groups[1].Value
    $rMin = [int]$rMatch.Groups[2].Value
    $rPat = if ($rMatch.Groups[3].Success) { [int]$rMatch.Groups[3].Value } else { 0 }

    if ($aMaj -ne $rMaj) { return ($aMaj -gt $rMaj) }
    if ($aMin -ne $rMin) { return ($aMin -gt $rMin) }
    return ($aPat -ge $rPat)
}

function Find-Executable {
    param([string]$Name)
    $cmd = Get-Command -Name $Name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd) { return $cmd.Source }
    return $null
}

function Find-ScoopCommand {
    $cmd = Get-Command -Name 'scoop' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd) { return $cmd.Source }
    foreach ($candidate in @(
        (Join-SafePath $env:USERPROFILE 'scoop\shims\scoop.cmd'),
        (Join-SafePath $env:USERPROFILE 'scoop\shims\scoop.ps1'),
        (Join-SafePath $env:ProgramData 'scoop\shims\scoop.cmd')
    )) {
        if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            return $candidate
        }
    }
    return $null
}

function Invoke-Scoop {
    param([string[]]$Arguments)
    $scoopBin = Find-ScoopCommand
    if (-not $scoopBin) { return 1 }
    return (Invoke-NativeStream -FilePath $scoopBin -Arguments $Arguments)
}

function Ensure-Scoop {
    Refresh-HostPath
    if (Find-ScoopCommand) {
        return $true
    }

    Write-AccWarn 'Windows 未检测到 Scoop，正在自动下载并安装 Scoop...'
    try {
        Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser -Force -ErrorAction SilentlyContinue
    } catch {}

    $isAdmin = $false
    try {
        $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
        $principal = New-Object Security.Principal.WindowsPrincipal($identity)
        $isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    } catch {}

    $installScript = $null
    foreach ($url in @(
        'https://get.scoop.sh',
        'https://raw.githubusercontent.com/ScoopInstaller/Install/master/install.ps1'
    )) {
        try {
            Write-AccInfo ("正在获取 Scoop 安装脚本：" + $url)
            $installScript = Invoke-RestMethod -Uri $url -TimeoutSec 60
            if (-not [string]::IsNullOrWhiteSpace($installScript)) {
                break
            }
        } catch {
            Write-AccWarn ("从 " + $url + " 下载失败：" + $_.Exception.Message)
        }
    }

    if (-not [string]::IsNullOrWhiteSpace($installScript)) {
        try {
            if ($isAdmin) {
                & ([scriptblock]::Create($installScript)) -RunAsAdmin
            } else {
                Invoke-Expression $installScript
            }
        } catch {
            Write-AccWarn ("Scoop 安装过程出现异常：" + $_.Exception.Message)
        }
    }

    Refresh-HostPath
    if (Find-ScoopCommand) {
        Write-AccOk 'scoop: 已自动安装'
        return $true
    }

    Write-AccWarn 'Scoop 自动安装未完成，将尝试回退使用 winget 或官方安装包。'
    return $false
}

function Ensure-Curl {
    param([switch]$CheckOnly)
    Refresh-HostPath
    $curlBin = Find-Executable -Name 'curl.exe'
    if ($curlBin) {
        $verRes = Invoke-NativeCapture -FilePath $curlBin -Arguments @('--version')
        $firstLine = if ($verRes.Lines.Count -gt 0) {
            ((($verRes.Lines[0] -split '\s+') | Select-Object -First 2) -join ' ')
        } else {
            'curl.exe'
        }
        Write-AccOk ("curl: " + $firstLine)
        return $true
    }

    if ($CheckOnly -or -not $script:AutoInstall) {
        Write-AccErr 'curl: 未安装'
        $script:MissingDeps.Add('curl')
        return $false
    }

    Write-AccWarn '未检测到 curl.exe，正在优先通过 Scoop 自动安装...'
    if (Ensure-Scoop) {
        [void](Invoke-Scoop -Arguments @('install', 'curl'))
    }

    Refresh-HostPath
    if (-not (Find-Executable -Name 'curl.exe')) {
        $wingetBin = Find-Executable -Name 'winget.exe'
        if ($wingetBin) {
            Write-AccInfo 'Scoop 安装 curl 未完成，回退通过 winget 安装...'
            [void](Invoke-NativeStream -FilePath $wingetBin -Arguments @(
                'install', '--id', 'cURL.cURL', '-e',
                '--accept-source-agreements', '--accept-package-agreements'
            ))
        }
    }

    Refresh-HostPath
    if (Find-Executable -Name 'curl.exe') {
        Write-AccOk 'curl: 已自动补齐'
        return $true
    }

    Write-AccErr 'curl 自动安装失败，请手动运行 scoop install curl 或安装 curl 后重试。'
    return $false
}

function Ensure-Git {
    param([switch]$CheckOnly)
    Refresh-HostPath
    $gitBin = Find-Executable -Name 'git.exe'
    if ($gitBin) {
        $verRes = Invoke-NativeCapture -FilePath $gitBin -Arguments @('--version')
        if ($verRes.ExitCode -eq 0) {
            $gitVer = if ($verRes.Lines.Count -gt 0) { $verRes.Lines[0] } else { 'git' }
            Write-AccOk ("git: " + $gitVer)
            return $true
        }
    }

    if ($CheckOnly -or -not $script:AutoInstall) {
        Write-AccErr 'git: 未安装'
        $script:MissingDeps.Add('git')
        return $false
    }

    Write-AccWarn '未检测到 git，正在优先通过 Scoop 自动安装...'
    if (Ensure-Scoop) {
        [void](Invoke-Scoop -Arguments @('install', 'git'))
    }

    Refresh-HostPath
    if (-not (Find-Executable -Name 'git.exe')) {
        $wingetBin = Find-Executable -Name 'winget.exe'
        if ($wingetBin) {
            Write-AccInfo 'Scoop 安装 git 未完成，回退通过 winget 安装 Git...'
            [void](Invoke-NativeStream -FilePath $wingetBin -Arguments @(
                'install', '--id', 'Git.Git', '-e',
                '--accept-source-agreements', '--accept-package-agreements'
            ))
        }
    }

    Refresh-HostPath
    $gitBin = Find-Executable -Name 'git.exe'
    if ($gitBin) {
        $verRes = Invoke-NativeCapture -FilePath $gitBin -Arguments @('--version')
        if ($verRes.ExitCode -eq 0) {
            $gitVer = if ($verRes.Lines.Count -gt 0) { $verRes.Lines[0] } else { 'git' }
            Write-AccOk ("git: " + $gitVer + '（已自动补齐）')
            return $true
        }
    }

    Write-AccErr 'git 自动安装未完成，请手动安装 Git（https://git-scm.com/downloads）后重试。'
    return $false
}

function Find-DockerDesktopApp {
    $candidates = @(
        (Join-SafePath $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'),
        (Join-SafePath $env:LOCALAPPDATA 'Programs\Rancher Desktop\Rancher Desktop.exe'),
        (Join-SafePath $env:ProgramFiles 'Rancher Desktop\Rancher Desktop.exe'),
        (Join-SafePath $env:USERPROFILE 'scoop\apps\rancher-desktop\current\Rancher Desktop.exe')
    )
    foreach ($path in $candidates) {
        if ($path -and (Test-Path -LiteralPath $path -PathType Leaf)) {
            return $path
        }
    }
    $rancherCli = Find-Executable -Name 'rancher-desktop.exe'
    if ($rancherCli) { return $rancherCli }
    return $null
}

function Install-DockerDesktopEngine {
    if (Find-DockerDesktopApp) {
        return $true
    }

    if (Ensure-Scoop) {
        Write-AccInfo '尝试优先通过 Scoop 安装 Rancher Desktop 提供 Docker Engine...'
        [void](Invoke-Scoop -Arguments @('bucket', 'add', 'extras'))
        $rdCode = Invoke-Scoop -Arguments @('install', 'rancher-desktop')
        Refresh-HostPath
        if ($rdCode -eq 0 -and (Find-DockerDesktopApp)) {
            return $true
        }
    }

    $wingetBin = Find-Executable -Name 'winget.exe'
    if ($wingetBin) {
        Write-AccInfo '回退通过 winget 安装 Docker Desktop...'
        [void](Invoke-NativeStream -FilePath $wingetBin -Arguments @(
            'install', '--id', 'Docker.DockerDesktop', '-e',
            '--accept-source-agreements', '--accept-package-agreements'
        ))
        Refresh-HostPath
        if (Find-DockerDesktopApp) {
            return $true
        }
    }

    return $false
}

function Sync-ScoopComposePlugin {
    $composeExe = Find-Executable -Name 'docker-compose.exe'
    if (-not $composeExe) {
        $shimCandidate = Join-SafePath $env:USERPROFILE 'scoop\shims\docker-compose.exe'
        if ($shimCandidate -and (Test-Path -LiteralPath $shimCandidate -PathType Leaf)) {
            $composeExe = $shimCandidate
        }
    }
    if (-not $composeExe) { return }

    $pluginDir = Join-SafePath $env:USERPROFILE '.docker\cli-plugins'
    if (-not $pluginDir) { return }
    $pluginTarget = Join-Path $pluginDir 'docker-compose.exe'
    if (-not (Test-Path -LiteralPath $pluginDir)) {
        New-Item -ItemType Directory -Path $pluginDir -Force | Out-Null
    }
    try {
        if ($composeExe -ne $pluginTarget) {
            Copy-Item -LiteralPath $composeExe -Destination $pluginTarget -Force
        }
    } catch {
        Write-AccWarn ("同步 docker-compose.exe 到 CLI 插件目录失败：" + $_.Exception.Message)
    }
}

function Ensure-Docker {
    param([switch]$CheckOnly)
    Refresh-HostPath
    $dockerBin = Find-Executable -Name 'docker.exe'
    if ($dockerBin) {
        $verRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('--version')
        $verLine = if ($verRes.Lines.Count -gt 0) { $verRes.Lines[0] } else { 'docker.exe' }
        Write-AccOk ("docker: " + $verLine)
        return $true
    }

    if ($CheckOnly -or -not $script:AutoInstall) {
        Write-AccErr 'docker: 未安装'
        $script:MissingDeps.Add('docker')
        return $false
    }

    Write-AccWarn '未检测到 Docker，正在优先通过 Scoop 自动下载并安装...'
    if (Ensure-Scoop) {
        [void](Invoke-Scoop -Arguments @('install', 'docker', 'docker-compose'))
        Refresh-HostPath
        Sync-ScoopComposePlugin
        if (-not (Find-DockerDesktopApp)) {
            [void](Install-DockerDesktopEngine)
        }
    }

    Refresh-HostPath
    if (-not (Find-Executable -Name 'docker.exe')) {
        $wingetBin = Find-Executable -Name 'winget.exe'
        if ($wingetBin) {
            Write-AccInfo 'Scoop 未能装出 docker.exe，回退通过 winget 安装 Docker Desktop...'
            [void](Invoke-NativeStream -FilePath $wingetBin -Arguments @(
                'install', '--id', 'Docker.DockerDesktop', '-e',
                '--accept-source-agreements', '--accept-package-agreements'
            ))
        }
    }

    Refresh-HostPath
    $dockerBin = Find-Executable -Name 'docker.exe'
    if ($dockerBin) {
        $verRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('--version')
        $verLine = if ($verRes.Lines.Count -gt 0) { $verRes.Lines[0] } else { 'docker.exe' }
        Write-AccOk ("docker: " + $verLine + '（已自动补齐）')
        return $true
    }

    Write-AccErr 'Docker 自动安装未完成。请手动通过 Scoop（scoop install docker docker-compose rancher-desktop）或访问 https://www.docker.com/products/docker-desktop/ 安装后重试。'
    return $false
}

function Ensure-DockerRunning {
    param([switch]$CheckOnly)
    $dockerBin = Find-Executable -Name 'docker.exe'
    if (-not $dockerBin) { return $false }

    $infoRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('info')
    if ($infoRes.ExitCode -eq 0) {
        Write-AccOk 'Docker Engine: 运行正常'
        return $true
    }

    if ($CheckOnly -or -not $script:AutoInstall) {
        Write-AccErr 'Docker Engine: 未启动或无法连接'
        $script:MissingDeps.Add('docker-engine')
        return $false
    }

    Write-AccWarn 'Docker Engine 未运行，正在尝试自动启动容器引擎...'
    $desktopApp = Find-DockerDesktopApp
    if (-not $desktopApp) {
        Write-AccInfo '未发现已安装的桌面容器引擎，正在尝试自动补齐...'
        [void](Install-DockerDesktopEngine)
        $desktopApp = Find-DockerDesktopApp
    }

    if ($desktopApp) {
        Write-AccInfo ("正在启动容器引擎：" + $desktopApp + '（首次打开若弹出许可协议，请点击 Accept）')
        try {
            Start-Process -FilePath $desktopApp
        } catch {
            Write-AccWarn ("启动容器引擎失败：" + $_.Exception.Message)
        }
    } else {
        Write-AccWarn '未找到 Docker Desktop 或 Rancher Desktop 可执行文件。'
    }

    $waited = 0
    $interval = 3
    while ($waited -lt $script:DockerWaitSeconds) {
        $probe = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('info')
        if ($probe.ExitCode -eq 0) {
            Write-AccOk 'Docker Engine: 已启动并就绪'
            return $true
        }
        if ($waited -eq 0 -or ($waited % 15) -eq 0) {
            Write-AccInfo ("等待 Docker Engine 就绪中...（" + $waited + "s / " + $script:DockerWaitSeconds + "s）")
        }
        Start-Sleep -Seconds $interval
        $waited += $interval
    }

    Write-AccErr ("等待 " + $script:DockerWaitSeconds + " 秒后仍无法连接 Docker Engine。")
    Write-AccErr '请确认 Docker Desktop / Rancher Desktop 已完成启动（如首次启用 WSL2 可能需要先执行 wsl --install 并重启电脑），再重新运行 start.bat。'
    return $false
}

function Get-ComposeVersion {
    $dockerBin = Find-Executable -Name 'docker.exe'
    if (-not $dockerBin) { return $null }

    foreach ($argsList in @(@('compose', 'version', '--short'), @('compose', 'version'))) {
        $res = Invoke-NativeCapture -FilePath $dockerBin -Arguments $argsList
        if ($res.ExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace($res.Output)) {
            $m = [regex]::Match($res.Output, '(\d+\.\d+(?:\.\d+)?)')
            if ($m.Success) {
                return $m.Groups[1].Value
            }
        }
    }
    return $null
}

function Install-ComposePluginBinary {
    $arch = Get-WindowsArch
    $url = "https://github.com/docker/compose/releases/download/$($script:ComposeDownloadVersion)/docker-compose-windows-$($arch.ComposeArch).exe"
    $pluginDir = Join-SafePath $env:USERPROFILE '.docker\cli-plugins'
    if (-not $pluginDir) {
        Write-AccErr '无法确定用户目录（USERPROFILE），无法安装 Docker Compose 插件。'
        return $false
    }
    $targetBin = Join-Path $pluginDir 'docker-compose.exe'
    $tmpBin = Join-Path ([System.IO.Path]::GetTempPath()) ("accops-docker-compose-" + [guid]::NewGuid().ToString('N') + '.exe')

    if (-not (Test-Path -LiteralPath $pluginDir)) {
        New-Item -ItemType Directory -Path $pluginDir -Force | Out-Null
    }

    Write-AccInfo ("正在下载 Docker Compose " + $script:ComposeDownloadVersion + " (windows-" + $arch.ComposeArch + ")...")
    try {
        Invoke-WebRequest -Uri $url -OutFile $tmpBin -UseBasicParsing -TimeoutSec 180
        Move-Item -LiteralPath $tmpBin -Destination $targetBin -Force
        return $true
    } catch {
        if (Test-Path -LiteralPath $tmpBin) {
            Remove-Item -LiteralPath $tmpBin -Force -ErrorAction SilentlyContinue
        }
        Write-AccErr ("下载 Docker Compose 插件失败：" + $url)
        Write-AccErr ("错误详情：" + $_.Exception.Message)
        return $false
    }
}

function Ensure-DockerCompose {
    param([switch]$CheckOnly)
    $ver = Get-ComposeVersion
    if ($ver -and (Test-VersionGte -Actual $ver -Required $script:MinComposeVersion)) {
        Write-AccOk ("docker compose: v" + $ver + " (>= " + $script:MinComposeVersion + ")")
        return $true
    }

    if ($CheckOnly -or -not $script:AutoInstall) {
        if ($ver) {
            Write-AccErr ("docker compose: 当前版本 v" + $ver + " 过低，需 >= " + $script:MinComposeVersion)
        } else {
            Write-AccErr 'docker compose: 未安装 v2 插件'
        }
        $script:MissingDeps.Add("docker-compose>=$($script:MinComposeVersion)")
        return $false
    }

    if ($ver) {
        Write-AccWarn ("Docker Compose 当前版本 v" + $ver + " 低于最低要求 " + $script:MinComposeVersion + "，正在自动升级...")
    } else {
        Write-AccWarn '未检测到 Docker Compose v2 插件，正在优先通过 Scoop 自动补齐...'
    }

    if (Ensure-Scoop) {
        if ($ver) {
            [void](Invoke-Scoop -Arguments @('update', 'docker-compose'))
        }
        [void](Invoke-Scoop -Arguments @('install', 'docker-compose'))
        Refresh-HostPath
        Sync-ScoopComposePlugin
        $ver = Get-ComposeVersion
        if ($ver -and (Test-VersionGte -Actual $ver -Required $script:MinComposeVersion)) {
            Write-AccOk ("docker compose: v" + $ver + '（已通过 Scoop 补齐）')
            return $true
        }
    }

    if (-not (Install-ComposePluginBinary)) {
        return $false
    }

    $ver = Get-ComposeVersion
    if ($ver -and (Test-VersionGte -Actual $ver -Required $script:MinComposeVersion)) {
        Write-AccOk ("docker compose: v" + $ver + '（已自动补齐）')
        return $true
    }

    Write-AccErr ("Docker Compose v2 自动补齐后仍未满足 >= " + $script:MinComposeVersion + "，请手动检查安装。")
    return $false
}

function Check-DiskSpace {
    try {
        $rootPath = [System.IO.Path]::GetPathRoot((Get-Location).Path)
        if ($rootPath) {
            $drive = New-Object System.IO.DriveInfo($rootPath)
            $availGb = [math]::Floor($drive.AvailableFreeSpace / 1GB)
            if ($availGb -lt 5) {
                Write-AccWarn ("可用磁盘空间偏低：" + $availGb + " GB（建议至少预留 5 GB 用于构建镜像与浏览器运行）")
            } else {
                Write-AccOk ("可用磁盘空间: " + $availGb + " GB")
            }
        }
    } catch {}
}

function Ensure-HostEnv {
    param([switch]$CheckOnly)

    $script:MissingDeps.Clear()
    Refresh-HostPath
    $arch = Get-WindowsArch

    Write-Host '[AccOps] 正在检测 Windows 宿主机运行环境...'
    Write-AccOk ("操作系统: Windows (" + $arch.HostArch + ")")
    if (Find-ScoopCommand) {
        Write-AccOk '包管理器: scoop'
    } else {
        Write-AccInfo '包管理器: 未安装 Scoop（缺少依赖时将自动安装 scoop）'
    }

    $failed = $false
    if (-not (Ensure-Curl -CheckOnly:$CheckOnly)) { $failed = $true }
    if (-not (Ensure-Git -CheckOnly:$CheckOnly)) { $failed = $true }
    if (Ensure-Docker -CheckOnly:$CheckOnly) {
        if (-not (Ensure-DockerRunning -CheckOnly:$CheckOnly)) { $failed = $true }
        if (-not (Ensure-DockerCompose -CheckOnly:$CheckOnly)) { $failed = $true }
    } else {
        $failed = $true
    }
    Check-DiskSpace

    if ($failed) {
        if ($CheckOnly -and $script:MissingDeps.Count -gt 0) {
            Write-AccErr ("检测到缺失或未就绪依赖：" + ($script:MissingDeps -join ' ') + "；可直接运行 start.bat 自动补齐。")
        }
        return $false
    }

    Write-Host '[AccOps] 宿主机依赖自检全部通过！'
    return $true
}

# 仅当脚本被直接执行（而非通过 `.` 点源引入）时自动运行
if ($MyInvocation.InvocationName -ne '.') {
    $isCheckOnly = [bool]$EnvCheckOnly
    if ($EnvExtraArgs) {
        foreach ($arg in $EnvExtraArgs) {
            if ($arg -eq '--check-only' -or $arg -eq '-check-only') {
                $isCheckOnly = $true
            }
        }
    }
    $ok = Ensure-HostEnv -CheckOnly:$isCheckOnly
    if ($ok) { exit 0 } else { exit 1 }
}
