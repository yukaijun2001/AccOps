# AccOps macOS 独立客户端

桌面版把 React 界面、FastAPI 后端、PostgreSQL 17、自动化 Chrome 和 Python 运行环境一起放进 `AccOps.app`。安装后不需要再运行 Docker、终端、项目源码或网页地址。

## 当前支持

- Apple Silicon（arm64）macOS。
- 首次启动自动初始化私有 PostgreSQL，并把数据写入：
  - `~/Library/Application Support/AccOps/postgres`
  - `~/Library/Application Support/AccOps/browser-profiles`
  - `~/Library/Application Support/AccOps/logs`
- FastAPI 与 PostgreSQL 都由桌面主进程托管，只监听 `127.0.0.1`，端口每次启动动态分配。
- 自动化使用随安装包分发的指纹浏览器内核 fingerprint-chromium（`Chromium.app`，固定版本见 `chromium.lock.json`），启动时按账号配置注入 `--fingerprint=<种子>`、品牌/平台、时区、语言等指纹参数；安装后无需额外安装浏览器或 Ant 客户端。
- 人工验证时浏览器应用处于隐藏状态，画面、鼠标、滚轮、键盘和输入法由 AccOps 客户端通过受限 CDP 通道在内部 Canvas 转发，不依赖 Linux noVNC/Xvfb。
- FastAPI 或 PostgreSQL 意外退出、或本机健康检查连续失败时，主进程会自动重启整套 sidecar，并把窗口重新绑定到新端口。
- 应用内支持检查并下载 GitHub Release 更新；下载完成后可在界面中“重启并安装”，失败时提供手动下载入口。
- 关闭主窗口后应用继续驻留；使用 `⌘Q`、菜单“退出 AccOps”会先停止浏览器、后端与 PostgreSQL。
- 现有 Docker/网页部署继续保留，与桌面客户端相互独立。

## 本地开发运行

需要 Node.js、pnpm、uv，以及已经安装好的前端与后端依赖。

```bash
cd frontend
pnpm install
pnpm run build

cd ../desktop
pnpm install
pnpm run build:postgres
pnpm run dev
```

`pnpm run dev` 使用仓库内的 Python 虚拟环境启动后端，并使用 `desktop/build/postgres` 与已构建的前端。设置 `ACCOPS_DESKTOP_DATA_DIR` 可以把测试数据放到临时目录。

## 构建安装包

```bash
cd desktop
pnpm install
pnpm run dist
```

构建会依次生成：

1. React 生产构建；
2. PyInstaller FastAPI sidecar；
3. PostgreSQL 17 sidecar；
4. 指纹浏览器内核 fingerprint-chromium `Chromium.app`（来源 `adryfish/fingerprint-chromium`，固定版本与 sha256 见 `chromium.lock.json`）；
5. `release/AccOps-<version>-arm64.dmg`、自动更新所需的 `.zip`、`.blockmap` 与 `latest-mac.yml`。

首次构建会下载 PostgreSQL 与指纹浏览器内核（约 140 MB 的 dmg，缓存于 `desktop/build/chromium-cache/`），耗时与产物体积都较大。

## 冒烟测试

构建 `.app` 后可用隔离数据目录验证完整启动链路：

```bash
TMP_DATA="$(mktemp -d /tmp/accops-desktop-smoke.XXXXXX)"
ACCOPS_DESKTOP_DATA_DIR="$TMP_DATA" \
  "desktop/release/mac-arm64/AccOps.app/Contents/MacOS/AccOps" --smoke-test
```

输出 `ACCOPS_DESKTOP_READY http://127.0.0.1:<port>` 且退出码为 `0` 表示 PostgreSQL、数据库迁移、FastAPI、前端渲染均正常。该模式退出后会停止所有 sidecar。

## 签名与发布

没有 Apple Developer ID 证书时，`electron-builder` 会生成未签名的本地 `.app/.dmg`。这类产物可在本机构建后运行，但通过浏览器下载或传给其他设备时会触发 Gatekeeper；正式分发前必须配置 Developer ID Application 签名、Hardened Runtime 与 Apple 公证。

桌面版不会调用根目录的 `update.sh`、Git、Docker 或 LaunchAgent。现有网页部署的“强制更新”接口在桌面模式下会拒绝请求；桌面版通过 `electron-updater` 读取 GitHub Release 的 `latest-mac.yml` 检查更新。正式发布使用 `pnpm run dist:publish`（需要 `GH_TOKEN`），应用包只保存仓库名，不会写入发布令牌。

未签名构建仍可检查、下载更新和使用 Release 回退入口，但 Squirrel.Mac 的原位安装能力受签名限制；配置 Developer ID 签名与公证后，需要再做一次跨版本升级验证。

## 数据边界

- 桌面版使用自己的 `Application Support/AccOps` 数据目录，不会修改现有 Docker 数据卷。
- 第一版不自动导入 Docker 中的账号、设置和浏览器资料。
- 删除应用不会自动删除 `Application Support/AccOps`；需要迁移或备份时，请先正常退出 AccOps 后再复制该目录。

架构与阶段计划见仓库根目录的 `PLANS.md`。
