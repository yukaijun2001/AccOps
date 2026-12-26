import {
  Alert,
  App,
  Button,
  Drawer,
  Empty,
  Flex,
  Progress,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
  theme as antTheme,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'
import {
  CheckCircleOutlined,
  ClockCircleOutlined,
  CloseCircleOutlined,
  CopyOutlined,
  DesktopOutlined,
  DownloadOutlined,
  EyeInvisibleOutlined,
  EyeOutlined,
  LoadingOutlined,
  ReloadOutlined,
  SafetyCertificateOutlined,
  StopOutlined,
} from '@ant-design/icons'
import { useMemo, useState } from 'react'

import type {
  PasswordBatchItem,
  PasswordBatchSnapshot,
} from '@/api/automation'
import { formatAutomationErrorBadge } from '@/types/automation'

import {
  downloadPasswordResultsTxt,
  formatSuccessfulPasswordsTxt,
} from './passwordUtils'

const { Text } = Typography

interface PasswordBatchProgressDrawerProps {
  open: boolean
  batch: PasswordBatchSnapshot | null
  cancelling?: boolean
  retrying?: boolean
  readyToResume?: Set<number>
  onClose: () => void
  onCancelBatch: (batchId: string) => void
  onRetryFailed: (items: PasswordBatchItem[]) => void
  onOpenRemoteDesktop: (item: PasswordBatchItem) => void
}

function renderBatchStatusTag(status: PasswordBatchSnapshot['status']) {
  switch (status) {
    case 'running':
      return (
        <Tag color="processing" icon={<LoadingOutlined />} style={{ margin: 0 }}>
          执行中
        </Tag>
      )
    case 'completed':
      return (
        <Tag color="success" icon={<CheckCircleOutlined />} style={{ margin: 0 }}>
          全部完成
        </Tag>
      )
    case 'partial':
      return (
        <Tag color="warning" style={{ margin: 0 }}>
          部分成功
        </Tag>
      )
    case 'cancelled':
      return (
        <Tag color="default" icon={<StopOutlined />} style={{ margin: 0 }}>
          已取消
        </Tag>
      )
    default:
      return (
        <Tag color="error" icon={<CloseCircleOutlined />} style={{ margin: 0 }}>
          执行失败
        </Tag>
      )
  }
}

function renderItemStatusTag(status: PasswordBatchItem['status']) {
  switch (status) {
    case 'running':
      return (
        <Tag color="processing" icon={<LoadingOutlined />} style={{ margin: 0 }}>
          改密中
        </Tag>
      )
    case 'success':
      return (
        <Tag color="success" icon={<CheckCircleOutlined />} style={{ margin: 0 }}>
          成功
        </Tag>
      )
    case 'failed':
      return (
        <Tag color="error" icon={<CloseCircleOutlined />} style={{ margin: 0 }}>
          失败
        </Tag>
      )
    case 'cancelled':
      return (
        <Tag color="default" icon={<StopOutlined />} style={{ margin: 0 }}>
          已取消
        </Tag>
      )
    default:
      return (
        <Tag color="default" icon={<ClockCircleOutlined />} style={{ margin: 0 }}>
          等待中
        </Tag>
      )
  }
}

function modeLabel(mode: PasswordBatchSnapshot['mode'], length: number): string {
  if (mode === 'random_each') return `独立随机 · ${length} 位`
  if (mode === 'random_shared') return `统一随机 · ${length} 位`
  return `手动指定 · ${length} 位`
}

export function PasswordBatchProgressDrawer({
  open,
  batch,
  cancelling = false,
  retrying = false,
  readyToResume,
  onClose,
  onCancelBatch,
  onRetryFailed,
  onOpenRemoteDesktop,
}: PasswordBatchProgressDrawerProps) {
  const { message: msg } = App.useApp()
  const { token } = antTheme.useToken()
  const [showPasswords, setShowPasswords] = useState(true)
  const [selectedAccountId, setSelectedAccountId] = useState<number | null>(null)

  const activeLogItem = useMemo<PasswordBatchItem | null>(() => {
    if (!batch || batch.items.length === 0) return null
    if (selectedAccountId !== null) {
      const found = batch.items.find((i) => i.account_id === selectedAccountId)
      if (found) return found
    }
    if (batch.active_account_id !== null) {
      const running = batch.items.find((i) => i.account_id === batch.active_account_id)
      if (running) return running
    }
    return batch.items[batch.items.length - 1] ?? null
  }, [batch, selectedAccountId])

  const failedItems = useMemo(
    () => (batch?.items ?? []).filter((item) => item.status === 'failed'),
    [batch?.items],
  )
  const manualItems = useMemo(
    () => (batch?.items ?? []).filter((item) => item.status === 'failed' && item.needs_manual),
    [batch?.items],
  )
  const readyManualCount = manualItems.filter((item) => readyToResume?.has(item.account_id)).length
  const pendingManualCount = manualItems.length - readyManualCount

  const succeededCount = batch?.success_count ?? 0
  const percent = batch && batch.total > 0
    ? Math.round((batch.completed_count / batch.total) * 100)
    : 0

  const copyText = (text: string, label: string) => {
    void navigator.clipboard.writeText(text).then(
      () => msg.success(`${label}已复制`),
      () => msg.error('复制失败，请检查浏览器剪贴板权限'),
    )
  }

  const handleCopyAllSucceeded = () => {
    if (!batch) return
    const txt = formatSuccessfulPasswordsTxt(batch.items)
    if (!txt) {
      msg.warning('暂无已修改成功的密码')
      return
    }
    copyText(txt, `已成功修改的 ${succeededCount} 条账号密码`)
  }

  const handleExportSucceeded = () => {
    if (!batch) return
    const exported = downloadPasswordResultsTxt(batch.items)
    if (exported === 0) {
      msg.warning('暂无已修改成功的密码可导出')
      return
    }
    msg.success(`已导出 ${exported} 条新密码记录`)
  }

  const columns: ColumnsType<PasswordBatchItem> = [
    {
      title: '账号',
      dataIndex: 'email',
      key: 'email',
      width: 200,
      ellipsis: true,
      render: (email: string) => (
        <Text style={{ fontSize: 12.5 }} ellipsis title={email}>
          {email}
        </Text>
      ),
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 86,
      render: (status: PasswordBatchItem['status']) => renderItemStatusTag(status),
    },
    {
      title: '新密码',
      dataIndex: 'new_password',
      key: 'new_password',
      width: 190,
      render: (pwd: string, record) => {
        if (record.status !== 'success' || !pwd) {
          return <Text type="secondary" style={{ fontSize: 12 }}>-</Text>
        }
        return (
          <Flex align="center" gap={4}>
            <Text
              style={{
                fontFamily: "'SF Mono', Consolas, monospace",
                fontSize: 12,
                maxWidth: 140,
              }}
              ellipsis
              title={showPasswords ? pwd : '点击显示'}
            >
              {showPasswords ? pwd : '•'.repeat(Math.min(pwd.length, 12))}
            </Text>
            <Tooltip title="复制新密码">
              <Button
                type="text"
                size="small"
                icon={<CopyOutlined style={{ color: '#1677ff', fontSize: 12 }} />}
                onClick={(e) => {
                  e.stopPropagation()
                  copyText(pwd, '新密码')
                }}
              />
            </Tooltip>
          </Flex>
        )
      },
    },
    {
      title: '结果 / 操作',
      key: 'detail',
      render: (_, record) => {
        const badge = formatAutomationErrorBadge(record.error_code)
        const latestStep = record.steps.length > 0 ? record.steps[record.steps.length - 1] : null
        const needsManual = record.status === 'failed' && record.needs_manual
        const isReady = readyToResume?.has(record.account_id) ?? false
        const canOpenManual = needsManual && record.browser_running
        const canRelaunchManual = needsManual && !record.browser_running
        const canRetry = record.status === 'failed' || record.status === 'cancelled'
        return (
          <Flex vertical gap={4}>
            <Flex align="center" gap={6} wrap>
              {(record.status === 'failed' || record.status === 'skipped') && badge ? (
                <Tag
                  color={record.status === 'skipped' ? 'gold' : record.needs_manual ? 'orange' : 'error'}
                  style={{ margin: 0, fontSize: 11 }}
                >
                  {badge}
                </Tag>
              ) : null}
              {needsManual ? (
                <Tag color={isReady ? 'blue' : 'orange'} style={{ margin: 0, fontSize: 11 }}>
                  {isReady ? '已就绪，可继续改密' : '需人工验证'}
                </Tag>
              ) : null}
              <Text
                type={record.status === 'failed' ? 'danger' : record.status === 'skipped' ? 'warning' : 'secondary'}
                style={{ fontSize: 12 }}
              >
                {record.status === 'running'
                  ? latestStep
                    ? `${latestStep.name}${latestStep.message ? `：${latestStep.message}` : ''}`
                    : '正在准备...'
                  : record.message || (record.status === 'pending' ? '排队等待中' : '')}
              </Text>
            </Flex>
            {(canOpenManual || canRelaunchManual || canRetry || record.browser_running) ? (
              <Space size={6} wrap>
                {canOpenManual ? (
                  <Tooltip title={isReady
                    ? '当前页面已就绪；打开远程桌面后点击「我已完成验证，继续改密」'
                    : '打开远程桌面完成人机验证，然后点击「我已完成验证，继续改密」'}>
                    <Button
                      size="small"
                      type="primary"
                      icon={<SafetyCertificateOutlined />}
                      onClick={(e) => {
                        e.stopPropagation()
                        onOpenRemoteDesktop(record)
                      }}
                    >
                      {isReady ? '继续改密' : '人工验证'}
                    </Button>
                  </Tooltip>
                ) : record.browser_running ? (
                  <Button
                    size="small"
                    icon={<DesktopOutlined />}
                    onClick={(e) => {
                      e.stopPropagation()
                      onOpenRemoteDesktop(record)
                    }}
                  >
                    远程桌面
                  </Button>
                ) : null}
                {canRelaunchManual ? (
                  <Tooltip title="浏览器已关闭，点击重新拉起并进入人机验证页面">
                    <Button
                      size="small"
                      type="primary"
                      icon={<ReloadOutlined />}
                      loading={retrying}
                      onClick={(e) => {
                        e.stopPropagation()
                        onRetryFailed([record])
                      }}
                    >
                      重新打开验证
                    </Button>
                  </Tooltip>
                ) : null}
                {canRetry && !canRelaunchManual ? (
                  <Button
                    size="small"
                    icon={<ReloadOutlined />}
                    loading={retrying}
                    onClick={(e) => {
                      e.stopPropagation()
                      onRetryFailed([record])
                    }}
                  >
                    {record.status === 'cancelled' ? '重新执行' : '重试'}
                  </Button>
                ) : null}
              </Space>
            ) : null}
          </Flex>
        )
      },
    },
  ]

  return (
    <Drawer
      open={open}
      onClose={onClose}
      width={760}
      title={
        <Flex align="center" gap={8} wrap>
          <span>修改密码进度与结果</span>
          {batch ? renderBatchStatusTag(batch.status) : null}
          {batch ? (
            <Tag color="purple" style={{ margin: 0, fontSize: 11 }}>
              {modeLabel(batch.mode, batch.password_length)}
            </Tag>
          ) : null}
        </Flex>
      }
      extra={
        batch?.status === 'running' ? (
          <Button
            danger
            size="small"
            icon={<StopOutlined />}
            loading={cancelling}
            onClick={() => onCancelBatch(batch.batch_id)}
          >
            停止任务
          </Button>
        ) : null
      }
    >
      {!batch ? (
        <Empty description="暂无改密任务记录" style={{ marginTop: 80 }} />
      ) : (
        <Flex vertical gap={14} style={{ height: '100%' }}>
          {/* 汇总进度条 */}
          <div
            style={{
              padding: '12px 14px',
              borderRadius: 8,
              background: token.colorFillAlter,
              border: `1px solid ${token.colorBorderSecondary}`,
            }}
          >
            <Flex justify="space-between" align="center" wrap gap={8} style={{ marginBottom: 6 }}>
              <Space size={12} wrap>
                <Text strong>
                  进度 {batch.completed_count} / {batch.total}
                </Text>
                <Tag color="success" style={{ margin: 0 }}>成功 {batch.success_count}</Tag>
                {batch.status === 'running' && batch.running_count > 0 ? (
                  <Tag color="processing" style={{ margin: 0 }}>
                    并行执行中 {batch.running_count}
                  </Tag>
                ) : null}
                {batch.failed_count > 0 ? (
                  <Tag color="error" style={{ margin: 0 }}>失败 {batch.failed_count}</Tag>
                ) : null}
                {batch.cancelled_count > 0 ? (
                  <Tag color="default" style={{ margin: 0 }}>已取消 {batch.cancelled_count}</Tag>
                ) : null}
                {batch.skipped_count > 0 ? (
                  <Tag color="gold" style={{ margin: 0 }}>废弃号 {batch.skipped_count}</Tag>
                ) : null}
              </Space>
              <Text type="secondary" style={{ fontSize: 12 }}>
                关闭此面板不会中断后台执行，刷新页面后可继续查看
              </Text>
            </Flex>
            <Progress
              percent={percent}
              status={
                batch.status === 'running'
                  ? 'active'
                  : batch.failed_count > 0 && batch.success_count === 0
                    ? 'exception'
                    : batch.status === 'completed'
                      ? 'success'
                      : 'normal'
              }
              size="small"
            />
          </div>

          {manualItems.length > 0 ? (
            <Alert
              type="warning"
              showIcon
              title={pendingManualCount > 0
                ? `${pendingManualCount} 个账号仍需人工验证${readyManualCount > 0 ? `，${readyManualCount} 个账号已就绪可继续` : ''}`
                : `${readyManualCount} 个账号已登录就绪，可以继续执行`}
              description={
                <span>
                  {pendingManualCount > 0
                    ? '点击对应行的「人工验证」打开远程桌面，完成验证后点击「我已完成验证，继续改密」；已显示「已就绪」的账号可直接继续。'
                    : '点击对应行的「继续改密」打开远程桌面，再点击右上角的「我已完成验证，继续改密」即可从当前页面继续。'}
                  {batch.status === 'running' ? ' 验证期间其他账号会继续并行执行，不会被打断。' : ''}
                </span>
              }
            />
          ) : null}

          {/* 快捷操作栏 */}
          <Flex justify="space-between" align="center" wrap gap={8}>
            <Space size={8} wrap>
              <Button
                size="small"
                icon={showPasswords ? <EyeInvisibleOutlined /> : <EyeOutlined />}
                onClick={() => setShowPasswords((v) => !v)}
              >
                {showPasswords ? '隐藏新密码' : '显示新密码'}
              </Button>
              <Button
                size="small"
                icon={<CopyOutlined />}
                disabled={succeededCount === 0}
                onClick={handleCopyAllSucceeded}
              >
                复制成功的新密码 ({succeededCount})
              </Button>
              <Button
                size="small"
                icon={<DownloadOutlined />}
                disabled={succeededCount === 0}
                onClick={handleExportSucceeded}
              >
                导出 .txt
              </Button>
            </Space>
            {batch.status !== 'running' && failedItems.length > 0 ? (
              <Button
                size="small"
                type="primary"
                ghost
                icon={<ReloadOutlined />}
                loading={retrying}
                onClick={() => onRetryFailed(failedItems)}
              >
                重试全部失败 ({failedItems.length})
              </Button>
            ) : null}
          </Flex>

          {/* 每账号明细表 */}
          <Table<PasswordBatchItem>
            size="small"
            rowKey="account_id"
            dataSource={batch.items}
            columns={columns}
            pagination={false}
            scroll={{ y: 280 }}
            onRow={(record) => ({
              onClick: () => setSelectedAccountId(record.account_id),
              style: {
                cursor: 'pointer',
                background:
                  activeLogItem?.account_id === record.account_id
                    ? token.colorPrimaryBg
                    : undefined,
              },
            })}
          />

          {/* 当前选中/运行中账号的步骤日志 */}
          <div
            style={{
              flex: 1,
              minHeight: 160,
              display: 'flex',
              flexDirection: 'column',
              border: `1px solid ${token.colorBorderSecondary}`,
              borderRadius: 8,
              background: token.colorBgContainer,
              overflow: 'hidden',
            }}
          >
            <div
              style={{
                padding: '6px 12px',
                borderBottom: `1px solid ${token.colorBorderSecondary}`,
                background: token.colorFillAlter,
              }}
            >
              <Text strong style={{ fontSize: 12 }}>
                实时步骤日志
                {activeLogItem ? ` · ${activeLogItem.email}` : ''}
              </Text>
            </div>
            <div
              style={{
                flex: 1,
                overflowY: 'auto',
                padding: '8px 12px',
                fontFamily: "'SF Mono', Consolas, monospace",
                fontSize: 12,
                lineHeight: '20px',
              }}
            >
              {activeLogItem && activeLogItem.steps.length > 0 ? (
                activeLogItem.steps.map((step, index) => (
                  <div key={`${step.name}-${index}`} style={{ marginBottom: 2 }}>
                    <span
                      style={{
                        color:
                          step.status === 'fail'
                            ? '#ff4d4f'
                            : step.status === 'ok'
                              ? '#52c41a'
                              : step.status === 'skip'
                                ? '#faad14'
                                : token.colorText,
                        fontWeight: 500,
                      }}
                    >
                      {step.name}
                    </span>
                    {step.message ? (
                      <span style={{ color: token.colorTextTertiary, marginLeft: 8 }}>
                        {step.message}
                      </span>
                    ) : null}
                    {step.duration_ms ? (
                      <span style={{ color: token.colorTextQuaternary, marginLeft: 6 }}>
                        ({step.duration_ms}ms)
                      </span>
                    ) : null}
                  </div>
                ))
              ) : (
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {activeLogItem?.status === 'pending' ? '排队等待执行...' : '暂无步骤日志'}
                </Text>
              )}
            </div>
          </div>
        </Flex>
      )}
    </Drawer>
  )
}
