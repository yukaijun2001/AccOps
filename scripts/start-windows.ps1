# AccOps Windows 启动脚本（由项目根目录下的 start.bat 调用）
# 只在纯命令行 Docker（Scoop CLI + WSL2 无头 dockerd）中构建和运行 AccOps，不安装桌面端 Docker，也不要求宿主机安装 Python 或 Node。
# 启动前会自动安全拉取仓库最新代码（本地干净且联网时）并执行 Windows 宿主机环境自检，缺失项自动补齐。

[CmdletBinding()]
param(
    [switch]$CheckOnly,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
} catch {}

$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $RepoRoot

$script:RunCheckOnly = [bool]$CheckOnly
if ($ExtraArgs) {
    foreach ($arg in $ExtraArgs) {
        if ($arg -eq '--check-only' -or $arg -eq '-check-only') {
            $script:RunCheckOnly = $true
        }
    }
}

function Invoke-AutoUpdateRepo {
    if ($env:ACCOPS_AUTO_UPDATE -eq '0') {
        Write-Host '  • 已禁用启动前自动拉取更新（ACCOPS_AUTO_UPDATE=0），使用本地代码启动。' -ForegroundColor Cyan
        return $false
    }
    if ($env:ACCOPS_AUTO_UPDATED -eq '1') {
        return $false
    }
    if (-not (Test-Path -LiteralPath (Join-Path $RepoRoot '.git'))) {
        return $false
    }

    $gitCmd = Get-Command -Name 'git.exe' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    $gitBin = if ($gitCmd) { $gitCmd.Source } else { $null }
    if (-not $gitBin) {
        foreach ($candidate in @(
            $(if ($env:USERPROFILE) { Join-Path $env:USERPROFILE 'scoop\shims\git.exe' } else { $null }),
            $(if ($env:ProgramFiles) { Join-Path $env:ProgramFiles 'Git\cmd\git.exe' } else { $null })
        )) {
            if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
                $gitBin = $candidate
                break
            }
        }
    }
    if (-not $gitBin) {
        return $false
    }

    $oldPref = $ErrorActionPreference
    $oldPrompt = $env:GIT_TERMINAL_PROMPT
    $ErrorActionPreference = 'Continue'
    $env:GIT_TERMINAL_PROMPT = '0'
    try {
        $global:LASTEXITCODE = 0
        $upstreamRaw = & $gitBin rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>&1
        if ($LASTEXITCODE -ne 0) { return $false }
        $upstream = (($upstreamRaw | ForEach-Object { $_.ToString() }) -join '').Trim()
        if ([string]::IsNullOrWhiteSpace($upstream)) { return $false }

        # 仅检查已跟踪文件，避免本地未跟踪文件阻挡正常更新
        $global:LASTEXITCODE = 0
        $dirtyRaw = & $gitBin status --porcelain --untracked-files=no 2>&1
        $dirtyText = (($dirtyRaw | ForEach-Object { $_.ToString() }) -join "`n").Trim()
        if (-not [string]::IsNullOrWhiteSpace($dirtyText)) {
            Write-Host '  ! 检测到本地存在未提交的代码改动，跳过自动拉取更新（保留本地改动），继续使用当前代码启动。' -ForegroundColor Yellow
            return $false
        }

        $global:LASTEXITCODE = 0
        $beforeSha = ((& $gitBin rev-parse --short HEAD 2>&1 | ForEach-Object { $_.ToString() }) -join '').Trim()

        Write-Host ("[AccOps] 正在检查远程仓库更新（" + $upstream + "）...")
        $global:LASTEXITCODE = 0
        $pullOut = & $gitBin -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=15 pull --ff-only 2>&1
        $pullCode = $LASTEXITCODE
        if ($pullCode -eq 0) {
            $global:LASTEXITCODE = 0
            $afterSha = ((& $gitBin rev-parse --short HEAD 2>&1 | ForEach-Object { $_.ToString() }) -join '').Trim()
            if (-not [string]::IsNullOrWhiteSpace($beforeSha) -and -not [string]::IsNullOrWhiteSpace($afterSha) -and $beforeSha -ne $afterSha) {
                Write-Host ("  ✓ 代码已自动更新：" + $beforeSha + " -> " + $afterSha + "，正在使用最新脚本继续启动...") -ForegroundColor Green
                return $true
            }
            Write-Host ("  ✓ 代码已是最新版本（" + $afterSha + "）") -ForegroundColor Green
            return $false
        }

        Write-Host '  ! 自动拉取远程更新未成功（可能离线、网络受限或分支已分叉），继续使用当前本地代码启动。' -ForegroundColor Yellow
        $pullLines = @($pullOut | ForEach-Object { $_.ToString().Trim() } | Where-Object { $_ -ne '' })
        if ($pullLines.Count -gt 0) {
            Write-Host ("  • " + $pullLines[$pullLines.Count - 1]) -ForegroundColor Cyan
        }
        return $false
    } catch {
        Write-Host ("  ! 检查远程更新时出现异常，继续使用当前本地代码启动：" + $_.Exception.Message) -ForegroundColor Yellow
        return $false
    } finally {
        $ErrorActionPreference = $oldPref
        if ($null -eq $oldPrompt) {
            Remove-Item Env:GIT_TERMINAL_PROMPT -ErrorAction SilentlyContinue
        } else {
            $env:GIT_TERMINAL_PROMPT = $oldPrompt
        }
    }
}

if (-not $script:RunCheckOnly) {
    if (Invoke-AutoUpdateRepo) {
        $env:ACCOPS_AUTO_UPDATED = '1'
        if ($ExtraArgs -and $ExtraArgs.Count -gt 0) {
            & $PSCommandPath @ExtraArgs
        } else {
            & $PSCommandPath
        }
        exit $LASTEXITCODE
    }
}

. (Join-Path $PSScriptRoot 'ensure-env.ps1')

if ($script:RunCheckOnly) {
    $checkOk = Ensure-HostEnv -CheckOnly
    if ($checkOk) { exit 0 } else { exit 1 }
}

if ($env:ACCOPS_SKIP_ENV_CHECK -ne '1') {
    $envOk = Ensure-HostEnv
    if (-not $envOk) { exit 1 }
} else {
    Refresh-HostPath
}

$script:DockerBin = Find-Executable -Name 'docker.exe'
if (-not $script:DockerBin) {
    Write-Host '错误：未在 PATH 中找到 docker.exe，请先安装 Docker 后重试。' -ForegroundColor Red
    exit 1
}

function Invoke-ComposeStream {
    param([string[]]$ComposeArgs)
    $allArgs = @('compose', '-f', 'docker-compose.yml') + $ComposeArgs
    return (Invoke-NativeStream -FilePath $script:DockerBin -Arguments $allArgs)
}

function Invoke-ComposeCapture {
    param([string[]]$ComposeArgs)
    $allArgs = @('compose', '-f', 'docker-compose.yml') + $ComposeArgs
    return (Invoke-NativeCapture -FilePath $script:DockerBin -Arguments $allArgs)
}

# 根据 Docker 引擎可用总内存（字节）自适应计算容器内存上限；保留用户手动覆盖的环境变量。
function Resolve-ContainerMemoryLimits {
    param([string]$MemTotalBytes = '')

    $defaultPostgresMem = '1g'
    $defaultBackendMem = '4g'
    $defaultFrontendMem = '256m'
    $defaultBackendShm = '1gb'

    $memBytes = [long]0
    $rawMem = ''
    if ($null -ne $MemTotalBytes) {
        $firstLine = ($MemTotalBytes -split '\r?\n' | Select-Object -First 1)
        if ($null -ne $firstLine) {
            $rawMem = ($firstLine -replace '\s+', '')
        }
    }
    if ($rawMem -match '^[0-9]+$') {
        [void][long]::TryParse($rawMem, [ref]$memBytes)
    }

    $mibBytes = [long]1048576
    $totalMb = [long](($memBytes - ($memBytes % $mibBytes)) / $mibBytes)
    if ($totalMb -gt [long]0) {
        if ($totalMb -lt [long]3072) {
            $frontendMb = [long]192
        } else {
            $frontendMb = [long]256
        }

        if ($totalMb -lt [long]4096) {
            $postgresMb = [long]512
        } elseif ($totalMb -lt [long]8192) {
            $postgresMb = [long]768
        } else {
            $postgresMb = [long]1024
        }

        # 后端取总内存 65% 并向下取整到 256 MiB，再为 Docker VM 内核与系统保留至少 512 MiB 余量。
        $scaled = $totalMb * [long]65
        $pct65 = [long](($scaled - ($scaled % [long]100)) / [long]100)
        $backendMb = $pct65 - ($pct65 % [long]256)

        $maxHeadroomMb = $totalMb - $postgresMb - $frontendMb - [long]512
        if ($backendMb -gt $maxHeadroomMb) {
            $backendMb = $maxHeadroomMb
        }

        $minBackendMb = [long]1536
        $tinyAvailableMb = $totalMb - $postgresMb - $frontendMb - [long]256
        if ($tinyAvailableMb -lt $minBackendMb) {
            $minBackendMb = $tinyAvailableMb
        }
        if ($minBackendMb -lt [long]1024) {
            $minBackendMb = [long]1024
        }

        if ($backendMb -lt $minBackendMb) {
            $backendMb = $minBackendMb
        }
        if ($backendMb -gt [long]8192) {
            $backendMb = [long]8192
        }

        $defaultFrontendMem = ("{0}m" -f $frontendMb)
        $defaultPostgresMem = ("{0}m" -f $postgresMb)
        $defaultBackendMem = ("{0}m" -f $backendMb)
        if ($backendMb -ge [long]3072) {
            $defaultBackendShm = '1gb'
        } else {
            $defaultBackendShm = '512m'
        }
    }

    if ([string]::IsNullOrWhiteSpace($env:POSTGRES_MEM_LIMIT)) {
        $env:POSTGRES_MEM_LIMIT = $defaultPostgresMem
    }
    if ([string]::IsNullOrWhiteSpace($env:BACKEND_MEM_LIMIT)) {
        $env:BACKEND_MEM_LIMIT = $defaultBackendMem
    }
    if ([string]::IsNullOrWhiteSpace($env:FRONTEND_MEM_LIMIT)) {
        $env:FRONTEND_MEM_LIMIT = $defaultFrontendMem
    }
    if ([string]::IsNullOrWhiteSpace($env:BACKEND_SHM_SIZE)) {
        $env:BACKEND_SHM_SIZE = $defaultBackendShm
    }
}

function Set-ContainerMemoryLimits {
    $rawMem = ''
    $memRes = Invoke-NativeCapture -FilePath $script:DockerBin -Arguments @('info', '--format', '{{.MemTotal}}')
    if ($memRes.ExitCode -eq 0) {
        $firstLine = ($memRes.Lines | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' } | Select-Object -First 1)
        if ($null -ne $firstLine) {
            $rawMem = [string]$firstLine
        }
    }
    Resolve-ContainerMemoryLimits -MemTotalBytes $rawMem
    Write-Host ("  • 容器内存上限：backend=" + $env:BACKEND_MEM_LIMIT + ", postgres=" + $env:POSTGRES_MEM_LIMIT + ", frontend=" + $env:FRONTEND_MEM_LIMIT + "（shm=" + $env:BACKEND_SHM_SIZE + "）") -ForegroundColor Cyan
}

$env:DOCKER_BUILDKIT = '1'
$env:COMPOSE_DOCKER_CLI_BUILD = '1'

if ((Invoke-ComposeStream -ComposeArgs @('build')) -ne 0) {
    Write-Host 'AccOps 镜像构建失败，请检查上方构建日志。' -ForegroundColor Red
    exit 1
}

# 宿主端口在创建容器时确定。先从后端配置卷读取页面保存的值；临时覆盖不会写回。
$frontendPort = $env:FRONTEND_PORT
if ([string]::IsNullOrWhiteSpace($frontendPort)) {
    $portRes = Invoke-ComposeCapture -ComposeArgs @(
        'run', '--rm', '--no-deps', '-T', '--entrypoint', 'python', 'backend',
        '-c', 'from config import ACTIVE; print(ACTIVE.frontend_port)'
    )
    if ($portRes.ExitCode -ne 0) {
        Write-Host ('读取前端端口配置失败：' + $portRes.Output) -ForegroundColor Red
        exit 1
    }
    $portLines = @($portRes.Lines | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' })
    if ($portLines.Count -gt 0) {
        $frontendPort = $portLines[$portLines.Count - 1]
    }
}

$portNumber = 0
if (
    [string]::IsNullOrWhiteSpace($frontendPort) -or
    ($frontendPort -notmatch '^[1-9][0-9]{0,4}$') -or
    (-not [int]::TryParse($frontendPort, [ref]$portNumber)) -or
    $portNumber -gt 65535 -or
    $portNumber -eq 17893
) {
    Write-Host '前端端口必须为 1 至 65535 之间的整数，且不能与后端端口 17893 相同。' -ForegroundColor Red
    exit 1
}
$env:FRONTEND_PORT = $frontendPort
Set-ContainerMemoryLimits

$startFailed = $false
if ((Invoke-ComposeStream -ComposeArgs @('up', '-d', '--wait', '--wait-timeout', '180', 'postgres')) -ne 0) {
    $startFailed = $true
}
if (-not $startFailed -and (Invoke-ComposeStream -ComposeArgs @('up', '-d', '--force-recreate', '--no-deps', '--wait', '--wait-timeout', '180', 'backend')) -ne 0) {
    $startFailed = $true
}
if (-not $startFailed -and (Invoke-ComposeStream -ComposeArgs @('up', '-d', '--force-recreate', '--no-deps', '--wait', '--wait-timeout', '180', 'frontend')) -ne 0) {
    $startFailed = $true
}

if ($startFailed) {
    [void](Invoke-ComposeStream -ComposeArgs @('ps', '-a'))
    Write-Host 'AccOps 启动失败，请运行 docker compose logs --tail=100 查看日志。' -ForegroundColor Red
    exit 1
}

[void](Invoke-ComposeStream -ComposeArgs @('ps'))
$addrRes = Invoke-ComposeCapture -ComposeArgs @('port', 'frontend', '8080')
$address = ($addrRes.Lines | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' } | Select-Object -First 1)
if ([string]::IsNullOrWhiteSpace($address)) {
    $address = "127.0.0.1:$frontendPort"
}
Write-Host ("AccOps 已启动：http://" + $address) -ForegroundColor Green

$recoveryCmd = 'if [ -s /app/.accops/recovery-code ]; then printf "数据库连接失败，请在页面输入本次恢复码：%s\n" "$(cat /app/.accops/recovery-code)"; fi'
[void](Invoke-ComposeStream -ComposeArgs @('exec', '-T', 'backend', 'sh', '-c', $recoveryCmd))
exit 0
