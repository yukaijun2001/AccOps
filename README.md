# AccOps

<p align="center">
  <img src="frontend/public/logo-512.png" alt="AccOps" width="120" />
</p>

<p align="center">
  <em>Google 账号批量管理与家庭组自动化操作平台</em>
</p>

<p align="center">
  <a href="#features">功能</a> ·
  <a href="#quick-start">快速开始</a> ·
  <a href="#novice-guide">零基础上手</a> ·
  <a href="#configuration">配置</a> ·
  <a href="#architecture">架构</a> ·
  <a href="#license">许可证</a>
</p>

---

## Features

### 运营仪表盘与新设备引导
- **运营总览仪表盘** — 一屏展示账号总量、美区覆盖率、家庭组剩余空位、运行中自动化任务、待处理异常提醒与 10 秒自动静默刷新
- **新设备新手引导** — 面向零基础用户的 5 步自动打勾上手清单（基于数据库真实进度驱动），区分「必做 5 步」与「按需配置」，提供按需触发的界面聚光灯漫游（Tour）
- **一键环境与 Google 自检** — 一键检测 PostgreSQL、内置 Chromium、Google 登录/付款中心连通性（毫秒级延迟）与 noVNC 远程桌面能力，异常时直接给出中文排查建议
- **网页版远程桌面 (noVNC)** — 自动登录遇 Google 图片验证码或安全确认时，直接在网页里接管容器内浏览器手动通过，点「继续执行」自动续跑

### 账号管理
- 邮箱、密码、辅助邮箱、2FA 密钥集中存储
- 实时 TOTP 验证码生成与一键复制
- 批量导入（支持多种格式，智能识别字段）
- 服务端排序（按创建时间、邮箱等）
- 使用状态追踪（`今日可复用` / `已用完`）
- **家庭组归属与平铺/按组双视图** — 平铺列表直接标注管理员/成员关系与悬停高亮同组，点击家庭组标签可查看整组名单；切换到「按组」树形视图时管理员作父行、成员缩进展示，同组不被分页拆散
- **纯 HTTP 地区探测与美区筛选** — 免开浏览器批量探测账号原生地区（识别美区 `US` / 其他地区 / 无付款资料），支持按地区筛选与手动标记
- **用户自定义标签** — 多对多标签体系，按业务维度分类（如 VIP / 待处理）
- **批量标签操作** — 选中多账号一键追加/替换/移除标签，替换/移除仅显示账号实际持有的标签

### 分组管理
- 主号 + 子号分组体系，卡片列表 + 实时日志面板
- **地区对齐 / 一键改美区** — 自动检测并切换非美区付款资料至美国 `US`（兼容多语言界面，自动处理旧广告订阅阻塞）
- **统一换号** — 手动指定邮箱列表 → 移除旧子号 → 邀请 → Cookies RPC 接受 → Discover 全量同步
- 移除子号自动标记 `retired`，便于识别已废弃账号

### 家庭组自动化
- 创建/删除家庭组、发送/接受邀请、移除成员
- 批量邀请 + 批量移除 + 批量接受邀请，支持多账号并行操作
- 统一换号操作（合并了替换/轮换/一键换号）
- 同步状态（Discover），订阅状态自动传播
- 邀请时可搜索下拉选择账号（仅显示可用号）

### OAuth 与验证
- OAuth 自动授权（支持 Google v2/v3 账号选择页面）
- 年龄认证自动检测（4层检测 + 信用卡自动填卡）
- 手机号自动验证（接码平台自动购号 → 输入 → 验证）
- API 可用性探测

### 接码管理
- 多提供商支持（HeroSMS / SMS-Bus）
- 国家/服务/价格查询
- 完整购买生命周期管理

### CLIProxyAPI 凭证同步
- 分组详情页勾选已完成 OAuth 验证的子号，一键批量上传到 [CLIProxyAPI](https://github.com/router-for-me/CLIProxyAPI) 管理接口
- 主号自动排除，仅同步子号；冲突策略默认覆盖
- 系统设置页提供 Base URL / API Key 配置和连接测试

### 人机验证自动打码
- 系统设置页可开启 noCaptcha 并配置 `User-Token`，自动处理登录、改密、2FA 换绑、改美区与登出设备流程中的 Google reCAPTCHA
- 默认关闭；关闭、缺少凭据或打码失败时保持原流程，保留浏览器并回退远程桌面人工接管

### 其他
- **并行操作** — 多个账号可同时执行自动化任务，互不干扰
- **实时反馈** — WebSocket 推送步骤进度，调试模式下截图 + 页面源码
- **错误边界** — 页面渲染错误优雅降级，不会白屏
- **暗黑模式** — 三段式主题切换（跟随系统 / 浅色 / 深色）
- **可拖拽列宽** — 账号表格支持 Excel 风格列宽调整
- **浏览器存储自动清理** — 可视化缓存占用，支持启动/定时自动清理与一键手动清理，防止长期运行撑爆磁盘

## Tech Stack

| 层 | 技术 |
|---|---|
| 后端 | Python 3.11+ · FastAPI · SQLAlchemy · PostgreSQL |
| 前端 | React 19 · TypeScript · Ant Design 6 · Vite 7 |
| 浏览器自动化 | DrissionPage |
| HTTP RPC | httpx · Google `batchexecute` |
| 登录认证 | JWT · bcrypt |
| 包管理 | uv (后端) · pnpm (前端) |

## Quick Start

### macOS 首次部署：终端一行命令

全新 macOS 设备无需先手动克隆仓库，也无需安装 Python、Node.js、pnpm、浏览器或 PostgreSQL。在终端执行：

```bash
bash -c 'set -o pipefail; curl -fsSL https://raw.githubusercontent.com/yukaijun2001/AccOps/main/install.sh | bash'
```

脚本会自动完成：识别 macOS → 克隆仓库 → 补齐 Git / Docker / Colima / Compose 等宿主机依赖 → 构建镜像 → 启动服务。默认安装到 `$HOME/AccOps`，不依赖固定的用户名或绝对路径；首次访问地址会在终端输出，数据库恢复码（如生成）也会一并显示。

- **自定义安装目录**（路径可包含空格）：

  ```bash
  bash -c 'set -o pipefail; curl -fsSL https://raw.githubusercontent.com/yukaijun2001/AccOps/main/install.sh | ACCOPS_INSTALL_DIR="$HOME/Applications/AccOps" bash'
  ```

- 首次部署被中断后，重新执行同一条命令即可继续；已识别为 AccOps 仓库的目录不会重复克隆。
- 非空且不是 AccOps 仓库的目标目录会被拒绝覆盖；如确需安装到该位置，请换一个目录或先自行备份。
- 部署完成后，后续发现新版本直接在网页顶部点击 **强制更新**，不需要再登录终端操作。

### macOS 独立客户端（桌面版）

桌面版把 React 前端、FastAPI 后端、PostgreSQL 17 和自动化 Chrome 一起打包到 `AccOps.app`，安装后直接打开即可使用，无需 Docker 或终端：

```bash
cd desktop
pnpm install
pnpm run dist
```

产物位于 `desktop/release/AccOps-<version>-arm64.dmg`（当前第一版支持 Apple Silicon）。账号、数据库、浏览器资料和日志保存在 `~/Library/Application Support/AccOps`。构建、冒烟测试、签名限制与数据边界详见 [desktop/README.md](desktop/README.md)，实现计划见 [PLANS.md](PLANS.md)。

桌面版安装后可在应用内检查、下载并安装 GitHub Release 更新；正式发布执行 `pnpm run dist:publish`，未签名构建会自动回退到 Release 手动下载入口。

### Docker Compose 手动运维（可选）

宿主机不用安装 Python、Node.js、pnpm、浏览器或 PostgreSQL，也不用创建 `.env`。启动脚本会先在本地代码干净且联网时**自动 `git pull --ff-only` 同步仓库最新版本**（本地有未提交修改或离线时自动跳过，也可通过 `ACCOPS_AUTO_UPDATE=0` 禁用），随后检测当前设备的 **curl、Git、Docker、Docker Compose v2 (≥ 2.20)、Docker Buildx 与 Docker 服务运行状态**，缺少什么就自动下载并补齐，最后构建镜像并无损启动服务：

**macOS**（仅适用于 macOS，纯命令行 Docker，不安装桌面端：优先使用 Homebrew，无则自动安装 `brew`，自动补齐 `docker` + `docker-compose` + `colima`）：

```bash
./install.sh              # 首次部署入口（通常通过上方一行 curl 命令调用）
./start.sh                # 自动检测并补齐 macOS 依赖 → 构建镜像 → 启动或无损重启服务
./start.sh --check-only   # 仅检测当前设备依赖是否齐全（不自动下载、不启动容器）
./stop.sh                 # 停止并彻底删除本机的本项目容器、镜像、网络、数据库及本地运行数据
./update.sh               # 彻底清理旧容器/镜像/数据与源码 → 重新 clone 最新仓库 → 启动部署
./scripts/update-safe.sh  # 快进最新源码并重建容器，保留数据库、账号和浏览器数据
```

需要从零重装更新时，在任意 macOS 设备上执行 `./update.sh` 即可。脚本会根据自身位置动态识别项目绝对路径，并从当前 Git 配置读取 `origin` 地址，不依赖固定的用户名或安装目录。**该命令会清空本项目全部本地数据并丢弃未提交改动，且不会保留旧源码。**

### 页面更新提醒与无损更新（macOS）

`./start.sh` 部署成功后会安装当前用户的两个 LaunchAgent：`com.accops.update-check` 约每 5 分钟检查一次 GitHub `main`，`com.accops.update-apply` 监听页面提交的更新请求。检测器只执行 `git ls-remote`，**不会自动拉取或重启**；结果写入项目下的 `.accops/updater/update-status.json`，再通过只读挂载提供给后端。页面会对比“实际部署 SHA”和“GitHub 最新 SHA”，因此即使宿主机源码已经手动 `git pull`，容器仍运行旧镜像时也不会误报为已更新。

发现新提交后，登录后的页面顶部会显示更新横幅。点击“强制更新”会写入更新请求，由宿主机上的 `com.accops.update-apply` 执行 `update-safe.sh --yes --force`。从请求提交成功开始，整个页面会进入不可交互的更新锁定状态并持续显示进度，防止更新期间误点其他功能；容器重建完成后自动刷新并解除锁定。若更新失败，页面会解除锁定并显示重试入口。重建期间即使接口短暂不可达，页面也会继续等待并恢复查询。

强制更新不再检查自动化任务、批量任务、人工接管浏览器等进度，会在代码快进后立即停止 `frontend` / `backend` 容器及其中运行中的任务，再重建并启动容器。代码仍有未提交改动或分支分叉时仍会拒绝覆盖本地源码。PostgreSQL、`app-config`、账号、支付资料、浏览器 Profile 和自动化日志都会保留。**不要用会清空数据的 `./update.sh` 作为日常更新入口。**

仍可在终端手动执行（普通模式保留任务空闲检查，`--force` 强制停止站点；`--yes` 跳过交互确认）：

```bash
./scripts/update-safe.sh
./scripts/update-safe.sh --yes
./scripts/update-safe.sh --yes --force
```

管理后台更新任务：

```bash
./scripts/install-update-agent.sh     # 重新安装/刷新检测与页面更新执行 LaunchAgent
./scripts/uninstall-update-agent.sh   # 卸载两个 LaunchAgent（不删除业务数据）
ACCOPS_INSTALL_UPDATE_AGENT=0 ./start.sh  # 本次部署不重新安装 LaunchAgent
```

`stop.sh` 在彻底清理本机数据前也会卸载两个 LaunchAgent，避免后台任务在清理完成后重新创建状态目录；下次执行 `start.sh` 会重新安装。

**Windows**（原生批处理 + PowerShell，纯命令行 Docker，不安装桌面端：优先使用 Scoop，无则自动安装 `scoop`，自动补齐 `docker` / `docker-compose` CLI 并通过无头 WSL2 运行原生 `dockerd`）：

```bat
start.bat                 # 自动检测并补齐 Windows 依赖 → 构建镜像 → 启动或无损重启服务
start.bat --check-only    # 仅检测当前设备依赖是否齐全（不自动下载、不启动容器）
stop.bat                  # 停止并彻底删除本机的本项目容器、镜像、网络、数据库及本地运行数据
```

打开 [http://127.0.0.1:17894](http://127.0.0.1:17894)（改过端口时以启动输出为准）。首次启动会自动创建数据库、生成随机密码、建表并配置 JWT 密钥。**首次访问只需要设置主密码**，后续使用主密码登录。

| 服务 | 说明 |
|---|---|
| `frontend` | Nginx 提供 React 静态资源并反代 API 和 WebSocket，仅发布 `127.0.0.1:17894 → 8080`。 |
| `backend` | FastAPI 在 Compose 网络的 `backend:17893` 监听，不发布宿主机端口。 |
| `postgres` | PostgreSQL 17，内网地址 `postgres:5432`，数据库名 `accops`，不发布宿主机端口。 |

查看状态和日志：

```bash
docker compose ps
docker compose logs -f --tail=100 backend frontend postgres
```

## Novice Guide

### 新设备零基础 5 步上手

首次部署并设置主密码登录后，**仪表盘顶部**会自动展示「新设备快速上手」卡片（随时也可以点击页面右上角 **使用引导** 打开侧边抽屉，或点击 **界面功能导览** 逐个高亮认识每个菜单）：

1. **检查运行环境与 Google 连通性**
   点击卡片里的 **一键检测环境**，确认 PostgreSQL、内置 Chromium、`accounts.google.com`、`payments.google.com` 和 noVNC 全部变绿。
2. **批量导入你的第一批 Google 账号**
   进入 **账号管理** → 点击导入图标，每行粘贴一个账号（用 `----` 或 `|` 分隔，最少只需 `邮箱----密码`，辅助邮箱和 2FA 密钥会自动识别）：
   ```text
   user01@example.com----MyPass123----recovery01@example.com----JBSWY3DPEHPK3PXP
   user02@example.com----MyPass456----recovery02@example.com
   ```
3. **自动登录并保存 Cookies**
   在账号列表中点击行内登录图标开始自动登录。如果遇到 Google 验证码或安全确认，点击右上角 **远程桌面**（或行内显示器图标），像操作自己电脑一样完成验证后点 **继续执行**，系统会自动保存 Cookies。
4. **免开浏览器秒测账号地区（建议美区 US）**
   Google 家庭组要求主号与成员在同一国家/地区。在 **账号管理** 顶部点击 **检测地区**，无需启动浏览器即可批量识别原生美区账号；已知地区的账号也可勾选后通过 **标地区** 手动标记。
5. **创建家庭组并拉入成员**
   进入 **分组管理** → **创建分组**，选择一个美区主号建组；进入分组详情页可对非美区账号一键改美区、批量邀请成员并自动接受邀请。回到 **账号管理** 右上角切换到 **按组** 视图即可一眼看清谁是谁的管理员与成员。

> **哪些功能不用一开始就配？**
> - **系统设置 → 改区/年龄认证默认卡**：只有需要把非美区号切到美区或触发年龄认证时才需要填写。
> - **接码管理**：只有账号登录要求短信验证时才需要配置。
> - **系统设置 → CLIProxyAPI**：只有需要把 OAuth 凭证同步到 CLIProxyAPI 时才需要填写。
> - **环境配置**：Docker 启动已自动完成数据库与密钥初始化，一般保持默认即可。

### 常见问题排查（新设备 FAQ）

| 现象 | 排查与解决 |
|---|---|
| 自检提示「无法连接 Google」 | 确认宿主机可访问 Google；若使用本机代理软件，请勾选 **允许局域网连接 (Allow LAN)**；Docker 容器内访问宿主机代理请填写 `host.docker.internal:端口`（不要填 `127.0.0.1`）。 |
| 自动登录卡在验证码 / 确认页 | 点击顶部 **远程桌面** 打开 noVNC 画面，手动完成图形验证或点击「继续/确认」，再点顶部按钮继续自动执行。 |
| 改美区时绑卡被银行拒绝 | 属于常见现象：即使绑卡被拒，Google 付款资料的国家往往已经切换为美国 `US`，系统会自动进入付款设置复核地区状态。 |
| 成员接受邀请提示地区不一致 | 先对主号与成员执行 **检测地区**，确保双方均为 `US`（或同一国家）后再邀请/接受。 |

## Configuration

### 环境配置

登录后进入侧栏 **环境配置**，数据库地址及容器内网端口由 Compose 管理，无需填写。敏感字段只显示是否已设置，留空保留原值。

| 配置项 | 生效方式 |
|---|---|
| 前端宿主机端口、CORS 来源 | 保存后直接执行 `./start.sh`（macOS）或 `start.bat`（Windows），脚本会从配置卷读取端口并无损重建前后端容器，API 和 WebSocket 自动跟随。 |
| JWT 签名密钥 | 默认随机生成；可手动设置至少 32 个字符，重启后需重新登录。 |
| 登录有效期 | 默认 480 分钟；保存后对新签发的令牌生效。 |
| OAuth Client ID、Client Secret | 按需填写，重启后生效。 |

端口被占用时可临时覆盖端口（macOS：`FRONTEND_PORT=18001 ./start.sh`；Windows CMD：`set FRONTEND_PORT=18001 && start.bat`），登录后在页面修正持久配置。该变量只覆盖本次启动，不会写回配置卷。

### 数据与恢复

- **彻底清理**：`./stop.sh`（macOS）或 `stop.bat`（Windows）会删除本机的本项目容器、镜像、网络、PostgreSQL 数据库卷（`postgres-data`、`db-secret`、`app-config`、`browser-profiles`、`automation-logs`）以及宿主机本地运行目录，本机不保留任何与本项目相关的数据（不影响宿主机上其他 Docker 项目）。
- **保留数据重启**：如果只是想应用新配置或新代码而不清空数据，请直接运行 `./start.sh`（macOS）或 `start.bat`（Windows）（或仅停止容器 `docker compose stop`）。
- 宿主机的 `backend/.env` 和 `.accops/` 不会挂入容器。旧部署的数据不会自动迁移。已有数据库需另行备份和迁移；不要把空容器库当作旧库。
- 如果后端已启动但数据库初始化失败，先检查 `docker compose logs backend postgres`。排除故障后在前端「修复数据库连接」输入本次启动脚本显示的恢复码重试。不要单独删除数据库密码卷。

### 运行时设置

通过系统设置页面管理（存储在数据库 `config` 表）：

| 设置项 | 说明 |
|--------|------|
| `debug_mode` | 调试模式：详细日志、截图、页面源码 |
| `headless_mode` | 无头浏览器（自动登录时强制关闭，Google 会拦截） |
| `age_verify_enabled` | 年龄认证开关（默认关闭） |
| `auto_clean_storage` | 浏览器存储自动清理开关与策略配置 |
| `onboarding_dismissed` | 是否收起仪表盘新手上手卡片（页面可随时切换） |
| `default_sms_provider_id` | 默认接码提供商 |
| `cliproxy_base_url` | CLIProxyAPI 部署地址（含 `https://`，不带尾斜杠） |
| `cliproxy_api_key` | CLIProxyAPI Bearer 认证密钥 |
| `nocaptcha_enabled` | noCaptcha 人机验证自动打码开关（默认关闭） |
| `nocaptcha_api_key` | noCaptcha User-Token |

## Architecture

```
┌─────────────┐     ┌──────────────────────────────────────────────┐
│   React UI  │────▶│              FastAPI Backend                  │
│  Ant Design │ WS  │                                              │
└─────────────┘     │  ┌─────────────┐  ┌───────────────────────┐  │
                    │  │ DrissionPage │  │   httpx RPC Client    │  │
                    │  │  - 登录      │  │  - 家庭组 CRUD        │  │
                    │  │  - 重验证    │  │  - 邀请/接受/移除     │  │
                    │  │  - rapt 获取 │  │  - 订阅状态查询       │  │
                    │  └──────┬──────┘  └──────────┬────────────┘  │
                    │         │ cookies             │ batchexecute  │
                    │         ▼                     ▼               │
                    │     ┌───────────────────────────────┐        │
                    │     │       Google Services          │        │
                    │     └───────────────────────────────┘        │
                    └──────────────────────────────────────────────┘
```

### 设计原则

- **浏览器最小化** — DrissionPage 仅负责登录和密码重验证，其余全部走纯 HTTP RPC
- **Cookies 自动恢复** — 4 级回退：数据库 → 运行中浏览器 → 自动登录 → 报错
- **并行友好** — WebSocket 连接池，每个账号独立管理，互不干扰

### 换号工作流

```
手动指定子号邮箱 → 换号
                  ├── 阶段1: 移除旧子号 (rapt + RPC 批量)
                  ├── 阶段2: 批量邀请新子号 (RPC)
                  ├── 阶段3: 登录子号刷新 cookies
                  ├── 阶段4: 用 cookies 自动接受邀请
                  └── 阶段5: Discover 全量同步 (与同步按钮一致)
```

### 自动化函数

| 函数 | 说明 | 方式 |
|------|------|------|
| `auto_login_sync` | 自动登录 Google 账号 | DrissionPage |
| `create_family_group_sync` | 创建家庭组 | RPC |
| `send_family_invite_sync` | 发送家庭组邀请 | RPC |
| `accept_family_invite_sync` | 接受家庭组邀请 | RPC |
| `remove_family_member_sync` | 移除家庭组成员 | rapt + RPC |
| `leave_family_group_sync` | 退出/删除家庭组 | rapt + RPC |
| `discover_family_by_cookies` | 发现家庭组关系 | httpx + 自动回退 |
| `_handle_family_swap` | 统一换号 (移除→选号→邀请→接受→同步) | RPC + DrissionPage |
| `oauth_sync` | OAuth 授权 + API 探测 | DrissionPage + httpx |
| `auto_phone_verify_sync` | 自动手机号验证 | DrissionPage + SMS API |

## Project Structure

```
install.sh                      # macOS 首次部署入口（动态安装路径 + 自动补齐依赖 + 启动）
start.sh / stop.sh              # macOS 专属 Docker Compose 启动与彻底清理脚本
update.sh                       # 全新清理并重新克隆最新源码的部署脚本
start.bat / stop.bat            # Windows 专属 Docker Compose 启动与彻底清理脚本（支持双击）
scripts/ensure-env.sh           # macOS 环境自检与纯命令行依赖补齐（brew + docker + colima）
scripts/ensure-env.ps1          # Windows 环境自检与纯命令行依赖补齐（scoop + docker CLI + WSL2 无头 dockerd）
scripts/start-windows.ps1       # Windows 启动执行脚本（由 start.bat 调用）
scripts/stop-windows.ps1        # Windows 停止清理脚本（由 stop.bat 调用）
docker-compose.yml              # 容器、网络、健康检查和持久卷
docker/                         # 三个 Dockerfile、容器入口和 Nginx 配置
backend/
├── app.py                      # FastAPI 入口
├── config.py                   # 启动配置与持久化设置
├── core/constants.py           # 全局常量 (选择器、RPC ID、OAuth)
├── models/
│   ├── orm.py                  # ORM 模型 (Account, Group, BrowserProfile...)
│   └── schemas.py              # Pydantic 请求/响应模型
├── routers/
│   ├── accounts.py             # 账号管理 (CRUD + 排序 + 标签筛选 + 批量标签)
│   ├── dashboard.py            # 运营仪表盘聚合统计与异常提醒
│   ├── onboarding.py           # 新设备新手引导状态 + 一键环境/Google 自检
│   ├── payments.py             # 付款资料地区修改接口
│   ├── groups.py               # 分组管理 (CRUD)
│   ├── tags.py                 # 用户自定义标签 CRUD
│   ├── automation.py           # 自动化 REST API (登录/家庭组操作)
│   ├── automation_ws.py        # 自动化 WebSocket (实时步骤推送)
│   ├── browser.py              # 浏览器配置 + 缓存管理
│   ├── vnc.py                  # 容器远程桌面 (noVNC) 代理与状态
│   ├── sms.py                  # 接码管理
│   ├── cliproxy.py             # CLIProxyAPI 凭证上传与连接测试
│   ├── environment.py          # 初始化、恢复与环境配置
│   └── settings.py             # 系统设置
├── services/
│   ├── automation/             # 自动化核心逻辑 (登录/家庭组/换号/步骤追踪)
│   ├── browser.py              # DrissionPage 浏览器管理
│   ├── family_api.py           # Google Family batchexecute RPC
│   ├── region.py               # 纯 HTTP 账号地区探测（免浏览器）
│   ├── payment_profile.py      # 付款资料地区切换与广告订阅解绑
│   ├── storage_maintenance.py  # 浏览器缓存/日志自动清理调度
│   ├── onboarding.py           # 新手引导状态聚合与环境/Google 自检
│   ├── group_sync.py           # 家庭组与本地分组同步
│   ├── oauth.py                # OAuth + 手机号验证
│   ├── age_verification.py     # 年龄认证检测 + 信用卡自动填卡
│   ├── tag.py                  # 用户标签 CRUD (含关联账号计数)
│   ├── cliproxy.py             # 批量上传 OAuth 凭证到 CLIProxyAPI 管理接口
│   └── sms_api.py              # 接码平台 API (HeroSMS / SMS-Bus)
└── utils/crypto.py             # 主密码哈希校验

frontend/src/
├── api/                        # Axios 客户端 + API 封装
├── features/
│   ├── dashboard/              # 运营总览 KPI / 家庭组容量 / 异常提醒 / 运行任务
│   ├── onboarding/             # 新手引导卡片 / 抽屉 / 环境自检面板 / AntD Tour 漫游
│   ├── family/                 # 家庭组归属展示与平铺/按组双视图工具
│   ├── region/                 # 地区筛选与展示工具
│   ├── automation/             # 自动化操作定义与展示
│   ├── group-detail/           # 分组详情 (卡片 + 日志 + 换号操作)
│   ├── settings/               # 系统设置组件 (StorageStatsCard)
│   └── browser/                # 浏览器配置与 noVNC 远程桌面弹窗
├── pages/                      # 页面 (账号/分组/接码/设置)
├── components/
│   ├── ErrorBoundary.tsx       # 错误边界 (渲染错误优雅降级)
│   ├── AccountModal.tsx        # 账号编辑弹窗 (含标签多选)
│   ├── TagManageModal.tsx      # 标签管理弹窗 (CRUD + 关联账号计数)
│   └── ResizableTitle.tsx      # 可拖拽列宽表头
├── hooks/
│   ├── useAutomationWs.ts      # WebSocket 多连接管理
│   └── useThemeMode.tsx        # 主题模式
└── theme/                      # Ant Design 双主题配置
```

## Important Notes

> [!CAUTION]
> 首次登录需设置主密码，用于登录认证，**无法找回**，请妥善保管。

> [!WARNING]
> 后端容器已包含 Chromium 和 Xvfb 虚拟显示，不使用宿主机的浏览器或桌面。

- 家庭组限制：最多 6 名成员（管理员 + 5 名额），成员 12 个月内只能切换一次
- 敏感操作（退出/删除/移除）需要 **rapt token**（密码重验证），token 跨操作共享，几分钟内有效
- 建议定期备份 PostgreSQL 数据

## Documentation

- [架构说明](docs/ARCHITECTURE.md)
- [维护与扩展指南](docs/MAINTENANCE_GUIDE.md)
- [家庭组 API 记录](docs/FAMILY_GROUP_API.md)

## License

[MIT](LICENSE)
