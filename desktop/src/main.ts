import { mkdirSync } from 'node:fs'
import path from 'node:path'

import {
  app,
  BrowserWindow,
  dialog,
  Menu,
  session,
  shell,
  type MenuItemConstructorOptions,
} from 'electron'

import {
  defaultDataDir,
  resolveDesktopRuntimeConfig,
} from './runtime/config.js'
import { DesktopRuntime } from './runtime/DesktopRuntime.js'
import { ensurePrivateDirectory } from './runtime/files.js'

const APP_NAME = 'AccOps'
const SMOKE_TEST = process.argv.includes('--smoke-test')

let mainWindow: BrowserWindow | null = null
let splashWindow: BrowserWindow | null = null
let runtime: DesktopRuntime | null = null
let quitting = false
let shutdownStarted = false
let shutdownComplete = false

function resolveDataDir(): string {
  const override = process.env.ACCOPS_DESKTOP_DATA_DIR?.trim()
  return override ? path.resolve(override) : defaultDataDir()
}

const DESKTOP_DATA_DIR = resolveDataDir()
const ELECTRON_DATA_DIR = path.join(DESKTOP_DATA_DIR, 'electron')

function prepareApplicationPaths(): void {
  ensurePrivateDirectory(DESKTOP_DATA_DIR)
  mkdirSync(ELECTRON_DATA_DIR, { recursive: true, mode: 0o700 })
  app.setPath('userData', ELECTRON_DATA_DIR)
}

function splashHtml(): string {
  return `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <style>
    :root { color-scheme: dark; font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", sans-serif; }
    html, body { margin: 0; width: 100%; height: 100%; background: #101114; color: #f6f7f9; }
    body { display: grid; place-items: center; -webkit-user-select: none; user-select: none; }
    main { width: 340px; text-align: center; }
    .mark { width: 76px; height: 76px; margin: 0 auto 22px; border-radius: 20px; display: grid; place-items: center;
      background: linear-gradient(145deg, #5b8cff, #7765ff); box-shadow: 0 16px 44px rgba(91,140,255,.28);
      font-size: 28px; font-weight: 800; letter-spacing: -.05em; }
    h1 { margin: 0; font-size: 24px; letter-spacing: -.02em; }
    p { margin: 10px 0 0; color: #a9afba; font-size: 13px; line-height: 1.6; }
    .bar { width: 180px; height: 3px; margin: 24px auto 0; border-radius: 999px; overflow: hidden; background: #252832; }
    .bar::after { content: ""; display: block; width: 45%; height: 100%; border-radius: inherit;
      background: #738dff; animation: slide 1.15s ease-in-out infinite alternate; }
    @keyframes slide { from { transform: translateX(-10%); } to { transform: translateX(135%); } }
  </style>
</head>
<body>
  <main>
    <div class="mark">A</div>
    <h1>${APP_NAME}</h1>
    <p>正在启动本机服务与私有数据库…</p>
    <div class="bar"></div>
  </main>
</body>
</html>`
}

function setupApplicationMenu(): void {
  const template: MenuItemConstructorOptions[] = [
    {
      label: APP_NAME,
      submenu: [
        { role: 'about', label: `关于 ${APP_NAME}` },
        { type: 'separator' },
        { role: 'services', label: '服务' },
        { type: 'separator' },
        { role: 'hide', label: `隐藏 ${APP_NAME}` },
        { role: 'hideOthers', label: '隐藏其他' },
        { role: 'unhide', label: '全部显示' },
        { type: 'separator' },
        { role: 'quit', label: `退出 ${APP_NAME}` },
      ],
    },
    {
      label: '编辑',
      submenu: [
        { role: 'undo', label: '撤销' },
        { role: 'redo', label: '重做' },
        { type: 'separator' },
        { role: 'cut', label: '剪切' },
        { role: 'copy', label: '复制' },
        { role: 'paste', label: '粘贴' },
        { role: 'selectAll', label: '全选' },
      ],
    },
    {
      label: '窗口',
      submenu: [
        { role: 'minimize', label: '最小化' },
        { role: 'zoom', label: '缩放' },
        { type: 'separator' },
        { role: 'front', label: '前置全部窗口' },
      ],
    },
  ]
  Menu.setApplicationMenu(Menu.buildFromTemplate(template))
}

function createSplashWindow(): void {
  splashWindow = new BrowserWindow({
    width: 460,
    height: 320,
    frame: false,
    resizable: false,
    movable: true,
    show: false,
    center: true,
    backgroundColor: '#101114',
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  })
  splashWindow.once('ready-to-show', () => splashWindow?.show())
  splashWindow.on('closed', () => {
    splashWindow = null
  })
  void splashWindow.loadURL(`data:text/html;charset=utf-8,${encodeURIComponent(splashHtml())}`)
}

function configureSessionSecurity(allowedOrigin: string): void {
  const trustedOrigin = new URL(allowedOrigin).origin
  session.defaultSession.setPermissionRequestHandler((webContents, permission, callback) => {
    const source = webContents.getURL()
    const trusted = source.startsWith(`${trustedOrigin}/`)
    const allowed = new Set([
      'clipboard-read',
      'clipboard-sanitized-write',
      'clipboard-write',
      'fullscreen',
    ])
    callback(trusted && allowed.has(permission))
  })
}

async function createMainWindow(appUrl: string, visible = true): Promise<BrowserWindow> {
  const allowedOrigin = new URL(appUrl).origin
  configureSessionSecurity(allowedOrigin)

  const window = new BrowserWindow({
    width: 1440,
    height: 920,
    minWidth: 1080,
    minHeight: 720,
    show: false,
    title: APP_NAME,
    backgroundColor: '#111214',
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      webSecurity: true,
      spellcheck: false,
    },
  })
  mainWindow = window

  window.once('ready-to-show', () => {
    if (visible) {
      window.show()
      splashWindow?.close()
    }
  })
  window.on('closed', () => {
    if (mainWindow === window) {
      mainWindow = null
    }
  })
  window.webContents.on('will-attach-webview', (event) => event.preventDefault())
  window.webContents.on('will-navigate', (event, targetUrl) => {
    let targetOrigin = ''
    try {
      targetOrigin = new URL(targetUrl).origin
    } catch {
      event.preventDefault()
      return
    }
    if (targetOrigin !== allowedOrigin) {
      event.preventDefault()
      if (targetUrl.startsWith('https://') || targetUrl.startsWith('http://')) {
        void shell.openExternal(targetUrl)
      }
    }
  })
  window.webContents.setWindowOpenHandler(({ url }) => {
    try {
      const target = new URL(url)
      if (target.origin === allowedOrigin) {
        void window.loadURL(url)
      } else if (target.protocol === 'https:' || target.protocol === 'http:') {
        void shell.openExternal(url)
      }
    } catch {
      // 非法 URL 直接丢弃。
    }
    return { action: 'deny' }
  })

  await window.loadURL(appUrl)
  return window
}

async function waitForRenderer(window: BrowserWindow, timeoutMs = 20_000): Promise<void> {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    try {
      const snapshot = await window.webContents.executeJavaScript(
        `(() => ({
          title: document.title,
          text: (document.getElementById('root')?.innerText || '').trim(),
        }))()`,
      ) as { title?: string; text?: string }
      if (snapshot.title === APP_NAME && Boolean(snapshot.text?.length)) {
        return
      }
    } catch {
      // 页面仍可能在首次加载或路由切换，继续等待。
    }
    await new Promise((resolve) => setTimeout(resolve, 250))
  }
  throw new Error('桌面窗口未在限定时间内渲染出应用界面')
}

async function showStartupError(error: unknown): Promise<void> {
  const message = error instanceof Error ? error.message : String(error)
  const recentLogs = runtime?.failureLogs().recentLogs.slice(-8).join('\n') ?? ''
  const logsDir = runtime
    ? path.dirname(path.join(resolveDataDir(), 'logs', 'backend.log'))
    : path.join(resolveDataDir(), 'logs')
  const detail = [
    `无法启动 AccOps：${message}`,
    logsDir ? `日志目录：${logsDir}` : '',
    recentLogs ? `最近日志：\n${recentLogs}` : '',
  ].filter(Boolean).join('\n\n')
  splashWindow?.close()
  await dialog.showMessageBox({
    type: 'error',
    title: `${APP_NAME} 启动失败`,
    message: '本机服务未能正常启动',
    detail,
    buttons: ['退出'],
    defaultId: 0,
  })
}

function installLifecycle(): void {
  app.on('activate', () => {
    if (mainWindow) {
      mainWindow.show()
      return
    }
    if (runtime?.isRunning && runtime.url) {
      void createMainWindow(runtime.url)
    }
  })

  app.on('before-quit', (event) => {
    if (shutdownComplete || !runtime) {
      return
    }
    event.preventDefault()
    if (shutdownStarted) {
      return
    }
    shutdownStarted = true
    quitting = true
    void runtime.stop().finally(() => {
      shutdownComplete = true
      quitting = false
      app.quit()
    })
  })
}

async function boot(): Promise<void> {
  const dataDir = DESKTOP_DATA_DIR

  const config = resolveDesktopRuntimeConfig({
    packaged: app.isPackaged,
    resourcesPath: app.isPackaged
      ? path.join(process.execPath, '..', '..', 'Resources')
      : undefined,
    appPath: app.getAppPath(),
    dataDir,
    env: process.env,
  })
  runtime = new DesktopRuntime(config)

  if (!SMOKE_TEST) {
    createSplashWindow()
  }
  try {
    const appUrl = await runtime.start()
    if (SMOKE_TEST) {
      const response = await fetch(`${appUrl}/api/v1/environment/status`, {
        signal: AbortSignal.timeout(5000),
      })
      if (!response.ok) {
        throw new Error(`桌面 smoke test 状态接口返回 HTTP ${response.status}`)
      }
      const payload = await response.json() as { ready?: boolean; desktop?: boolean }
      if (payload.ready !== true || payload.desktop !== true) {
        throw new Error(`桌面 smoke test 状态异常：${JSON.stringify(payload)}`)
      }
      const smokeWindow = await createMainWindow(appUrl, false)
      await waitForRenderer(smokeWindow)
      smokeWindow.destroy()
      console.log(`ACCOPS_DESKTOP_READY ${appUrl}`)
      await runtime.stop()
      runtime = null
      app.exit(0)
      return
    }
    await createMainWindow(appUrl)
  } catch (error) {
    await runtime?.stop().catch(() => undefined)
    if (SMOKE_TEST) {
      console.error(error)
      app.exit(1)
      return
    }
    await showStartupError(error)
    runtime = null
    app.exit(1)
  }
}

app.setName(APP_NAME)
prepareApplicationPaths()

const lockAcquired = app.requestSingleInstanceLock()
if (!lockAcquired) {
  app.quit()
} else {
  app.on('second-instance', () => {
    if (mainWindow?.isMinimized()) {
      mainWindow.restore()
    }
    mainWindow?.show()
    mainWindow?.focus()
  })
  installLifecycle()
  void app.whenReady().then(async () => {
    setupApplicationMenu()
    await boot()
  })
}

process.on('uncaughtException', (error) => {
  console.error('[desktop] 未捕获异常', error)
  if (!quitting) {
    quitting = true
    void runtime?.stop().catch(() => undefined).finally(() => app.exit(1))
  }
})
