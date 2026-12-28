import { useEffect, useState } from 'react'
import { App as AntApp, Button, Tooltip } from 'antd'
import { ReloadOutlined } from '@ant-design/icons'

import type { DesktopUpdateState } from './desktopUpdaterTypes'
import { formatDesktopVersion } from './desktopVersion'
import './DesktopVersionControl.css'

type DesktopUpdaterApi = NonNullable<Window['accopsDesktop']>['updater']

function DesktopVersionControl() {
  const { message } = AntApp.useApp()
  const [api] = useState<DesktopUpdaterApi | undefined>(
    () => (typeof window !== 'undefined' ? window.accopsDesktop?.updater : undefined),
  )
  const [state, setState] = useState<DesktopUpdateState | null>(null)
  const [checking, setChecking] = useState(false)

  useEffect(() => {
    if (!api) return undefined
    let active = true
    let receivedStateEvent = false
    const unsubscribe = api.onState((next) => {
      receivedStateEvent = true
      if (active) setState(next)
    })
    void api.getState()
      .then((next) => {
        if (active && !receivedStateEvent) setState(next)
      })
      .catch(() => undefined)
    return () => {
      active = false
      unsubscribe()
    }
  }, [api])

  if (!api) return null

  const version = formatDesktopVersion(state?.currentVersion)
  const busy = checking || state?.status === 'checking' || state?.status === 'downloading'

  const handleCheck = async () => {
    if (busy) return
    setChecking(true)
    try {
      const next = await api.check()
      if (next.status === 'available') {
        message.info(`发现新版本 ${formatDesktopVersion(next.availableVersion)}，可使用上方提示下载。`)
      } else if (next.status === 'not-available') {
        message.success(`当前已是最新版本 ${formatDesktopVersion(next.currentVersion)}`)
      } else if (next.status === 'downloaded') {
        message.info('更新已下载，请使用上方的“重启并安装”。')
      } else if (next.status === 'error') {
        message.error(next.message || '检查更新失败，请稍后重试。')
      } else if (next.status === 'disabled') {
        message.warning(next.message || '当前客户端未启用自动更新。')
      }
    } catch (error: unknown) {
      message.error(error instanceof Error ? error.message : '检查更新失败，请稍后重试。')
    } finally {
      setChecking(false)
    }
  }

  return (
    <div className="desktop-version-control" aria-label="客户端版本与更新">
      <Tooltip title={`当前客户端版本 ${version}`}>
        <span className="desktop-version-chip" aria-label={`当前客户端版本 ${version}`}>
          {version}
        </span>
      </Tooltip>
      <Tooltip title={state?.message || '检查 GitHub Release 中是否有新版本'}>
        <Button
          type="text"
          icon={<ReloadOutlined />}
          loading={busy}
          onClick={() => void handleCheck()}
          aria-label="检查更新"
        >
          <span className="header-action-text">{busy ? '正在检查' : '检查更新'}</span>
        </Button>
      </Tooltip>
    </div>
  )
}

export default DesktopVersionControl
