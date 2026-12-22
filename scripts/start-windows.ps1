# AccOps Windows 启动脚本（由项目根目录下的 start.bat 调用）
# 只在纯命令行 Docker（Scoop CLI + WSL2 无头 dockerd）中构建和运行 AccOps，不安装桌面端 Docker，也不要求宿主机安装 Python 或 Node。
# 启动前会自动执行 Windows 宿主机环境自检（scoop / curl / git / docker / docker compose v2 / WSL2 dockerd），缺失项自动补齐。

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
