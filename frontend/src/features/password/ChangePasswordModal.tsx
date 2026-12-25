import {
  Alert,
  App,
  Button,
  Checkbox,
  Flex,
  Input,
  InputNumber,
  Modal,
  Radio,
  Segmented,
  Slider,
  Space,
  Tag,
  Tooltip,
  Typography,
  theme as antTheme,
} from 'antd'
import {
  CopyOutlined,
  KeyOutlined,
  LockOutlined,
  ReloadOutlined,
  SafetyOutlined,
} from '@ant-design/icons'
import { useMemo, useState } from 'react'

import {
  startPasswordBatch,
  type PasswordBatchSnapshot,
  type PasswordChangeMode,
} from '@/api/automation'
import type { Account } from '@/types'
import { getErrorMessage } from '@/utils/http'

import {
  PASSWORD_DEFAULT_LENGTH,
  PASSWORD_MAX_LENGTH,
  PASSWORD_MIN_LENGTH,
  PASSWORD_QUICK_LENGTHS,
  clampPasswordLength,
  generateRandomPassword,
  validateCustomPassword,
} from './passwordUtils'

const { Text } = Typography

type InputMethod = 'random' | 'custom'
type BatchRandomStrategy = 'random_each' | 'random_shared'

interface ChangePasswordModalProps {
  open: boolean
  targets: Account[]
  onClose: () => void
  onStarted: (batch: PasswordBatchSnapshot) => void
}

export function ChangePasswordModal({
  open,
  targets,
  onClose,
  onStarted,
}: ChangePasswordModalProps) {
  const { message: msg } = App.useApp()
  const { token } = antTheme.useToken()

  const [method, setMethod] = useState<InputMethod>('random')
  const [batchStrategy, setBatchStrategy] = useState<BatchRandomStrategy>('random_each')
  const [length, setLength] = useState<number>(PASSWORD_DEFAULT_LENGTH)
  const [previewPassword, setPreviewPassword] = useState<string>(() =>
    generateRandomPassword(PASSWORD_DEFAULT_LENGTH),
  )
  const [customPassword, setCustomPassword] = useState<string>('')
  const [autoCloseBrowser, setAutoCloseBrowser] = useState<boolean>(true)
  const [submitting, setSubmitting] = useState<boolean>(false)
  const [submitError, setSubmitError] = useState<string>('')

  const isBatch = targets.length > 1
  const singleAccount = targets.length === 1 ? targets[0] : null

  // 确保预览密码始终与当前调节的位数一致
  const displayedPreview = useMemo(() => {
    if (previewPassword.length === length) return previewPassword
    return generateRandomPassword(length, singleAccount?.password ?? '')
  }, [length, previewPassword, singleAccount?.password])

  const handleLengthChange = (nextRaw: number | null) => {
    if (nextRaw === null) return
    const clamped = clampPasswordLength(nextRaw)
    setLength(clamped)
    setPreviewPassword(generateRandomPassword(clamped, singleAccount?.password ?? ''))
    setSubmitError('')
  }

  const handleRegenerate = () => {
    const next = generateRandomPassword(length, singleAccount?.password ?? '')
    setPreviewPassword(next)
    setSubmitError('')
  }

  const handleCopyPreview = () => {
    void navigator.clipboard.writeText(displayedPreview).then(
      () => msg.success('随机密码已复制'),
      () => msg.error('复制失败，请检查浏览器剪贴板权限'),
    )
  }

  const handleFillRandomIntoCustom = () => {
    const next = generateRandomPassword(length, singleAccount?.password ?? '')
    setCustomPassword(next)
    setSubmitError('')
  }

  const handleSubmit = async () => {
    if (targets.length === 0 || submitting) return
    setSubmitError('')

    let resolvedMode: PasswordChangeMode
    let resolvedPassword = ''

    if (method === 'custom') {
      const checked = validateCustomPassword(
        customPassword,
        singleAccount?.password ?? '',
      )
      if (!checked.ok) {
        setSubmitError(checked.message)
        return
      }
      resolvedMode = 'custom'
      resolvedPassword = checked.value
    } else if (!isBatch) {
      // 单次随机模式所见即所得：使用当前预览生成的随机密码（已避开当前密码）
      resolvedMode = 'random_shared'
      resolvedPassword = displayedPreview
    } else if (batchStrategy === 'random_shared') {
      resolvedMode = 'random_shared'
      resolvedPassword = displayedPreview
    } else {
      resolvedMode = 'random_each'
    }

    setSubmitting(true)
    try {
      const { data } = await startPasswordBatch({
        account_ids: targets.map((a) => a.id),
        mode: resolvedMode,
        length,
        new_password: resolvedPassword || undefined,
        auto_close_browser: autoCloseBrowser,
      })
      msg.success(
        isBatch
          ? `已启动批量改密任务（共 ${data.total} 个账号）`
          : `已开始为 ${targets[0].email} 修改密码`,
      )
      onStarted(data)
      onClose()
    } catch (error: unknown) {
      setSubmitError(getErrorMessage(error, '启动改密任务失败'))
    } finally {
      setSubmitting(false)
    }
  }

  const previewAccounts = targets.slice(0, 8)
  const hiddenAccountCount = Math.max(0, targets.length - previewAccounts.length)

  return (
    <Modal
      open={open}
      title={
        <Flex align="center" gap={8}>
          <SafetyOutlined style={{ color: '#722ed1' }} />
          <span>
            {isBatch
              ? `批量修改 Google 密码（已选 ${targets.length} 个账号）`
              : singleAccount
                ? `修改 Google 密码 · ${singleAccount.email}`
                : '修改 Google 密码'}
          </span>
        </Flex>
      }
      onCancel={() => {
        if (!submitting) onClose()
      }}
      closable={!submitting}
      maskClosable={!submitting}
      width={600}
      destroyOnHidden
      footer={[
        <Button key="cancel" onClick={onClose} disabled={submitting}>
          取消
        </Button>,
        <Button
          key="submit"
          type="primary"
          icon={<LockOutlined />}
          loading={submitting}
          disabled={targets.length === 0}
          onClick={() => void handleSubmit()}
        >
          {isBatch ? `开始批量改密 (${targets.length})` : '开始修改密码'}
        </Button>,
      ]}
    >
      <Flex vertical gap={16} style={{ marginTop: 12 }}>
        <Alert
          type="info"
          showIcon
          title="仅在 Google 确认改密成功后才会更新本地密码"
          description="未启动的浏览器会自动拉起并复用登录态；进入改密页触发 Verify it's you 时会自动提交 2FA 验证码或当前密码，失败绝不覆盖原密码。若仍触发人机验证，会保留浏览器并可在进度面板点击「人工验证」打开远程桌面处理。"
        />

        {/* 目标账号摘要 */}
        {isBatch ? (
          <div
            style={{
              padding: '8px 12px',
              borderRadius: 6,
              background: token.colorFillAlter,
              border: `1px solid ${token.colorBorderSecondary}`,
            }}
          >
            <Text type="secondary" style={{ fontSize: 12, display: 'block', marginBottom: 6 }}>
              将并行修改以下 {targets.length} 个账号（浏览器并发默认无上限，可在系统设置按需限流；触发人机验证的账号会保留浏览器等待人工处理）：
            </Text>
            <Flex gap={4} wrap>
              {previewAccounts.map((acc) => (
                <Tag key={acc.id} style={{ margin: 0, fontSize: 11 }}>
                  {acc.email}
                </Tag>
              ))}
              {hiddenAccountCount > 0 ? (
                <Tag color="blue" style={{ margin: 0, fontSize: 11 }}>
                  +{hiddenAccountCount} 个账号
                </Tag>
              ) : null}
            </Flex>
          </div>
        ) : null}

        {/* 改密方式切换 */}
        <div>
          <Text strong style={{ display: 'block', marginBottom: 8, fontSize: 13 }}>
            新密码设置方式
          </Text>
          <Segmented
            block
            value={method}
            onChange={(val) => {
              setMethod(val as InputMethod)
              setSubmitError('')
            }}
            options={[
              { label: '随机生成密码（推荐）', value: 'random' },
              { label: '手动指定密码', value: 'custom' },
            ]}
          />
        </div>

        {method === 'random' ? (
          <Flex
            vertical
            gap={14}
            style={{
              padding: 14,
              borderRadius: 8,
              background: token.colorFillAlter,
              border: `1px solid ${token.colorBorderSecondary}`,
            }}
          >
            <Flex justify="space-between" align="center" wrap gap={8}>
              <Text strong style={{ fontSize: 13 }}>
                密码位数调节
              </Text>
              <Tag color="purple" style={{ margin: 0, fontSize: 11 }}>
                随机大小写字母 (A-Z / a-z) + 数字 (0-9)
              </Tag>
            </Flex>

            <Flex align="center" gap={12}>
              <div style={{ flex: 1 }}>
                <Slider
                  min={PASSWORD_MIN_LENGTH}
                  max={PASSWORD_MAX_LENGTH}
                  value={length}
                  onChange={(val) => handleLengthChange(val)}
                  tooltip={{ formatter: (val) => `${val} 位` }}
                />
              </div>
              <InputNumber
                min={PASSWORD_MIN_LENGTH}
                max={PASSWORD_MAX_LENGTH}
                value={length}
                onChange={handleLengthChange}
                addonAfter="位"
                style={{ width: 108 }}
                aria-label="密码位数"
              />
            </Flex>

            <Flex gap={6} wrap align="center">
              <Text type="secondary" style={{ fontSize: 12 }}>
                常用位数：
              </Text>
              {PASSWORD_QUICK_LENGTHS.map((preset) => (
                <Button
                  key={preset}
                  size="small"
                  type={length === preset ? 'primary' : 'default'}
                  ghost={length === preset}
                  onClick={() => handleLengthChange(preset)}
                >
                  {preset} 位
                </Button>
              ))}
            </Flex>

            {isBatch ? (
              <div>
                <Text strong style={{ display: 'block', marginBottom: 6, fontSize: 12.5 }}>
                  批量密码分配方式
                </Text>
                <Radio.Group
                  value={batchStrategy}
                  onChange={(e) => {
                    setBatchStrategy(e.target.value as BatchRandomStrategy)
                    setSubmitError('')
                  }}
                >
                  <Flex vertical gap={6}>
                    <Radio value="random_each">
                      每个账号独立随机生成（推荐，各账号密码互不相同）
                    </Radio>
                    <Radio value="random_shared">
                      所有选中账号统一修改为下方同一随机密码
                    </Radio>
                  </Flex>
                </Radio.Group>
              </div>
            ) : null}

            {/* 实时预览区 */}
            <div
              style={{
                padding: '10px 12px',
                borderRadius: 6,
                background: token.colorBgContainer,
                border: `1px solid ${token.colorBorderSecondary}`,
              }}
            >
              <Flex justify="space-between" align="center" gap={8} wrap>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {isBatch && batchStrategy === 'random_each'
                    ? `随机密码格式示例（执行时为每个账号单独生成 ${length} 位）：`
                    : `本次将修改为此 ${length} 位随机密码：`}
                </Text>
                <Space size={4}>
                  <Tooltip title="重新生成">
                    <Button
                      size="small"
                      type="text"
                      icon={<ReloadOutlined />}
                      onClick={handleRegenerate}
                    >
                      换一个
                    </Button>
                  </Tooltip>
                  {!(isBatch && batchStrategy === 'random_each') ? (
                    <Tooltip title="复制密码">
                      <Button
                        size="small"
                        type="text"
                        icon={<CopyOutlined />}
                        onClick={handleCopyPreview}
                      >
                        复制
                      </Button>
                    </Tooltip>
                  ) : null}
                </Space>
              </Flex>
              <div
                style={{
                  marginTop: 6,
                  fontFamily: "'SF Mono', Consolas, monospace",
                  fontSize: 15,
                  fontWeight: 600,
                  letterSpacing: 0.6,
                  wordBreak: 'break-all',
                  color: token.colorText,
                }}
              >
                {displayedPreview}
              </div>
            </div>
          </Flex>
        ) : (
          <Flex
            vertical
            gap={10}
            style={{
              padding: 14,
              borderRadius: 8,
              background: token.colorFillAlter,
              border: `1px solid ${token.colorBorderSecondary}`,
            }}
          >
            <Flex justify="space-between" align="center">
              <Text strong style={{ fontSize: 13 }}>
                输入指定新密码
              </Text>
              <Button
                size="small"
                type="link"
                icon={<KeyOutlined />}
                onClick={handleFillRandomIntoCustom}
                style={{ padding: 0 }}
              >
                按 {length} 位随机填入
              </Button>
            </Flex>
            <Input.Password
              value={customPassword}
              onChange={(e) => {
                setCustomPassword(e.target.value)
                setSubmitError('')
              }}
              placeholder={`请输入至少 ${PASSWORD_MIN_LENGTH} 位新密码（不含首尾空格）`}
              autoComplete="new-password"
              maxLength={100}
              style={{ fontFamily: "'SF Mono', Consolas, monospace" }}
            />
            <Text type="secondary" style={{ fontSize: 12 }}>
              当前长度：{customPassword.length} 位（Google 要求至少 8 位）
              {isBatch ? ' · 选中账号将全部修改为此密码' : ''}
            </Text>
          </Flex>
        )}

        <Checkbox
          checked={autoCloseBrowser}
          onChange={(e) => setAutoCloseBrowser(e.target.checked)}
        >
          <Text style={{ fontSize: 12.5 }}>
            完成后自动关闭本次新启动的浏览器
          </Text>
          <Text type="secondary" style={{ fontSize: 11.5, marginLeft: 6 }}>
            （原本已运行的浏览器保持打开；遇人机验证会保留本次启动的浏览器，便于通过远程桌面人工处理）
          </Text>
        </Checkbox>

        {submitError ? <Alert type="error" showIcon title={submitError} /> : null}
      </Flex>
    </Modal>
  )
}
