"""Docker 容器自适应内存上限配置与跨平台启动脚本测试。"""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = REPO_ROOT / "docker-compose.yml"
START_SH = REPO_ROOT / "start.sh"
START_WIN_PS1 = REPO_ROOT / "scripts" / "start-windows.ps1"

MIB = 1024 * 1024


def _extract_compose_service_block(compose_text: str, service_name: str) -> str:
    """从 docker-compose.yml 提取指定 service 的缩进块（无需第三方 PyYAML）。"""
    lines = compose_text.splitlines()
    in_services = False
    capturing = False
    block: list[str] = []

    for line in lines:
        if re.match(r"^services:\s*$", line):
            in_services = True
            continue
        if not in_services:
            continue
        if re.match(r"^[A-Za-z0-9_-]+:\s*$", line):
            # 离开 services 顶层段（如 volumes:/networks:）
            break
        m = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if m:
            if capturing:
                break
            if m.group(1) == service_name:
                capturing = True
                block.append(line)
            continue
        if capturing:
            block.append(line)

    assert block, f"未在 docker-compose.yml 中找到服务 {service_name!r}"
    return "\n".join(block)


def _run_start_sh_memory_calc(
    mem_total_bytes: str,
    extra_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """在干净子 shell 中加载 start.sh 并执行 compute_container_memory_limits。"""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
    }
    if extra_env:
        env.update(extra_env)

    script = (
        'source "$1"\n'
        'compute_container_memory_limits "$2"\n'
        'printf "POSTGRES_MEM_LIMIT=%s\\n" "$POSTGRES_MEM_LIMIT"\n'
        'printf "BACKEND_MEM_LIMIT=%s\\n" "$BACKEND_MEM_LIMIT"\n'
        'printf "FRONTEND_MEM_LIMIT=%s\\n" "$FRONTEND_MEM_LIMIT"\n'
        'printf "BACKEND_SHM_SIZE=%s\\n" "$BACKEND_SHM_SIZE"\n'
    )
    res = subprocess.run(
        ["/bin/bash", "-c", script, "--", str(START_SH), mem_total_bytes],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    parsed: dict[str, str] = {}
    for line in res.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            parsed[k] = v
    return parsed


def _check_ps1_delimiters_balanced(text: str) -> None:
    """词法级检查 PowerShell 脚本括号平衡及 PowerShell 5.1 兼容性。"""
    stack: list[tuple[str, int]] = []
    pairs = {"(": ")", "{": "}", "[": "]"}
    closing = {")": "(", "}": "{", "]": "["}
    code_chars: list[str] = []
    i = 0
    n = len(text)
    line = 1
    in_single = False
    in_double = False
    in_here_single = False
    in_here_double = False
    in_line_comment = False

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        at_line_start = i == 0 or text[i - 1] == "\n"

        if ch == "\n":
            line += 1
            in_line_comment = False
            code_chars.append("\n")
            i += 1
            continue
        if in_line_comment:
            i += 1
            continue
        if in_here_single:
            if at_line_start and ch == "'" and nxt == "@":
                in_here_single = False
                i += 2
                continue
            i += 1
            continue
        if in_here_double:
            if at_line_start and ch == '"' and nxt == "@":
                in_here_double = False
                i += 2
                continue
            i += 1
            continue
        if in_single:
            if ch == "'":
                if nxt == "'":
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "`" and nxt:
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue

        if ch == "#":
            in_line_comment = True
            i += 1
            continue
        if ch == "@" and nxt == "'":
            in_here_single = True
            i += 2
            continue
        if ch == "@" and nxt == '"':
            in_here_double = True
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue

        code_chars.append(ch)
        if ch in pairs:
            stack.append((ch, line))
        elif ch in closing:
            assert stack, f"第 {line} 行出现多余闭合符号 {ch!r}"
            top_ch, top_line = stack.pop()
            assert top_ch == closing[ch], (
                f"第 {line} 行闭合符号 {ch!r} 与第 {top_line} 行 {top_ch!r} 不匹配"
            )
        i += 1

    assert not in_single, "存在未闭合的单引号字符串"
    assert not in_double, "存在未闭合的双引号字符串"
    assert not in_here_single, "存在未闭合的单引号 here-string"
    assert not in_here_double, "存在未闭合的双引号 here-string"
    assert not stack, f"存在未闭合的括号：{stack}"

    code_only = "".join(code_chars)
    assert " ?? " not in code_only, "不应在 PowerShell 5.1 脚本中使用 ?? 运算符"
    assert " && " not in code_only, "不应在 PowerShell 5.1 脚本中使用 && 运算符"
    assert " || " not in code_only, "不应在 PowerShell 5.1 脚本中使用 || 运算符"


def test_docker_compose_defines_memory_limit_placeholders() -> None:
    text = COMPOSE_FILE.read_text(encoding="utf-8")

    pg_block = _extract_compose_service_block(text, "postgres")
    be_block = _extract_compose_service_block(text, "backend")
    fe_block = _extract_compose_service_block(text, "frontend")

    assert re.search(r"^\s+mem_limit:\s*\$\{POSTGRES_MEM_LIMIT:-1g\}\s*$", pg_block, re.MULTILINE)
    assert re.search(r"^\s+mem_limit:\s*\$\{BACKEND_MEM_LIMIT:-4g\}\s*$", be_block, re.MULTILINE)
    assert re.search(r"^\s+shm_size:\s*\$\{BACKEND_SHM_SIZE:-1gb\}\s*$", be_block, re.MULTILINE)
    assert re.search(r"^\s+mem_limit:\s*\$\{FRONTEND_MEM_LIMIT:-256m\}\s*$", fe_block, re.MULTILINE)


@pytest.mark.skipif(shutil.which("docker") is None, reason="需要本机 docker CLI 验证 compose 配置")
def test_docker_compose_config_parses_defaults_and_overrides() -> None:
    base_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"POSTGRES_MEM_LIMIT", "BACKEND_MEM_LIMIT", "FRONTEND_MEM_LIMIT", "BACKEND_SHM_SIZE"}
    }

    res_default = subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE_FILE), "config", "--format", "json"],
        cwd=str(REPO_ROOT),
        env=base_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res_default.returncode == 0, res_default.stderr
    cfg_default = json.loads(res_default.stdout)["services"]
    assert int(cfg_default["postgres"]["mem_limit"]) == 1024 * MIB
    assert int(cfg_default["backend"]["mem_limit"]) == 4096 * MIB
    assert int(cfg_default["backend"]["shm_size"]) == 1024 * MIB
    assert int(cfg_default["frontend"]["mem_limit"]) == 256 * MIB

    override_env = {
        **base_env,
        "POSTGRES_MEM_LIMIT": "768m",
        "BACKEND_MEM_LIMIT": "6144m",
        "FRONTEND_MEM_LIMIT": "192m",
        "BACKEND_SHM_SIZE": "512m",
    }
    res_override = subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE_FILE), "config", "--format", "json"],
        cwd=str(REPO_ROOT),
        env=override_env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res_override.returncode == 0, res_override.stderr
    cfg_override = json.loads(res_override.stdout)["services"]
    assert int(cfg_override["postgres"]["mem_limit"]) == 768 * MIB
    assert int(cfg_override["backend"]["mem_limit"]) == 6144 * MIB
    assert int(cfg_override["backend"]["shm_size"]) == 512 * MIB
    assert int(cfg_override["frontend"]["mem_limit"]) == 192 * MIB


@pytest.mark.parametrize(
    ("mem_bytes", "expected_pg", "expected_be", "expected_fe", "expected_shm"),
    [
        # 极小 VM（1.5 GiB）：兜底最小 backend=1024m
        (str(1536 * MIB), "512m", "1024m", "192m", "512m"),
        # 2 GiB VM：按 tiny VM 余量（total - pg - fe - 256）计算为 1088m
        (str(2048 * MIB), "512m", "1088m", "192m", "512m"),
        # 3 GiB VM：3072 MiB 起 frontend=256m，总计 2560 <= 2560（保留 512 MiB）
        (str(3072 * MIB), "512m", "1792m", "256m", "512m"),
        # 4 GiB VM：pg=768m, fe=256m, be=2560m, sum=3584 == 4096-512
        (str(4096 * MIB), "768m", "2560m", "256m", "512m"),
        # 8 GiB VM：pg=1024m, fe=256m, be=5120m, shm=1gb
        (str(8192 * MIB), "1024m", "5120m", "256m", "1gb"),
        # 11.65 GiB VM（12513595392 B -> 11933 MiB）：be=7680m, shm=1gb
        ("12513595392", "1024m", "7680m", "256m", "1gb"),
        # 16 GiB VM：backend 上限封顶 8192m
        (str(16384 * MIB), "1024m", "8192m", "256m", "1gb"),
        # 含空白与 CRLF 的真实输出容错
        ("  12513595392 \r\n", "1024m", "7680m", "256m", "1gb"),
    ],
)
def test_start_sh_adaptive_memory_formula(
    mem_bytes: str,
    expected_pg: str,
    expected_be: str,
    expected_fe: str,
    expected_shm: str,
) -> None:
    result = _run_start_sh_memory_calc(mem_bytes)
    assert result == {
        "POSTGRES_MEM_LIMIT": expected_pg,
        "BACKEND_MEM_LIMIT": expected_be,
        "FRONTEND_MEM_LIMIT": expected_fe,
        "BACKEND_SHM_SIZE": expected_shm,
    }


@pytest.mark.parametrize("bad_input", ["", "0", "524288", "-4294967296", "<no value>", "error"])
def test_start_sh_adaptive_memory_falls_back_to_defaults_when_unavailable(bad_input: str) -> None:
    result = _run_start_sh_memory_calc(bad_input)
    assert result == {
        "POSTGRES_MEM_LIMIT": "1g",
        "BACKEND_MEM_LIMIT": "4g",
        "FRONTEND_MEM_LIMIT": "256m",
        "BACKEND_SHM_SIZE": "1gb",
    }


def test_start_sh_preserves_user_memory_overrides() -> None:
    # 仅覆盖 BACKEND_MEM_LIMIT 时，其余容器仍按宿主机内存自适应
    partial = _run_start_sh_memory_calc(
        str(8192 * MIB),
        extra_env={"BACKEND_MEM_LIMIT": "6g"},
    )
    assert partial == {
        "POSTGRES_MEM_LIMIT": "1024m",
        "BACKEND_MEM_LIMIT": "6g",
        "FRONTEND_MEM_LIMIT": "256m",
        "BACKEND_SHM_SIZE": "1gb",
    }

    # 全部手动覆盖时，在极小 VM 或 MemTotal 不可用场景下均保持原值
    custom = {
        "POSTGRES_MEM_LIMIT": "2g",
        "BACKEND_MEM_LIMIT": "6144m",
        "FRONTEND_MEM_LIMIT": "512m",
        "BACKEND_SHM_SIZE": "2gb",
    }
    assert _run_start_sh_memory_calc(str(2048 * MIB), extra_env=custom) == custom
    assert _run_start_sh_memory_calc("", extra_env=custom) == custom


def test_start_sh_configure_container_memory_limits_queries_docker_and_logs(tmp_path: Path) -> None:
    fake_docker = tmp_path / "docker"
    fake_docker.write_text(
        '#!/usr/bin/env bash\n'
        'if [[ "${1:-}" == "info" && "${2:-}" == "--format" && "${3:-}" == "{{.MemTotal}}" ]]; then\n'
        '  echo "12513595392"\n'
        '  exit 0\n'
        'fi\n'
        'exit 1\n',
        encoding="utf-8",
    )
    fake_docker.chmod(fake_docker.stat().st_mode | stat.S_IXUSR)

    script = (
        'source "$1"\n'
        'DOCKER_CMD=("$2")\n'
        'configure_container_memory_limits\n'
        'printf "ENV=%s|%s|%s|%s\\n" "$POSTGRES_MEM_LIMIT" "$BACKEND_MEM_LIMIT" "$FRONTEND_MEM_LIMIT" "$BACKEND_SHM_SIZE"\n'
    )
    res = subprocess.run(
        ["/bin/bash", "-c", script, "--", str(START_SH), str(fake_docker)],
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    assert "容器内存上限：backend=7680m, postgres=1024m, frontend=256m（shm=1gb）" in res.stdout
    assert "ENV=1024m|7680m|256m|1gb" in res.stdout

    # docker info 返回非零退出码时应安静回退默认值而不触发 set -e 退出
    broken_docker = tmp_path / "broken-docker"
    broken_docker.write_text("#!/usr/bin/env bash\necho 'daemon down' >&2\nexit 1\n", encoding="utf-8")
    broken_docker.chmod(broken_docker.stat().st_mode | stat.S_IXUSR)
    res_err = subprocess.run(
        ["/bin/bash", "-c", script, "--", str(START_SH), str(broken_docker)],
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_err.returncode == 0, res_err.stderr
    assert "容器内存上限：backend=4g, postgres=1g, frontend=256m（shm=1gb）" in res_err.stdout
    assert "ENV=1g|4g|256m|1gb" in res_err.stdout


def test_start_sh_syntax_and_windows_ps1_parity() -> None:
    res = subprocess.run(["/bin/bash", "-n", str(START_SH)], capture_output=True, text=True, timeout=10)
    assert res.returncode == 0, res.stderr

    raw_ps1 = START_WIN_PS1.read_bytes()
    assert raw_ps1.startswith(b"\xef\xbb\xbf"), "start-windows.ps1 必须保留 UTF-8 BOM"
    assert b"\r\n" in raw_ps1 and b"\n" not in raw_ps1.replace(b"\r\n", b""), "start-windows.ps1 必须仅使用 CRLF 行尾"

    ps1_text = raw_ps1.decode("utf-8-sig")
    _check_ps1_delimiters_balanced(ps1_text)

    # 验证 Windows 脚本具备与 macOS 一致的内存探测、自适应公式常数、用户覆盖保护与日志输出
    for expected_snippet in (
        "function Resolve-ContainerMemoryLimits",
        "function Set-ContainerMemoryLimits",
        "'info', '--format', '{{.MemTotal}}'",
        "[long]1048576",
        "[long]3072",
        "[long]192",
        "[long]256",
        "[long]4096",
        "[long]512",
        "[long]768",
        "[long]8192",
        "[long]1024",
        "[long]65",
        "[long]1536",
        "$env:POSTGRES_MEM_LIMIT",
        "$env:BACKEND_MEM_LIMIT",
        "$env:FRONTEND_MEM_LIMIT",
        "$env:BACKEND_SHM_SIZE",
        "容器内存上限：backend=",
        "Set-ContainerMemoryLimits",
    ):
        assert expected_snippet in ps1_text, f"start-windows.ps1 缺少预期片段：{expected_snippet}"
