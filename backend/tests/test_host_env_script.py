"""macOS (start.sh/stop.sh) 与 Windows (start.bat/stop.bat) 启动及环境自检脚本测试。"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
INSTALL_SH = REPO_ROOT / "install.sh"
START_SH = REPO_ROOT / "start.sh"
STOP_SH = REPO_ROOT / "stop.sh"
ENSURE_ENV_SCRIPT = REPO_ROOT / "scripts" / "ensure-env.sh"

START_BAT = REPO_ROOT / "start.bat"
STOP_BAT = REPO_ROOT / "stop.bat"
ENSURE_ENV_PS1 = REPO_ROOT / "scripts" / "ensure-env.ps1"
START_WIN_PS1 = REPO_ROOT / "scripts" / "start-windows.ps1"
STOP_WIN_PS1 = REPO_ROOT / "scripts" / "stop-windows.ps1"


def _write_exec(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _prepare_stub_bin(tmp_path: Path, *, uname_s: str = "Darwin", uname_m: str = "arm64") -> tuple[Path, Path]:
    """创建一个隔离外部 git/docker/brew 的 stub PATH 目录。"""
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    state_dir = tmp_path / "state"
    state_dir.mkdir()

    # 链接基础 POSIX 工具，避免依赖真实宿主机 /usr/bin/git 或 /usr/local/bin/docker
    for tool in (
        "awk",
        "basename",
        "bash",
        "cat",
        "chmod",
        "cp",
        "df",
        "dirname",
        "env",
        "grep",
        "head",
        "ln",
        "mkdir",
        "mktemp",
        "mv",
        "rm",
        "sed",
        "sh",
        "sleep",
        "touch",
        "tr",
    ):
        for prefix in ("/usr/bin", "/bin"):
            src = Path(prefix) / tool
            if src.exists():
                (stub_bin / tool).symlink_to(src)
                break

    _write_exec(
        stub_bin / "uname",
        f"""#!/usr/bin/env bash
case "${{1:-}}" in
  -s) echo "{uname_s}" ;;
  -m) echo "{uname_m}" ;;
  *) echo "{uname_s}" ;;
esac
""",
    )
    _write_exec(
        stub_bin / "id",
        """#!/usr/bin/env bash
if [[ "${1:-}" == "-u" ]]; then echo "501"; else echo "uid=501(macuser)"; fi
""",
    )
    _write_exec(
        stub_bin / "curl",
        f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--version" ]]; then
  echo "curl 8.7.1 (stub)"
  exit 0
fi
echo "curl $*" >> "{state_dir}/calls.log"
out=""
while [[ $# -gt 0 ]]; do
  if [[ "$1" == "-o" ]]; then
    out="$2"
    shift 2
  else
    shift
  fi
done
if [[ -n "$out" ]]; then
  printf '#!/usr/bin/env bash\\necho "v2.32.4"\\n' > "$out"
fi
""",
    )
    return stub_bin, state_dir


def _run_ensure_env(
    tmp_path: Path,
    stub_bin: Path,
    args: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    fake_home = tmp_path / "home"
    fake_home.mkdir(exist_ok=True)
    env = {
        "PATH": str(stub_bin),
        "HOME": str(fake_home),
        "USER": "macuser",
        "ACCOPS_DOCKER_WAIT_SECONDS": "6",
    }
    if extra_env:
        env.update(extra_env)
    # 覆盖 refresh_host_path 以避免把真实宿主机的 /usr/local/bin 拼回 PATH 干扰隔离测试
    cmd = [
        "/bin/bash",
        "-c",
        'source "$1"; refresh_host_path() { :; }; ensure_host_env "${@:2}"',
        "--",
        str(ENSURE_ENV_SCRIPT),
        *(args or []),
    ]
    return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=20)


def _check_ps1_delimiters_balanced(text: str) -> None:
    """词法级检查 PowerShell 脚本括号配对平衡，并校验代码区不含 PowerShell 7 专有链式操作符。"""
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
    assert not in_here_single, "存在未闭合的单引号 here-string (@'...')"
    assert not in_here_double, "存在未闭合的双引号 here-string (@\"...\")"
    assert not stack, f"存在未闭合的括号：{stack}"

    code_only = "".join(code_chars)
    assert " ?? " not in code_only, "不应在 PowerShell 代码区使用 PS7 专有 ?? 运算符"
    assert " && " not in code_only, "不应在 PowerShell 代码区使用 PS7 专有 && 运算符"
    assert " || " not in code_only, "不应在 PowerShell 代码区使用 PS7 专有 || 运算符"


@pytest.mark.parametrize("script_path", [INSTALL_SH, START_SH, STOP_SH, ENSURE_ENV_SCRIPT])
def test_macos_bash_scripts_syntax_and_lf(script_path: Path) -> None:
    raw = script_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{script_path.name} 不应带 UTF-8 BOM"
    assert b"\r\n" not in raw, f"{script_path.name} 应使用 LF 行尾"
    res = subprocess.run(["/bin/bash", "-n", str(script_path)], capture_output=True, text=True, timeout=10)
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize(
    ("actual", "required", "expected"),
    [
        ("2.20.0", "2.20.0", True),
        ("v2.32.4-desktop.1", "2.20.0", True),
        ("2.29", "2.20.0", True),
        ("3.0.0", "2.20.0", True),
        ("2.19.9", "2.20.0", False),
        ("1.29.2", "2.20.0", False),
        ("invalid", "2.20.0", False),
    ],
)
def test_version_gte(actual: str, required: str, expected: bool) -> None:
    res = subprocess.run(
        [
            "/bin/bash",
            "-c",
            'source "$1"; version_gte "$2" "$3"',
            "--",
            str(ENSURE_ENV_SCRIPT),
            actual,
            required,
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert (res.returncode == 0) is expected


@pytest.mark.parametrize("non_macos_os", ["Linux", "MINGW64_NT-10.0"])
def test_macos_scripts_reject_non_macos_platforms(tmp_path: Path, non_macos_os: str) -> None:
    stub_bin, _ = _prepare_stub_bin(tmp_path, uname_s=non_macos_os, uname_m="x86_64")
    env = {"PATH": str(stub_bin), "HOME": str(tmp_path)}

    res_env = _run_ensure_env(tmp_path, stub_bin)
    assert res_env.returncode != 0
    assert "仅适用于 macOS" in (res_env.stdout + res_env.stderr)
    assert "start.bat" in (res_env.stdout + res_env.stderr)

    res_start = subprocess.run(
        ["/bin/bash", str(START_SH), "--check-only"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_start.returncode != 0
    assert "仅适用于 macOS" in res_start.stderr
    assert "start.bat" in res_start.stderr

    res_stop = subprocess.run(
        ["/bin/bash", str(STOP_SH)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert res_stop.returncode != 0
    assert "仅适用于 macOS" in res_stop.stderr
    assert "stop.bat" in res_stop.stderr


def test_macos_check_only_reports_missing_deps_without_installing(tmp_path: Path) -> None:
    stub_bin, state_dir = _prepare_stub_bin(tmp_path, uname_s="Darwin", uname_m="arm64")
    # 只给 curl，不给 git 和 docker
    res = _run_ensure_env(tmp_path, stub_bin, args=["--check-only"])
    assert res.returncode != 0
    combined = res.stdout + res.stderr
    assert "git" in combined
    assert "docker" in combined
    assert not (state_dir / "calls.log").exists()


def test_macos_installs_homebrew_first_then_installs_git_and_docker(tmp_path: Path) -> None:
    stub_bin, state_dir = _prepare_stub_bin(tmp_path, uname_s="Darwin", uname_m="arm64")

    # 模拟 curl 下载 Homebrew 官方安装脚本，执行后会把 brew 装入 stub_bin
    _write_exec(
        stub_bin / "curl",
        f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--version" ]]; then
  echo "curl 8.7.1 (stub)"
  exit 0
fi
echo "curl $*" >> "{state_dir}/calls.log"
out=""
while [[ $# -gt 0 ]]; do
  if [[ "$1" == "-o" ]]; then
    out="$2"
    shift 2
  else
    shift
  fi
done
if [[ -n "$out" ]]; then
  cat > "$out" <<'BREWEF'
#!/usr/bin/env bash
cat > "{stub_bin}/brew" <<'BREWBIN'
#!/usr/bin/env bash
echo "brew $*" >> "{state_dir}/calls.log"
if [[ "$1" == "--version" ]]; then
  echo "Homebrew 4.4.0"
  exit 0
fi
if [[ "$1" == "--prefix" ]]; then
  echo "{tmp_path}/homebrew"
  exit 0
fi
if [[ "$1" == "install" && "$2" == "git" ]]; then
  cat > "{stub_bin}/git" <<'GITBIN'
#!/usr/bin/env bash
echo "git version 2.47.0"
GITBIN
  chmod +x "{stub_bin}/git"
  exit 0
fi
if [[ "$1" == "install" && "$2" == "docker" && "$3" == "docker-compose" && "$4" == "docker-buildx" && "$5" == "colima" ]]; then
  cat > "{stub_bin}/colima" <<'COLIMABIN'
#!/usr/bin/env bash
echo "colima $*" >> "{state_dir}/calls.log"
if [[ "$1" == "start" ]]; then
  touch "{state_dir}/colima_started"
  exit 0
fi
if [[ "$1" == "ssh" ]]; then
  exit 0
fi
exit 0
COLIMABIN
  chmod +x "{stub_bin}/colima"
  cat > "{stub_bin}/docker" <<'DOCKERBIN'
#!/usr/bin/env bash
if [[ "${{1:-}}" == "--context" ]]; then
  shift 2
fi
case "${{1:-}}" in
  --version) echo "Docker version 27.4.0" ;;
  context) echo "colima" ;;
  info)
    if [[ -f "{state_dir}/colima_started" ]]; then
      echo "Server Version: 27.4.0"
      exit 0
    fi
    exit 1
    ;;
  compose) echo "2.32.4" ;;
  buildx) echo "github.com/docker/buildx v0.21.3" ;;
esac
DOCKERBIN
  chmod +x "{stub_bin}/docker"
  exit 0
fi
exit 0
BREWBIN
chmod +x "{stub_bin}/brew"
BREWEF
fi
""",
    )

    res = _run_ensure_env(tmp_path, stub_bin)
    assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    calls = (state_dir / "calls.log").read_text(encoding="utf-8")
    assert "Homebrew/install/HEAD/install.sh" in calls
    assert "brew install git" in calls
    assert "brew install docker docker-compose docker-buildx colima" in calls
    assert "colima start" in calls
    assert "--dns 223.5.5.5" in calls
    assert "--cask docker" not in calls
    assert "宿主机依赖自检全部通过" in res.stdout


def test_macos_upgrades_old_compose_and_starts_colima_daemon(
    tmp_path: Path,
) -> None:
    stub_bin, state_dir = _prepare_stub_bin(tmp_path, uname_s="Darwin", uname_m="arm64")
    fake_home = tmp_path / "home"
    fake_home.mkdir(exist_ok=True)

    _write_exec(
        stub_bin / "git",
        """#!/usr/bin/env bash
echo "git version 2.47.0"
""",
    )
    _write_exec(
        stub_bin / "brew",
        f"""#!/usr/bin/env bash
echo "brew $*" >> "{state_dir}/calls.log"
if [[ "$1" == "--version" ]]; then
  echo "Homebrew 4.4.0"
  exit 0
fi
if [[ "$1" == "--prefix" ]]; then
  echo "{tmp_path}/homebrew"
  exit 0
fi
# 模拟 brew 升级 docker-compose 失败以验证 GitHub 二进制回退路径
exit 1
""",
    )
    _write_exec(
        stub_bin / "colima",
        f"""#!/usr/bin/env bash
echo "colima $*" >> "{state_dir}/calls.log"
if [[ "$1" == "start" ]]; then
  touch "{state_dir}/docker_started"
  exit 0
fi
if [[ "$1" == "ssh" ]]; then
  if [[ "$*" == *"sudo rm -f /etc/resolv.conf"* ]]; then
    touch "{state_dir}/dns_fixed"
    exit 0
  fi
  if [[ "$*" == *"getent ahosts"* ]]; then
    [[ -f "{state_dir}/dns_fixed" ]] && exit 0 || exit 1
  fi
  if [[ "$*" == *"daemon.json"* ]]; then
    exit 1
  fi
  exit 0
fi
exit 0
""",
    )
    _write_exec(
        stub_bin / "docker",
        f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--context" ]]; then
  shift 2
fi
case "${{1:-}}" in
  --version)
    echo "Docker version 27.3.1, build stub"
    exit 0
    ;;
  context)
    echo "colima"
    exit 0
    ;;
  ps)
    exit 0
    ;;
  info)
    if [[ -f "{state_dir}/docker_started" ]]; then
      echo "Server Version: 27.3.1"
      exit 0
    fi
    echo "Cannot connect to the Docker daemon" >&2
    exit 1
    ;;
  compose)
    if [[ -x "{fake_home}/.docker/cli-plugins/docker-compose" ]]; then
      "{fake_home}/.docker/cli-plugins/docker-compose"
      exit 0
    fi
    echo "2.15.0"
    exit 0
    ;;
  buildx)
    if [[ -x "{fake_home}/.docker/cli-plugins/docker-buildx" ]]; then
      echo "github.com/docker/buildx v0.21.3"
      exit 0
    fi
    exit 1
    ;;
esac
""",
    )

    res = _run_ensure_env(tmp_path, stub_bin)
    assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    calls = (state_dir / "calls.log").read_text(encoding="utf-8")
    assert "colima start" in calls
    assert "sudo rm -f /etc/resolv.conf" in calls
    assert "docker-compose-darwin-aarch64" in calls
    assert "buildx-v0.21.3.darwin-arm64" in calls
    assert (fake_home / ".docker" / "cli-plugins" / "docker-compose").is_file()
    assert (fake_home / ".docker" / "cli-plugins" / "docker-buildx").is_file()
    assert "宿主机依赖自检全部通过" in res.stdout


def test_real_host_check_only_succeeds() -> None:
    """在当前 macOS 开发机上执行只读 ./start.sh --check-only 应直接通过。"""
    res = subprocess.run(
        ["/bin/bash", str(START_SH), "--check-only"],
        cwd=str(REPO_ROOT),
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    assert "宿主机依赖自检全部通过" in res.stdout


def _prepare_local_git_pair(tmp_path: Path) -> tuple[Path, Path, Path]:
    """在 tmp_path 中构造 origin 裸仓库、writer 克隆库和 target 克隆库（带 stub docker）。"""
    origin = tmp_path / "origin.git"
    writer = tmp_path / "writer"
    target = tmp_path / "target"
    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(origin), str(writer)], check=True, capture_output=True)

    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    (writer / "scripts").mkdir()
    shutil.copy2(START_SH, writer / "start.sh")
    shutil.copy2(ENSURE_ENV_SCRIPT, writer / "scripts" / "ensure-env.sh")
    (writer / "version.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(writer), env=git_env, check=True)
    subprocess.run(["git", "commit", "-m", "init v1"], cwd=str(writer), env=git_env, check=True)
    subprocess.run(["git", "push", "-u", "origin", "HEAD"], cwd=str(writer), env=git_env, check=True)

    subprocess.run(["git", "clone", str(origin), str(target)], check=True, capture_output=True)

    # 给 target 准备一个极简 stub docker（仅记录启动并成功返回，避免真正触发 docker compose）
    stub_bin = tmp_path / "stub_bin"
    stub_bin.mkdir()
    _write_exec(
        stub_bin / "docker",
        """#!/usr/bin/env bash
case "${1:-}" in
  compose)
    case "${4:-}" in
      build|up|ps|exec) exit 0 ;;
      run) echo "17894"; exit 0 ;;
      port) echo "127.0.0.1:17894"; exit 0 ;;
    esac
    exit 0
    ;;
esac
exit 0
""",
    )
    return origin, writer, target


def test_start_sh_auto_updates_clean_repo_and_reexecs_new_script(tmp_path: Path) -> None:
    _, writer, target = _prepare_local_git_pair(tmp_path)
    stub_bin = tmp_path / "stub_bin"

    # 在远端推送一次新提交（包含 version.txt 与 start.sh 自身更新标记）
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    (writer / "version.txt").write_text("v2\n", encoding="utf-8")
    start_text = (writer / "start.sh").read_text(encoding="utf-8")
    (writer / "start.sh").write_text(
        start_text.replace("compose build", "echo 'RUNNING_UPDATED_START_SH'\ncompose build"),
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=str(writer), env=git_env, check=True)
    subprocess.run(["git", "commit", "-m", "update v2"], cwd=str(writer), env=git_env, check=True)
    subprocess.run(["git", "push"], cwd=str(writer), env=git_env, check=True)

    # 模拟本机存在未跟踪文件（类似 .agents/、skills-lock.json），不应阻挡自动更新
    (target / "untracked-note.txt").write_text("keep me\n", encoding="utf-8")

    run_env = {
        **os.environ,
        "PATH": f"{stub_bin}:{os.environ['PATH']}",
        "ACCOPS_SKIP_ENV_CHECK": "1",
    }
    res = subprocess.run(
        ["/bin/bash", str(target / "start.sh")],
        cwd=str(tmp_path),  # 刻意从仓库外目录调用，验证相对/绝对重入路径安全
        env=run_env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    assert "代码已自动更新" in res.stdout
    assert "RUNNING_UPDATED_START_SH" in res.stdout
    assert (target / "version.txt").read_text(encoding="utf-8") == "v2\n"
    assert (target / "untracked-note.txt").read_text(encoding="utf-8") == "keep me\n"


def test_start_sh_skips_auto_update_when_dirty_or_disabled_or_offline(tmp_path: Path) -> None:
    _, writer, target = _prepare_local_git_pair(tmp_path)
    stub_bin = tmp_path / "stub_bin"
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    (writer / "version.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(writer), env=git_env, check=True)
    subprocess.run(["git", "commit", "-m", "update v2"], cwd=str(writer), env=git_env, check=True)
    subprocess.run(["git", "push"], cwd=str(writer), env=git_env, check=True)

    run_env = {
        **os.environ,
        "PATH": f"{stub_bin}:{os.environ['PATH']}",
        "ACCOPS_SKIP_ENV_CHECK": "1",
    }

    # 1. ACCOPS_AUTO_UPDATE=0 时跳过拉取
    res_disabled = subprocess.run(
        ["/bin/bash", str(target / "start.sh")],
        cwd=str(target),
        env={**run_env, "ACCOPS_AUTO_UPDATE": "0"},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert res_disabled.returncode == 0
    assert "ACCOPS_AUTO_UPDATE=0" in res_disabled.stdout
    assert (target / "version.txt").read_text(encoding="utf-8") == "v1\n"

    # 2. 本地已跟踪文件有未提交改动时跳过拉取且保留本地修改
    (target / "version.txt").write_text("local-edit\n", encoding="utf-8")
    res_dirty = subprocess.run(
        ["/bin/bash", str(target / "start.sh")],
        cwd=str(target),
        env=run_env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert res_dirty.returncode == 0
    assert "检测到本地存在未提交的代码改动" in (res_dirty.stdout + res_dirty.stderr)
    assert (target / "version.txt").read_text(encoding="utf-8") == "local-edit\n"

    # 3. 远程不可达（离线）时仅告警，不阻塞继续启动
    (target / "version.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(
        ["git", "remote", "set-url", "origin", str(tmp_path / "nonexistent-origin.git")],
        cwd=str(target),
        check=True,
    )
    res_offline = subprocess.run(
        ["/bin/bash", str(target / "start.sh")],
        cwd=str(target),
        env=run_env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert res_offline.returncode == 0
    assert "自动拉取远程更新未成功" in (res_offline.stdout + res_offline.stderr)


@pytest.mark.parametrize(
    ("bat_path", "expected_target"),
    [
        (START_BAT, r"scripts\start-windows.ps1"),
        (STOP_BAT, r"scripts\stop-windows.ps1"),
    ],
)
def test_windows_bat_scripts_encoding_and_structure(bat_path: Path, expected_target: str) -> None:
    raw = bat_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{bat_path.name} 不能带 UTF-8 BOM，否则 cmd.exe 首行会报错"
    assert b"\r\n" in raw, f"{bat_path.name} 必须使用 CRLF 行尾"
    assert b"\n" not in raw.replace(b"\r\n", b""), f"{bat_path.name} 不应混有裸 LF 行尾"

    text = raw.decode("utf-8")
    assert "@echo off" in text
    assert "chcp 65001 >nul" in text
    assert expected_target in text
    assert "-NoProfile -ExecutionPolicy Bypass -File" in text
    assert "pause" in text


@pytest.mark.parametrize("ps1_path", [ENSURE_ENV_PS1, START_WIN_PS1, STOP_WIN_PS1])
def test_windows_ps1_scripts_encoding_and_syntax_balance(ps1_path: Path) -> None:
    raw = ps1_path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), f"{ps1_path.name} 必须带 UTF-8 BOM 以兼容 Windows PowerShell 5.1 中文解析"
    assert b"\r\n" in raw, f"{ps1_path.name} 必须使用 CRLF 行尾"
    assert b"\n" not in raw.replace(b"\r\n", b""), f"{ps1_path.name} 不应混有裸 LF 行尾"

    text = raw.decode("utf-8-sig")
    _check_ps1_delimiters_balanced(text)


def test_no_desktop_docker_in_macos_or_windows_scripts() -> None:
    macos_text = ENSURE_ENV_SCRIPT.read_text(encoding="utf-8")
    for forbidden in ("--cask docker", "Docker.dmg", "Docker.app", "OrbStack.app", "Rancher Desktop"):
        assert forbidden not in macos_text, f"macOS 脚本不应包含桌面端依赖：{forbidden}"

    win_text = ENSURE_ENV_PS1.read_text(encoding="utf-8-sig")
    for forbidden in (
        "Docker Desktop",
        "Rancher Desktop",
        "'install', 'rancher-desktop'",
        "Docker.DockerDesktop",
        "Docker Desktop.exe",
        "Rancher Desktop.exe",
    ):
        assert forbidden not in win_text, f"Windows 脚本不应包含桌面端依赖：{forbidden}"


def test_windows_scripts_cover_scoop_env_check_start_and_full_cleanup() -> None:
    ensure_text = ENSURE_ENV_PS1.read_text(encoding="utf-8-sig")
    assert "Tls12" in ensure_text
    assert "https://get.scoop.sh" in ensure_text
    assert "-RunAsAdmin" in ensure_text
    assert "'install', 'curl'" in ensure_text
    assert "'install', 'git'" in ensure_text
    assert "'install', 'docker', 'docker-compose'" in ensure_text
    assert "'install', 'docker-buildx'" in ensure_text
    assert "buildx-$($script:BuildxDownloadVersion).windows-" in ensure_text
    assert "wsl.exe" in ensure_text
    assert "tcp://127.0.0.1:2375" in ensure_text
    assert "accops-wsl" in ensure_text
    assert "rm -f /etc/resolv.conf" in ensure_text
    assert "dockerd -H unix:///var/run/docker.sock -H __WSL_DOCKER_HOST__" in ensure_text
    assert "docker-compose-windows-" in ensure_text
    assert "--check-only" in ensure_text

    start_text = START_WIN_PS1.read_text(encoding="utf-8-sig")
    assert "Ensure-HostEnv -CheckOnly" in start_text
    assert "$env:DOCKER_BUILDKIT = '1'" in start_text
    assert "Invoke-AutoUpdateRepo" in start_text
    assert "GIT_TERMINAL_PROMPT" in start_text
    assert "--untracked-files=no" in start_text
    assert "pull', '--ff-only'" in start_text or "pull --ff-only" in start_text
    assert "ACCOPS_AUTO_UPDATE" in start_text
    assert "ACCOPS_AUTO_UPDATED" in start_text
    assert "from config import ACTIVE; print(ACTIVE.frontend_port)" in start_text
    assert "17893" in start_text
    assert "--force-recreate" in start_text
    assert "/app/.accops/recovery-code" in start_text

    stop_text = STOP_WIN_PS1.read_text(encoding="utf-8-sig")
    assert "down', '--volumes', '--rmi', 'all', '--remove-orphans" in stop_text
    assert "label=com.accops.project=accops" in stop_text
    assert "'postgres-data', 'app-config', 'db-secret', 'browser-profiles', 'automation-logs'" in stop_text
    assert "backend\\.browser_profiles" in stop_text
