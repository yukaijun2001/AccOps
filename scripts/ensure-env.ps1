# AccOps Windows 宿主机运行环境自检与依赖自动补齐脚本（纯命令行方案，不安装桌面端 Docker；兼容 PowerShell 5.1 与 7）
# 策略：
#   1. 宿主机 CLI（curl / git / docker / docker-compose）优先通过 Scoop 安装，无 Scoop 则先自动安装 Scoop；
#   2. 容器引擎使用 WSL2 无头 Linux 发行版内的原生 dockerd（仅监听 127.0.0.1:2375），通过 docker context 直连。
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
$script:BuildxDownloadVersion = if ($env:ACCOPS_BUILDX_VERSION) { $env:ACCOPS_BUILDX_VERSION } else { 'v0.21.3' }
$script:DnsServers = @('223.5.5.5', '8.8.8.8', '1.1.1.1')
$script:DockerWaitSeconds = 180
if ($env:ACCOPS_DOCKER_WAIT_SECONDS) {
    $parsedWait = 0
    if ([int]::TryParse($env:ACCOPS_DOCKER_WAIT_SECONDS, [ref]$parsedWait) -and $parsedWait -gt 0) {
        $script:DockerWaitSeconds = $parsedWait
    }
}
$script:AutoInstall = ($env:ACCOPS_AUTO_INSTALL -ne '0')
$script:WslDockerHost = if ($env:ACCOPS_WSL_DOCKER_HOST) { $env:ACCOPS_WSL_DOCKER_HOST } else { 'tcp://127.0.0.1:2375' }
$script:WslContextName = 'accops-wsl'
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
        (Join-SafePath $env:ProgramFiles 'Git\cmd'),
        (Join-SafePath $env:ProgramFiles 'Git\mingw64\bin'),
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

function Sync-ScoopBuildxPlugin {
    $buildxExe = Find-Executable -Name 'docker-buildx.exe'
    if (-not $buildxExe) {
        $shimCandidate = Join-SafePath $env:USERPROFILE 'scoop\shims\docker-buildx.exe'
        if ($shimCandidate -and (Test-Path -LiteralPath $shimCandidate -PathType Leaf)) {
            $buildxExe = $shimCandidate
        }
    }
    if (-not $buildxExe) { return }

    $pluginDir = Join-SafePath $env:USERPROFILE '.docker\cli-plugins'
    if (-not $pluginDir) { return }
    $pluginTarget = Join-Path $pluginDir 'docker-buildx.exe'
    if (-not (Test-Path -LiteralPath $pluginDir)) {
        New-Item -ItemType Directory -Path $pluginDir -Force | Out-Null
    }
    try {
        if ($buildxExe -ne $pluginTarget) {
            Copy-Item -LiteralPath $buildxExe -Destination $pluginTarget -Force
        }
    } catch {
        Write-AccWarn ("同步 docker-buildx.exe 到 CLI 插件目录失败：" + $_.Exception.Message)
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

    Write-AccWarn '未检测到 Docker CLI，正在优先通过 Scoop 自动安装纯命令行版本（不安装桌面端）...'
    if (Ensure-Scoop) {
        [void](Invoke-Scoop -Arguments @('install', 'docker', 'docker-compose'))
        [void](Invoke-Scoop -Arguments @('install', 'docker-buildx'))
        Refresh-HostPath
        Sync-ScoopComposePlugin
        Sync-ScoopBuildxPlugin
    }

    Refresh-HostPath
    $dockerBin = Find-Executable -Name 'docker.exe'
    if ($dockerBin) {
        $verRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('--version')
        $verLine = if ($verRes.Lines.Count -gt 0) { $verRes.Lines[0] } else { 'docker.exe' }
        Write-AccOk ("docker: " + $verLine + '（已自动补齐）')
        return $true
    }

    Write-AccErr 'Docker CLI 自动安装未完成，请手动执行 scoop install docker docker-compose 后重试。'
    return $false
}

function Invoke-WslCapture {
    param(
        [Parameter(Mandatory = $true)]
        [string]$WslBin,
        [string[]]$Arguments = @()
    )
    $oldUtf8 = $env:WSL_UTF8
    $env:WSL_UTF8 = '1'
    try {
        $res = Invoke-NativeCapture -FilePath $WslBin -Arguments $Arguments
        $cleanLines = @($res.Lines | ForEach-Object { ($_ -replace "`0", '').Trim() } | Where-Object { $_ -ne '' })
        return [pscustomobject]@{
            ExitCode = $res.ExitCode
            Output   = ($cleanLines -join "`n").Trim()
            Lines    = $cleanLines
        }
    } finally {
        if ($null -eq $oldUtf8) {
            Remove-Item Env:WSL_UTF8 -ErrorAction SilentlyContinue
        } else {
            $env:WSL_UTF8 = $oldUtf8
        }
    }
}

function Get-WslLinuxDistro {
    param([string]$WslBin)
    $listRes = Invoke-WslCapture -WslBin $WslBin -Arguments @('--list', '--quiet')
    if ($listRes.ExitCode -ne 0 -or $listRes.Lines.Count -eq 0) {
        return $null
    }
    $validDistros = New-Object System.Collections.Generic.List[string]
    foreach ($name in $listRes.Lines) {
        $lower = $name.ToLowerInvariant()
        if ($lower.StartsWith('docker-desktop') -or $lower.StartsWith('rancher-desktop') -or $lower.StartsWith('podman-machine')) {
            continue
        }
        $validDistros.Add($name)
    }
    if ($validDistros.Count -eq 0) { return $null }
    foreach ($name in $validDistros) {
        if ($name -match '^Ubuntu') {
            return $name
        }
    }
    return $validDistros[0]
}

function Ensure-WslLinuxDistro {
    param([string]$WslBin)
    $distro = Get-WslLinuxDistro -WslBin $WslBin
    if ($distro) { return $distro }

    Write-AccWarn '未检测到可用的 WSL2 Linux 发行版，正在自动安装无头 Ubuntu（不安装任何桌面端软件）...'
    [void](Invoke-NativeStream -FilePath $WslBin -Arguments @('--install', '-d', 'Ubuntu', '--no-launch'))
    $distro = Get-WslLinuxDistro -WslBin $WslBin
    if ($distro) { return $distro }

    Write-AccWarn 'WSL2 首次启用虚拟化组件通常需要重启一次 Windows。请重启电脑后再次运行 start.bat，脚本将自动继续完成部署。'
    return $null
}

function Use-WslDockerContext {
    param([string]$DockerBin)
    $inspectRes = Invoke-NativeCapture -FilePath $DockerBin -Arguments @('context', 'inspect', $script:WslContextName)
    if ($inspectRes.ExitCode -eq 0) {
        [void](Invoke-NativeCapture -FilePath $DockerBin -Arguments @(
            'context', 'update', $script:WslContextName,
            '--docker', ("host=" + $script:WslDockerHost)
        ))
    } else {
        [void](Invoke-NativeCapture -FilePath $DockerBin -Arguments @(
            'context', 'create', $script:WslContextName,
            '--description', 'AccOps headless WSL2 dockerd',
            '--docker', ("host=" + $script:WslDockerHost)
        ))
    }
    [void](Invoke-NativeCapture -FilePath $DockerBin -Arguments @('context', 'use', $script:WslContextName))
}

function Start-HeadlessWslDockerEngine {
    param([string]$DockerBin)
    $wslBin = Find-Executable -Name 'wsl.exe'
    if (-not $wslBin) {
        $sysWsl = Join-SafePath $env:SystemRoot 'System32\wsl.exe'
        if ($sysWsl -and (Test-Path -LiteralPath $sysWsl -PathType Leaf)) {
            $wslBin = $sysWsl
        }
    }
    if (-not $wslBin) {
        Write-AccErr '当前系统未检测到 wsl.exe，无法运行纯命令行 Linux 容器引擎。请在管理员终端执行 wsl --install 并重启电脑后重试。'
        return $false
    }

    $distro = Ensure-WslLinuxDistro -WslBin $wslBin
    if (-not $distro) { return $false }

    Write-AccInfo ("使用无头 WSL2 发行版 [" + $distro + "] 运行原生 dockerd...")

    # 0. 先修复 WSL 内可能存在的悬空 /etc/resolv.conf 软链（如 stub-resolv.conf），防止后续 apt/curl/dockerd 查 [::1]:53 报 connection refused
    $dnsListSpace = ($script:DnsServers -join ' ')
    $dnsJsonArray = (($script:DnsServers | ForEach-Object { '"' + $_ + '"' }) -join ', ')
    $fixDnsCmd = "if [ ! -f /etc/resolv.conf ] || ! grep -qE '^[[:space:]]*nameserver[[:space:]]+' /etc/resolv.conf 2>/dev/null || ! getent ahosts registry-1.docker.io >/dev/null 2>&1; then rm -f /etc/resolv.conf && printf 'nameserver %s\n' " + $dnsListSpace + " > /etc/resolv.conf; fi"
    [void](Invoke-WslCapture -WslBin $wslBin -Arguments @('-d', $distro, '-u', 'root', '--', 'sh', '-c', $fixDnsCmd))

    # 1. 在 WSL 内检查并按需自动安装原生 dockerd（纯命令行）
    $checkDaemon = Invoke-WslCapture -WslBin $wslBin -Arguments @('-d', $distro, '-u', 'root', '--', 'sh', '-c', 'command -v dockerd')
    if ($checkDaemon.ExitCode -ne 0) {
        Write-AccWarn ("WSL [" + $distro + "] 内未安装 dockerd，正在通过纯命令行自动安装 Docker Engine...")
        $installCmd = 'set -e; if ! command -v curl >/dev/null 2>&1; then apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq curl ca-certificates; fi; (curl -fsSL https://get.docker.com | sh) || (curl -fsSL https://get.docker.com | sh -s -- --mirror Aliyun) || (apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq docker.io)'
        $instCode = Invoke-NativeStream -FilePath $wslBin -Arguments @('-d', $distro, '-u', 'root', '--', 'sh', '-c', $installCmd)
        if ($instCode -ne 0) {
            Write-AccErr ("在 WSL [" + $distro + "] 内自动安装 dockerd 失败，请检查网络后重试。")
            return $false
        }
    }

    # 2. 在 WSL 内写入无空格路径的启动脚本，规避 Start-Process 引号转义问题并保持 WSL2 后台活跃
    $setupScript = @'
cat <<'EOF' > /usr/local/bin/accops-dockerd.sh
#!/bin/sh
set -e
mkdir -p /var/log /var/run /etc/docker
if [ ! -f /etc/resolv.conf ] || ! grep -qE '^[[:space:]]*nameserver[[:space:]]+' /etc/resolv.conf 2>/dev/null; then
  rm -f /etc/resolv.conf
  printf 'nameserver %s\n' __DNS_LIST_SPACE__ > /etc/resolv.conf
fi
if [ ! -s /etc/docker/daemon.json ]; then
  printf '{"dns":[__DNS_JSON_ARRAY__]}\n' > /etc/docker/daemon.json
fi
rm -f /var/run/docker.pid
exec dockerd -H unix:///var/run/docker.sock -H __WSL_DOCKER_HOST__ >> /var/log/accops-dockerd.log 2>&1
EOF
chmod +x /usr/local/bin/accops-dockerd.sh
'@
    $setupScriptLf = $setupScript.Replace("`r`n", "`n").Replace('__WSL_DOCKER_HOST__', $script:WslDockerHost).Replace('__DNS_LIST_SPACE__', $dnsListSpace).Replace('__DNS_JSON_ARRAY__', $dnsJsonArray)
    $setupRes = Invoke-WslCapture -WslBin $wslBin -Arguments @('-d', $distro, '-u', 'root', '--', 'sh', '-c', $setupScriptLf)
    if ($setupRes.ExitCode -ne 0) {
        Write-AccErr ("写入 WSL dockerd 启动脚本失败：" + $setupRes.Output)
        return $false
    }

    # 3. 绑定宿主机 Docker Context 指向 127.0.0.1:2375
    Use-WslDockerContext -DockerBin $DockerBin

    # 4. 如果 127.0.0.1:2375 尚未就绪，则停掉旧的未开放本地端口的 dockerd 并后台无窗拉起
    $preProbe = Invoke-NativeCapture -FilePath $DockerBin -Arguments @('-H', $script:WslDockerHost, 'info')
    if ($preProbe.ExitCode -ne 0) {
        [void](Invoke-WslCapture -WslBin $wslBin -Arguments @(
            '-d', $distro, '-u', 'root', '--', 'sh', '-c',
            'systemctl stop docker docker.socket 2>/dev/null || service docker stop 2>/dev/null || pkill -x dockerd 2>/dev/null || true'
        ))
        Write-AccInfo ("正在后台启动纯命令行 dockerd（监听 " + $script:WslDockerHost + "，无弹窗无桌面端）...")
        try {
            Start-Process -FilePath $wslBin -WindowStyle Hidden -ArgumentList @(
                '-d', $distro, '-u', 'root', '--', '/usr/local/bin/accops-dockerd.sh'
            )
        } catch {
            Write-AccWarn ("启动 WSL dockerd 失败：" + $_.Exception.Message)
            return $false
        }
    }

    return $true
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

    # 若无头 WSL dockerd 已在 127.0.0.1:2375 运行，直接切换上下文即可
    $wslProbe = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('-H', $script:WslDockerHost, 'info')
    if ($wslProbe.ExitCode -eq 0) {
        Use-WslDockerContext -DockerBin $dockerBin
        Write-AccOk ("Docker Engine: 运行正常（已连接纯命令行 WSL2 dockerd: " + $script:WslDockerHost + "）")
        return $true
    }

    if ($CheckOnly -or -not $script:AutoInstall) {
        Write-AccErr 'Docker Engine: 未启动或无法连接'
        $script:MissingDeps.Add('docker-engine')
        return $false
    }

    Write-AccWarn 'Docker Engine 未运行，正在通过无头 WSL2 自动启动纯命令行 dockerd...'
    if (-not (Start-HeadlessWslDockerEngine -DockerBin $dockerBin)) {
        return $false
    }

    $waited = 0
    $interval = 3
    while ($waited -lt $script:DockerWaitSeconds) {
        $probe = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('info')
        if ($probe.ExitCode -eq 0) {
            Write-AccOk ("Docker Engine: 纯命令行 WSL2 dockerd 已启动并就绪（" + $script:WslDockerHost + "）")
            return $true
        }
        if ($waited -eq 0 -or ($waited % 15) -eq 0) {
            Write-AccInfo ("等待 Docker Engine 就绪中...（" + $waited + "s / " + $script:DockerWaitSeconds + "s）")
        }
        Start-Sleep -Seconds $interval
        $waited += $interval
    }

    Write-AccErr ("等待 " + $script:DockerWaitSeconds + " 秒后仍无法连接 Docker Engine。")
    Write-AccErr '请检查 WSL2 内的 /var/log/accops-dockerd.log（可执行 wsl -u root -- tail -n 50 /var/log/accops-dockerd.log）后重新运行 start.bat。'
    return $false
}

function Ensure-WslDockerDns {
    param([switch]$CheckOnly)
    $dockerBin = Find-Executable -Name 'docker.exe'
    if (-not $dockerBin) { return $true }

    $ctxRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('context', 'show')
    if ($ctxRes.ExitCode -ne 0 -or $ctxRes.Output -ne $script:WslContextName) {
        return $true
    }

    $wslBin = Find-Executable -Name 'wsl.exe'
    if (-not $wslBin) {
        $sysWsl = Join-SafePath $env:SystemRoot 'System32\wsl.exe'
        if ($sysWsl -and (Test-Path -LiteralPath $sysWsl -PathType Leaf)) { $wslBin = $sysWsl }
    }
    if (-not $wslBin) { return $true }

    $distro = Get-WslLinuxDistro -WslBin $wslBin
    if (-not $distro) { return $true }

    $probeCmd = "test -f /etc/resolv.conf && grep -qE '^[[:space:]]*nameserver[[:space:]]+' /etc/resolv.conf && getent ahosts registry-1.docker.io >/dev/null 2>&1"
    $probeRes = Invoke-WslCapture -WslBin $wslBin -Arguments @('-d', $distro, '-u', 'root', '--', 'sh', '-c', $probeCmd)
    if ($probeRes.ExitCode -eq 0) {
        Write-AccOk ("Docker DNS: WSL2 [" + $distro + "] 解析正常")
        return $true
    }

    if ($CheckOnly -or -not $script:AutoInstall) {
        Write-AccErr ("Docker DNS: WSL2 [" + $distro + "] /etc/resolv.conf 失效或无法解析 registry-1.docker.io")
        $script:MissingDeps.Add('wsl-dns')
        return $false
    }

    Write-AccWarn ("检测到 WSL2 [" + $distro + "] /etc/resolv.conf 失效，正在自动修复 DNS...")
    $dnsListSpace = ($script:DnsServers -join ' ')
    $repairCmd = "rm -f /etc/resolv.conf && printf 'nameserver %s\n' " + $dnsListSpace + " > /etc/resolv.conf"
    [void](Invoke-WslCapture -WslBin $wslBin -Arguments @('-d', $distro, '-u', 'root', '--', 'sh', '-c', $repairCmd))

    $psRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('ps', '-q')
    if ($psRes.ExitCode -eq 0 -and [string]::IsNullOrWhiteSpace($psRes.Output)) {
        Write-AccInfo '正在重启 WSL2 dockerd 使新 DNS 立即生效...'
        [void](Invoke-WslCapture -WslBin $wslBin -Arguments @('-d', $distro, '-u', 'root', '--', 'sh', '-c', 'pkill -x dockerd 2>/dev/null || true'))
        Start-Sleep -Seconds 2
        [void](Start-HeadlessWslDockerEngine -DockerBin $dockerBin)
        $waited = 0
        while ($waited -lt 30) {
            $infoProbe = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('info')
            if ($infoProbe.ExitCode -eq 0) { break }
            Start-Sleep -Seconds 2
            $waited += 2
        }
    }

    $recheck = Invoke-WslCapture -WslBin $wslBin -Arguments @('-d', $distro, '-u', 'root', '--', 'sh', '-c', 'getent ahosts registry-1.docker.io >/dev/null 2>&1')
    if ($recheck.ExitCode -eq 0) {
        Write-AccOk ("Docker DNS: 已自动修复（" + $dnsListSpace + "）")
    } else {
        Write-AccWarn ("已写入公网 DNS（" + $dnsListSpace + "），但仍无法直接解析 registry-1.docker.io，请检查宿主机网络或代理设置。")
    }
    return $true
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

function Install-BuildxPluginBinary {
    $arch = Get-WindowsArch
    $url = "https://github.com/docker/buildx/releases/download/$($script:BuildxDownloadVersion)/buildx-$($script:BuildxDownloadVersion).windows-$($arch.HostArch).exe"
    $pluginDir = Join-SafePath $env:USERPROFILE '.docker\cli-plugins'
    if (-not $pluginDir) {
        Write-AccErr '无法确定用户目录（USERPROFILE），无法安装 Docker Buildx 插件。'
        return $false
    }
    $targetBin = Join-Path $pluginDir 'docker-buildx.exe'
    $tmpBin = Join-Path ([System.IO.Path]::GetTempPath()) ("accops-docker-buildx-" + [guid]::NewGuid().ToString('N') + '.exe')

    if (-not (Test-Path -LiteralPath $pluginDir)) {
        New-Item -ItemType Directory -Path $pluginDir -Force | Out-Null
    }

    Write-AccInfo ("正在下载 Docker Buildx " + $script:BuildxDownloadVersion + " (windows-" + $arch.HostArch + ")...")
    try {
        Invoke-WebRequest -Uri $url -OutFile $tmpBin -UseBasicParsing -TimeoutSec 180
        Move-Item -LiteralPath $tmpBin -Destination $targetBin -Force
        return $true
    } catch {
        if (Test-Path -LiteralPath $tmpBin) {
            Remove-Item -LiteralPath $tmpBin -Force -ErrorAction SilentlyContinue
        }
        Write-AccErr ("下载 Docker Buildx 插件失败：" + $url)
        Write-AccErr ("错误详情：" + $_.Exception.Message)
        return $false
    }
}

function Ensure-DockerBuildx {
    param([switch]$CheckOnly)
    $dockerBin = Find-Executable -Name 'docker.exe'
    if (-not $dockerBin) { return $false }

    $verRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('buildx', 'version')
    if ($verRes.ExitCode -eq 0 -and $verRes.Lines.Count -gt 0) {
        Write-AccOk ("docker buildx: " + $verRes.Lines[0])
        return $true
    }

    Sync-ScoopBuildxPlugin
    $verRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('buildx', 'version')
    if ($verRes.ExitCode -eq 0 -and $verRes.Lines.Count -gt 0) {
        Write-AccOk ("docker buildx: " + $verRes.Lines[0] + '（已自动同步插件）')
        return $true
    }

    if ($CheckOnly -or -not $script:AutoInstall) {
        Write-AccErr 'docker buildx: 未安装插件'
        $script:MissingDeps.Add('docker-buildx')
        return $false
    }

    Write-AccWarn '未检测到 Docker Buildx 插件，正在优先通过 Scoop 自动补齐...'
    if (Ensure-Scoop) {
        [void](Invoke-Scoop -Arguments @('install', 'docker-buildx'))
        Refresh-HostPath
        Sync-ScoopBuildxPlugin
        $verRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('buildx', 'version')
        if ($verRes.ExitCode -eq 0 -and $verRes.Lines.Count -gt 0) {
            Write-AccOk ("docker buildx: " + $verRes.Lines[0] + '（已通过 Scoop 补齐）')
            return $true
        }
    }

    if (-not (Install-BuildxPluginBinary)) {
        return $false
    }

    $verRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('buildx', 'version')
    if ($verRes.ExitCode -eq 0 -and $verRes.Lines.Count -gt 0) {
        Write-AccOk ("docker buildx: " + $verRes.Lines[0] + '（已自动补齐）')
        return $true
    }

    Write-AccErr 'Docker Buildx 插件自动补齐失败，请手动下载 docker-buildx.exe 至 %USERPROFILE%\.docker\cli-plugins\ 后重试。'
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
        if (Ensure-DockerRunning -CheckOnly:$CheckOnly) {
            if (-not (Ensure-WslDockerDns -CheckOnly:$CheckOnly)) { $failed = $true }
        } else {
            $failed = $true
        }
        if (-not (Ensure-DockerCompose -CheckOnly:$CheckOnly)) { $failed = $true }
        if (-not (Ensure-DockerBuildx -CheckOnly:$CheckOnly)) { $failed = $true }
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
