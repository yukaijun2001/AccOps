@echo off
setlocal EnableExtensions
chcp 65001 >nul

set "SCRIPT_DIR=%~dp0"
set "PS_SCRIPT=%SCRIPT_DIR%scripts\stop-windows.ps1"

if not exist "%PS_SCRIPT%" (
    echo [AccOps] 错误：未找到停止脚本 "%PS_SCRIPT%"。
    set "EXIT_CODE=1"
    goto :finish
)

set "PS_BIN="
where pwsh >nul 2>&1 && set "PS_BIN=pwsh.exe"
if not defined PS_BIN (
    where powershell >nul 2>&1 && set "PS_BIN=powershell.exe"
)
if not defined PS_BIN (
    if exist "%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" (
        set "PS_BIN=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
    )
)
if not defined PS_BIN (
    echo [AccOps] 错误：当前 Windows 系统未找到 PowerShell，无法执行停止清理流程。
    set "EXIT_CODE=1"
    goto :finish
)

"%PS_BIN%" -NoProfile -ExecutionPolicy Bypass -File "%PS_SCRIPT%" %*
set "EXIT_CODE=%ERRORLEVEL%"

:finish
rem 若通过资源管理器双击运行，执行结束后暂停以便查看清理结果或报错信息
if not "%ACCOPS_NO_PAUSE%"=="1" (
    setlocal EnableDelayedExpansion
    set "CMDLINE=!CMDCMDLINE!"
    echo(!CMDLINE!| find /i "%~f0" >nul 2>&1
    if not errorlevel 1 (
        echo.
        pause
    )
    endlocal
)
endlocal & exit /b %EXIT_CODE%
