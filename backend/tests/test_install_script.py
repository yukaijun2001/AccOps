"""macOS 首次部署 install.sh 的隔离测试：使用本地 Git 仓库和伪造 start.sh，不访问真实 Docker。"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tarfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
INSTALL_SH = REPO_ROOT / "install.sh"


def _run(command: list[str], *, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, cwd=cwd, check=check, capture_output=True, text=True, timeout=30)


def _make_fake_origin(tmp_path: Path) -> str:
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    _run(["git", "init", "--bare", "-q", str(origin)])
    _run(["git", "init", "-q", "-b", "main", str(seed)])
    _run(["git", "config", "user.name", "tester"], cwd=seed)
    _run(["git", "config", "user.email", "tester@example.com"], cwd=seed)

    (seed / "scripts").mkdir()
    (seed / "scripts" / "ensure-env.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    start_script = seed / "start.sh"
    start_script.write_text(
        """#!/usr/bin/env bash
set -Eeuo pipefail
printf 'started:%s\\n' "$PWD" >> "$TEST_START_LOG"
if [[ ! -f user-data.txt ]]; then
  printf 'keep me\\n' > user-data.txt
fi
""",
        encoding="utf-8",
    )
    start_script.chmod(0o755)
    (seed / "README.md").write_text("fake repository\n", encoding="utf-8")

    _run(["git", "add", "."], cwd=seed)
    _run(["git", "commit", "-q", "-m", "initial"], cwd=seed)
    _run(["git", "remote", "add", "origin", str(origin)], cwd=seed)
    _run(["git", "push", "-q", "-u", "origin", "main"], cwd=seed)
    return origin.as_uri()


def _make_environment(tmp_path: Path, *, uname_s: str = "Darwin") -> tuple[dict[str, str], Path]:
    home = tmp_path / "home"
    home.mkdir()
    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()

    uname = stub_bin / "uname"
    uname.write_text(
        f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "-s" ]]; then
  echo "{uname_s}"
else
  echo "{uname_s}"
fi
""",
        encoding="utf-8",
    )
    uname.chmod(0o755)

    real_git = shutil.which("git")
    assert real_git, "测试环境必须安装 git"
    (stub_bin / "git").symlink_to(real_git)

    start_log = tmp_path / "start.log"
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        "TEST_START_LOG": str(start_log),
    }
    return env, start_log


def _run_installer(
    env: dict[str, str],
    args: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    command = ["/bin/bash"]
    if args:
        command.extend(["-s", "--", *args])
    return subprocess.run(
        command,
        input=INSTALL_SH.read_text(encoding="utf-8"),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_install_script_syntax_and_lf() -> None:
    raw = INSTALL_SH.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw
    result = subprocess.run(["/bin/bash", "-n", str(INSTALL_SH)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_install_script_help_and_platform_guard(tmp_path: Path) -> None:
    env, start_log = _make_environment(tmp_path, uname_s="Linux")
    help_result = _run_installer(env, ["--help"])
    assert help_result.returncode == 0
    assert "ACCOPS_INSTALL_DIR" in help_result.stdout

    result = _run_installer(env)
    assert result.returncode != 0
    assert "仅适用于 macOS" in (result.stdout + result.stderr)
    assert not (tmp_path / "home" / "AccOps").exists()
    assert not start_log.exists()


def test_install_script_clones_to_custom_path_and_reuses_existing_repo(tmp_path: Path) -> None:
    origin_url = _make_fake_origin(tmp_path)
    env, start_log = _make_environment(tmp_path)
    install_dir = tmp_path / "Applications" / "Acc Ops 安装目录"
    env["ACCOPS_REPO_URL"] = origin_url
    env["ACCOPS_INSTALL_DIR"] = str(install_dir)

    first = _run_installer(env)
    assert first.returncode == 0, first.stdout + first.stderr
    assert "克隆仓库失败" not in first.stdout + first.stderr
    assert "首次部署完成" in first.stdout
    assert (install_dir / ".git").is_dir()
    assert (install_dir / "start.sh").is_file()
    assert (install_dir / "user-data.txt").read_text(encoding="utf-8") == "keep me\n"
    assert len(start_log.read_text(encoding="utf-8").splitlines()) == 1

    (install_dir / "user-data.txt").write_text("do not overwrite\n", encoding="utf-8")
    second = _run_installer(env)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "跳过克隆" in second.stdout
    assert (install_dir / "user-data.txt").read_text(encoding="utf-8") == "do not overwrite\n"
    assert len(start_log.read_text(encoding="utf-8").splitlines()) == 2


def test_install_script_uses_home_default_and_accepts_empty_existing_dir(tmp_path: Path) -> None:
    origin_url = _make_fake_origin(tmp_path)
    env, start_log = _make_environment(tmp_path)
    env["ACCOPS_REPO_URL"] = origin_url

    result = _run_installer(env)
    assert result.returncode == 0, result.stdout + result.stderr
    default_dir = tmp_path / "home" / "AccOps"
    assert (default_dir / ".git").is_dir()
    assert start_log.exists()

    other_home = tmp_path / "other-home"
    (other_home / "AccOps").mkdir(parents=True)
    env["HOME"] = str(other_home)
    existing_empty = _run_installer(env)
    assert existing_empty.returncode == 0, existing_empty.stdout + existing_empty.stderr
    assert (other_home / "AccOps" / ".git").is_dir()


def test_install_script_refuses_non_empty_unrelated_dir(tmp_path: Path) -> None:
    origin_url = _make_fake_origin(tmp_path)
    env, start_log = _make_environment(tmp_path)
    env["ACCOPS_REPO_URL"] = origin_url
    target = tmp_path / "occupied"
    target.mkdir()
    sentinel = target / "important.txt"
    sentinel.write_text("keep\n", encoding="utf-8")
    env["ACCOPS_INSTALL_DIR"] = str(target)

    result = _run_installer(env)
    assert result.returncode != 0
    assert "已存在且非空" in (result.stdout + result.stderr)
    assert sentinel.read_text(encoding="utf-8") == "keep\n"
    assert not (target / ".git").exists()
    assert not start_log.exists()


def test_install_script_failed_clone_leaves_no_partial_target(tmp_path: Path) -> None:
    env, _ = _make_environment(tmp_path)
    env["ACCOPS_REPO_URL"] = "file:///definitely-missing-accops-repository"
    target = tmp_path / "target"
    env["ACCOPS_INSTALL_DIR"] = str(target)

    result = _run_installer(env)
    assert result.returncode != 0
    assert "克隆仓库失败" in (result.stdout + result.stderr)
    assert not target.exists()
    assert not list(tmp_path.glob(".accops-install.*"))


def test_install_script_bootstraps_missing_git_before_cloning(tmp_path: Path) -> None:
    origin_url = _make_fake_origin(tmp_path)
    env, start_log = _make_environment(tmp_path)
    stub_bin = tmp_path / "stub-bin"
    real_git = shlex.quote(str(shutil.which("git")))
    ready_file = tmp_path / "git-ready"

    wrapper = stub_bin / "git"
    wrapper.unlink()
    wrapper.write_text(
        f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "--version" ]]; then
  [[ -f "$TEST_GIT_READY" ]] || exit 1
  exec {real_git} --version
fi
args=("$@")
for ((i = 0; i < ${{#args[@]}}; i++)); do
  if [[ "${{args[$i]}}" == "https://example.invalid/AccOps.git" ]]; then
    args[$i]="$TEST_ORIGIN_URL"
  fi
done
exec {real_git} "${{args[@]}}"
""",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    bootstrap_root = tmp_path / "bootstrap" / "AccOps-main"
    (bootstrap_root / "scripts").mkdir(parents=True)
    (bootstrap_root / "scripts" / "ensure-env.sh").write_text(
        """ensure_host_env() {
  : > "$TEST_GIT_READY"
}
""",
        encoding="utf-8",
    )
    archive = tmp_path / "source.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        handle.add(bootstrap_root, arcname="AccOps-main")

    fake_curl = stub_bin / "curl"
    fake_curl.write_text(
        """#!/usr/bin/env bash
if [[ "${1:-}" == "--version" ]]; then
  echo "curl 8.7.1 (stub)"
  exit 0
fi
out=""
while [[ $# -gt 0 ]]; do
  if [[ "$1" == "-o" ]]; then
    out="$2"
    shift 2
  else
    shift
  fi
done
[[ -n "$out" ]] || exit 2
cp -- "$TEST_ARCHIVE" "$out"
""",
        encoding="utf-8",
    )
    fake_curl.chmod(0o755)

    target = tmp_path / "bootstrapped-accops"
    env.update(
        {
            "ACCOPS_REPO_URL": "https://example.invalid/AccOps.git",
            "ACCOPS_INSTALL_DIR": str(target),
            "TEST_ORIGIN_URL": origin_url,
            "TEST_ARCHIVE": str(archive),
            "TEST_GIT_READY": str(ready_file),
        }
    )

    result = _run_installer(env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "当前设备缺少可用 Git" in result.stdout
    assert "首次部署完成" in result.stdout
    assert ready_file.exists()
    assert (target / ".git").is_dir()
    assert start_log.exists()
