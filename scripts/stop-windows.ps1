# AccOps Windows 停止与彻底清理脚本（由项目根目录下的 stop.bat 调用）
# 停止 AccOps 并彻底删除本机的本项目容器、网络、镜像、PostgreSQL 数据库卷及本地运行数据。
# 注意：不会触碰宿主机上其他 Docker 项目的容器、镜像或数据卷。

[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
} catch {}

$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $RepoRoot

. (Join-Path $PSScriptRoot 'ensure-env.ps1')
Refresh-HostPath

$dockerBin = Find-Executable -Name 'docker.exe'
if (-not $dockerBin) {
    Write-Host '请安装 Docker 和 Docker Compose 插件。' -ForegroundColor Red
    exit 1
}

$composeVerRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('compose', 'version')
if ($composeVerRes.ExitCode -ne 0) {
    Write-Host '请安装 Docker 和 Docker Compose 插件。' -ForegroundColor Red
    exit 1
}

$infoRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('info')
if ($infoRes.ExitCode -ne 0) {
    Write-Host '无法访问 Docker Engine，请先启动 Docker 或检查当前 Docker 上下文。' -ForegroundColor Red
    exit 1
}

$projectName = $null
$cfgRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('compose', '-f', 'docker-compose.yml', 'config')
if ($cfgRes.ExitCode -eq 0) {
    foreach ($line in $cfgRes.Lines) {
        if ($line -match '^name:\s*(.+)$') {
            $projectName = $Matches[1].Trim()
            break
        }
    }
}
if ([string]::IsNullOrWhiteSpace($projectName)) {
    $projectName = ((Split-Path -Leaf $RepoRoot).ToLowerInvariant() -replace '[^a-z0-9_-]', '')
}

# 1. 预先记录当前本项目容器实际引用的镜像 ID（避免历史无标签旧镜像在 down 后残留）
$containerImages = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
$cidRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('ps', '-aq', '--filter', "label=com.docker.compose.project=$projectName")
foreach ($cid in ($cidRes.Lines | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' })) {
    $imgRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('inspect', '--format', '{{.Image}}', $cid)
    if ($imgRes.ExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace($imgRes.Output)) {
        [void]$containerImages.Add($imgRes.Output.Trim())
    }
}

# 2. 停止并移除本项目容器、网络、所有命名/匿名数据卷（含 PostgreSQL 数据库）与 Compose 镜像
if ((Invoke-NativeStream -FilePath $dockerBin -Arguments @('compose', '-f', 'docker-compose.yml', 'down', '--volumes', '--rmi', 'all', '--remove-orphans')) -ne 0) {
    Write-Host 'docker compose down 执行失败，请检查 Docker 状态。' -ForegroundColor Red
    exit 1
}

# 3. 兜底清理仍带有本项目标签的残留容器、数据卷与网络
$remCidRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('ps', '-aq', '--filter', "label=com.docker.compose.project=$projectName")
foreach ($cid in ($remCidRes.Lines | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' })) {
    [void](Invoke-NativeCapture -FilePath $dockerBin -Arguments @('rm', '-fv', $cid))
}

$volRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('volume', 'ls', '-q', '--filter', "label=com.docker.compose.project=$projectName")
foreach ($vol in ($volRes.Lines | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' })) {
    [void](Invoke-NativeCapture -FilePath $dockerBin -Arguments @('volume', 'rm', '-f', $vol))
}

foreach ($volSuffix in @('postgres-data', 'app-config', 'db-secret', 'browser-profiles', 'automation-logs')) {
    [void](Invoke-NativeCapture -FilePath $dockerBin -Arguments @('volume', 'rm', '-f', "${projectName}_${volSuffix}"))
}

$netRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('network', 'ls', '-q', '--filter', "label=com.docker.compose.project=$projectName")
foreach ($net in ($netRes.Lines | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' })) {
    [void](Invoke-NativeCapture -FilePath $dockerBin -Arguments @('network', 'rm', $net))
}

# 4. 清理本项目的全部镜像（含专属标签镜像、服务名镜像以及容器曾使用的旧版本悬空镜像）
$labelImgRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('images', '-aq', '--filter', 'label=com.accops.project=accops')
$uniqueLabelImgs = @($labelImgRes.Lines | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' } | Select-Object -Unique)
foreach ($imgId in $uniqueLabelImgs) {
    [void](Invoke-NativeCapture -FilePath $dockerBin -Arguments @('image', 'rm', '-f', $imgId))
}

foreach ($svc in @('postgres', 'backend', 'frontend')) {
    $svcImgRes = Invoke-NativeCapture -FilePath $dockerBin -Arguments @('images', '-q', "${projectName}-${svc}")
    $uniqueSvcImgs = @($svcImgRes.Lines | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' } | Select-Object -Unique)
    foreach ($imgId in $uniqueSvcImgs) {
        [void](Invoke-NativeCapture -FilePath $dockerBin -Arguments @('image', 'rm', '-f', $imgId))
    }
}

foreach ($imgId in $containerImages) {
    # 不使用 -f，确保若镜像意外被其他项目引用则安全跳过
    [void](Invoke-NativeCapture -FilePath $dockerBin -Arguments @('image', 'rm', $imgId))
}

# 5. 清理宿主机项目目录下的本地运行数据（不触碰源码与依赖目录）
$localPaths = @(
    '.accops',
    '.accops_google_debug.png',
    'backend\.browser_profiles',
    'backend\.automation_logs',
    'backend\.env',
    'backend\data',
    'backend\accops.db',
    'backend\accops.db-wal',
    'backend\accops.db-shm'
)
foreach ($relPath in $localPaths) {
    $fullPath = Join-Path $RepoRoot $relPath
    if (Test-Path -LiteralPath $fullPath) {
        Remove-Item -LiteralPath $fullPath -Recurse -Force -ErrorAction SilentlyContinue
    }
}
foreach ($pattern in @('backend\.tags-verify*.png', 'backend\.verification_*.png')) {
    $matchedFiles = Get-ChildItem -Path (Join-Path $RepoRoot $pattern) -Force -ErrorAction SilentlyContinue
    foreach ($item in $matchedFiles) {
        Remove-Item -LiteralPath $item.FullName -Force -ErrorAction SilentlyContinue
    }
}

Write-Host 'AccOps 已停止，本机的本项目容器、镜像、网络、PostgreSQL 数据库及本地运行数据已全部清除。' -ForegroundColor Green
exit 0
