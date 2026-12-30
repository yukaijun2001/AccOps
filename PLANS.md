# AccOps 独立 macOS 桌面客户端

## Goal
把 AccOps 做成可安装的独立 macOS 桌面应用：安装后直接打开 `.app`，应用自行管理前端、FastAPI 后端、PostgreSQL 与自动化 Chrome，用户不再依赖 Docker、终端或网页地址。现有 Docker/网页部署继续保留。

## Users and use
- 使用者：在 macOS 上管理 AccOps 账号、执行自动化并处理人工验证的现有用户。
- 使用时机：通过 Finder / Launchpad 打开应用；首次启动自动初始化私有数据库；退出应用时有序停止后台进程；再次打开保留账号、设置与浏览器资料。

## Must have（第一版）
- 原生 macOS 应用窗口，直接复用现有 React 界面。
- Electron 主进程负责启动、探活和停止 FastAPI 后端与 PostgreSQL sidecar。
- Python 后端与依赖随应用分发，不要求用户安装 Python、Node.js、uv 或项目源码。
- PostgreSQL 17 sidecar 随应用分发，数据保存到 `~/Library/Application Support/AccOps`。
- 自动化使用随应用分发的真实有头 Chrome；人工验证时隐藏 Chrome 应用，由 AccOps 客户端通过 CDP 实时画面与键鼠转发完成操作；不复用 Linux noVNC/Xvfb 栈，也不切换无头模式。
- 所有本地服务仅监听 `127.0.0.1`，退出时清理子进程。
- 生成可安装的 arm64 `.dmg`；未配置 Apple Developer 证书时允许本机未签名构建，但明确区分发布构建。
- 桌面模式隐藏现有 Git/Docker/LaunchAgent 更新入口，使用应用内桌面更新器读取 GitHub Release，并在安装前有序停止本机 sidecar。

## Non-goals（第一版）
- Intel / Universal 分发；第一版先验证 Apple Silicon arm64。
- 将 PostgreSQL 改成 SQLite。
- 引入 noVNC、Xvfb 或容器化远程桌面；桌面端人工验证完全由应用内的 CDP 画面转发完成。
- 自动迁移 Docker 数据卷；第一版提供独立的新用户数据目录，迁移工具后续实现。
- 未签名版本的稳定原位自动安装；未签名构建仅保留检查、下载和手动下载回退。
- 修改现有 Docker/网页部署流程。

## Constraints
- 仅监听 `127.0.0.1`，不得绑定 `0.0.0.0`。
- 不把数据库、配置、日志或浏览器资料写入签名的 `.app` bundle。
- 不写死用户名和项目绝对路径。
- 保留现有 Docker/网页部署及其测试。
- 不执行会删除现有用户数据的操作。

## Done when
- `desktop` 工程的构建与单元测试通过，桌面相关后端测试通过，现有前端构建通过。
- 应用启动后可到达 `/api/v1/environment/status` 且 `ready=true`，窗口显示 AccOps 登录页。
- 关闭并重开应用后，同一 `Application Support/AccOps` 数据目录、数据库内容和浏览器资料保留。
- 退出应用后 Electron、FastAPI、PostgreSQL 与由后端托管的自动化 Chrome 进程全部结束。
- 本机生成 arm64 `.app` / `.dmg`，并在不启动 Docker 的情况下完成一次启动冒烟测试。

## Pieces（build order）
1. 桌面运行契约：`ACCOPS_DESKTOP`、统一数据目录、同源前端静态托管、桌面模式环境状态。
2. Electron host：单实例、启动页、PostgreSQL → FastAPI 顺序启动、健康检查、退出清理、日志。
3. 后端桌面适配：私有数据路径、同源服务、可配置 Chrome 二进制、有头 Chrome 隐藏启动及客户端内 CDP 画面与输入转发。
4. 打包流水线：PyInstaller 后端、embedded PostgreSQL 17、指纹浏览器内核 fingerprint-chromium、Electron Builder `.app/.dmg`。
5. 桌面联调：真实启动、关闭重开、持久化、后端子进程清理与无 Docker 的 smoke test。
6. 发布链路：GitHub Release 更新源、版本统一、自动检查/下载/安装界面与发布产物；Developer ID 签名、公证和旧 Docker 数据迁移留作后续工作。

## Open questions（采用默认值，不阻塞前五步）
- Intel 构建：默认第一版仅 arm64。
- 应用内更新：由 `electron-updater` 管理，本地构建为未签名状态时保留 GitHub Release 手动下载回退；保留现有网页部署更新。
- Docker 数据迁移：默认第一版不自动导入，后续提供显式迁移工具。
- 人工验证体验：Chrome 保持真实有头进程但不显示独立窗口，画面、鼠标、键盘与输入法均通过 AccOps 客户端内的隔离 Canvas 转发。
