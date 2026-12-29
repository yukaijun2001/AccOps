import { Button, Flex, Space, Tag, Tooltip, Typography } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import {
  CopyOutlined,
  CreditCardOutlined,
  CrownOutlined,
  DeleteOutlined,
  DesktopOutlined,
  DownloadOutlined,
  EditOutlined,
  GlobalOutlined,
  LoadingOutlined,
  LockOutlined,
  LoginOutlined,
  LogoutOutlined,
  PoweroffOutlined,
  SafetyOutlined,
  ShareAltOutlined,
  WarningOutlined,
} from '@ant-design/icons'

import type { Account } from '@/types'
import type { AccountOpState } from '@/types/automation'
import { AccountOperationProgress } from '@/features/automation/AccountOperationProgress'
import { browserActionHint } from '@/features/browser/runtime'
import { FamilyCell } from '@/features/family/FamilyCell'
import {
  type AccountTableRow,
  getEmailPrefix,
  getFamilyGroupAccent,
} from '@/features/family/familyUtils'
import { getAccountRegionMeta } from '@/features/region/regionUtils'
import { getAccountRechargeMeta } from '@/features/recharge/rechargeUtils'
import type { AccountStatus } from '@/constants/accountStatus'
import { AccountStatusSelect } from '@/components/AccountStatusSelect'
import { buildNewPasswordTooltip, formatPasswordChangedTime } from '@/features/password/passwordUtils'
import { maskEmail, maskSecret } from '@/utils/mask'
import { TotpQrIcon } from '@/components/icons/TotpQrIcon'

const { Text } = Typography

// AntD Table size='small' 的 rowSelection 复选框列实测渲染宽度（16px checkbox + 左右各 8px padding）
export const SELECTION_COLUMN_WIDTH = 32

interface CreateAccountTableColumnsOptions {
  activeFamilyGroupId?: number
  browserLoading: Set<number>
  browserRunning: Set<number>
  passwordRunning: Set<number>
  passwordNeedsManual?: Set<number>
  passwordReadyToResume?: Set<number>
  signoutNeedsManual?: Set<number>
  signoutReadyToResume?: Set<number>
  regionLoading: Set<number>
  rechargeLoading: Set<number>
  shareGoogleOneRunning: Set<number>
  statusUpdating: Set<number>
  loginFailHints: Record<number, string>
  opStates: Record<number, AccountOpState>
  masked: boolean
  onChangePassword: (account: Account) => void
  onCheckRegion: (account: Account) => void
  onCheckRecharge: (account: Account) => void
  onCopyFullAccount: (account: Account) => void
  onCopyText: (text: string, label: string) => void
  onCopyTotpCode: (secret: string) => void
  onDelete: (id: number) => void
  onEdit: (account: Account) => void
  onExportAccount: (account: Account) => void
  onFilterFamilyGroup: (groupId: number | null) => void
  onLaunchAndLogin: (account: Account) => void
  onNavigateFamilyGroup: (groupId: number) => void
  onOpenOperationLog: (account: Account) => void
  onOpenRemoteDesktop: (account: Account, hint?: string) => void
  onOpenPasswordManualVerify?: (accountId: number) => void
  onOpenSignoutManualVerify?: (accountId: number) => void
  onRebind2FA: (account: Account) => void
  onSignoutOtherDevices: (account: Account) => void
  onShareGoogleOne: (account: Account) => void
  onStatusChange: (id: number, status: AccountStatus) => void
  onStopBrowser: (accountId: number) => void
}

export function createAccountTableColumns({
  activeFamilyGroupId,
  browserLoading,
  browserRunning,
  passwordRunning,
  passwordNeedsManual,
  passwordReadyToResume,
  signoutNeedsManual,
  signoutReadyToResume,
  regionLoading,
  rechargeLoading,
  shareGoogleOneRunning,
  statusUpdating,
  loginFailHints,
  opStates,
  masked,
  onChangePassword,
  onCheckRegion,
  onCheckRecharge,
  onCopyFullAccount,
  onCopyText,
  onCopyTotpCode,
  onDelete,
  onEdit,
  onExportAccount,
  onFilterFamilyGroup,
  onLaunchAndLogin,
  onNavigateFamilyGroup,
  onOpenOperationLog,
  onOpenRemoteDesktop,
  onOpenPasswordManualVerify,
  onOpenSignoutManualVerify,
  onRebind2FA,
  onSignoutOtherDevices,
  onShareGoogleOne,
  onStatusChange,
  onStopBrowser,
}: CreateAccountTableColumnsOptions): ColumnsType<AccountTableRow> {
  return [
    {
      title: '邮箱',
      dataIndex: 'email',
      key: 'email',
      width: 264,
      ellipsis: true,
      sorter: true,
      render: (email: string, record) => {
        if (record._rowKind === 'group-placeholder') {
          const accent = getFamilyGroupAccent(record.family_group_id)
          const ownerPrefix = getEmailPrefix(record.family_owner_email, masked)
          const ownerLabel = ownerPrefix || record.family_group_name || `家庭组 #${record.family_group_id}`
          return (
            <span className="account-email-cell-inline">
              <span className="account-email-main-row">
                <span className="family-group-dot" style={{ background: accent.dot }} />
                <CrownOutlined style={{ color: '#faad14', fontSize: 12, flexShrink: 0 }} />
                <Text strong style={{ fontSize: 12 }} ellipsis title={`管理 ${ownerLabel}`}>
                  管理 {ownerLabel}
                </Text>
              </span>
              <Text type="secondary" style={{ fontSize: 11, lineHeight: '15px' }}>
                命中 {record._matchedMemberCount ?? 0} 名成员
              </Text>
            </span>
          )
        }

        const displayEmail = masked ? maskEmail(email) : email
        const hasUltra = record.subscription_status === 'ultra'

        return (
          <span className="account-email-cell-inline">
            <span className="account-email-main-row">
              {record._isChildRow ? (
                <span className="account-tree-branch" aria-hidden="true">└</span>
              ) : null}
              <Text
                ellipsis
                title={displayEmail}
                style={{ cursor: 'pointer', fontSize: 13, minWidth: 0 }}
                onClick={() => onCopyText(email, '邮箱')}
              >
                {displayEmail}
              </Text>
            </span>
            {hasUltra ? (
              <span className={`account-email-meta-row${record._isChildRow ? ' is-child' : ''}`}>
                <Tag color="purple" style={{ margin: 0, fontSize: 10, lineHeight: '16px', padding: '0 4px', cursor: 'default', flexShrink: 0 }}>
                  Ultra
                </Tag>
                {record.subscription_expiry ? (
                  <Tag color="default" style={{ margin: 0, fontSize: 10, lineHeight: '16px', padding: '0 4px', cursor: 'default', flexShrink: 0 }}>
                    重置于 {record.subscription_expiry}
                  </Tag>
                ) : null}
              </span>
            ) : null}
          </span>
        )
      },
    },
    {
      title: '新密码',
      dataIndex: 'new_password',
      key: 'new_password',
      width: 156,
      render: (newPassword: string | undefined, record) => {
        if (record._rowKind === 'group-placeholder') return null
        if (!newPassword) {
          return <Text type="secondary" style={{ fontSize: 12 }}>-</Text>
        }
        const displayPassword = masked ? maskSecret(newPassword) : newPassword
        const tip = buildNewPasswordTooltip(record.password_changed_at, masked)
        return (
          <Flex align="center" gap={2} style={{ minWidth: 0 }}>
            <Tooltip title={tip}>
              <Text
                type="success"
                ellipsis
                style={{
                  fontFamily: "'SF Mono', Consolas, monospace",
                  fontSize: 12,
                  cursor: 'pointer',
                  minWidth: 0,
                  flex: 1,
                }}
                onClick={() => onCopyText(newPassword, '新密码')}
              >
                {displayPassword}
              </Text>
            </Tooltip>
            <Tooltip title="复制新密码">
              <Button
                aria-label="复制新密码"
                type="text"
                size="small"
                icon={<CopyOutlined style={{ color: '#1677ff', fontSize: 12 }} />}
                style={{ padding: '0 2px', flexShrink: 0 }}
                onClick={() => onCopyText(newPassword, '新密码')}
              />
            </Tooltip>
          </Flex>
        )
      },
    },
    {
      title: (
        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
          <TotpQrIcon style={{ color: '#13c2c2', fontSize: 13 }} />
          新2fa
        </span>
      ),
      dataIndex: 'new_totp_secret',
      key: 'new_totp_secret',
      width: 172,
      render: (newTotpSecret: string | undefined, record) => {
        if (record._rowKind === 'group-placeholder') return null
        if (!newTotpSecret) {
          return <Text type="secondary" style={{ fontSize: 12 }}>-</Text>
        }
        const displaySecret = masked ? maskSecret(newTotpSecret) : newTotpSecret
        const timeStr = formatPasswordChangedTime(record.totp_secret_changed_at)
        const actionTip = masked ? '点击复制真实新2fa' : '点击复制新2fa'
        const tip = timeStr ? `${actionTip} · 换绑于 ${timeStr}` : actionTip
        return (
          <Flex align="center" gap={2} style={{ minWidth: 0 }}>
            <Tooltip title={tip}>
              <Text
                ellipsis
                style={{
                  fontFamily: "'SF Mono', Consolas, monospace",
                  fontSize: 12,
                  color: '#13c2c2',
                  cursor: 'pointer',
                  minWidth: 0,
                  flex: 1,
                }}
                onClick={() => onCopyText(newTotpSecret, '新2fa')}
              >
                {displaySecret}
              </Text>
            </Tooltip>
            <Tooltip title="复制新2fa">
              <Button
                aria-label="复制新2fa"
                type="text"
                size="small"
                icon={<CopyOutlined style={{ color: '#13c2c2', fontSize: 12 }} />}
                style={{ padding: '0 2px', flexShrink: 0 }}
                onClick={() => onCopyText(newTotpSecret, '新2fa')}
              />
            </Tooltip>
          </Flex>
        )
      },
    },
    {
      title: '标签',
      key: 'tags',
      width: 96,
      render: (_, record) => {
        if (record._rowKind === 'group-placeholder') return null
        const list = record.tags ?? []
        if (list.length === 0) {
          return <Text type="secondary" style={{ fontSize: 12 }}>-</Text>
        }
        return (
          <Flex gap={4} wrap>
            {list.map((t) => (
              <Tag key={t.id} style={{ margin: 0, fontSize: 11 }}>{t.name}</Tag>
            ))}
          </Flex>
        )
      },
    },
    {
      title: '家庭组',
      key: 'role',
      width: 162,
      render: (_, record) => (
        <FamilyCell
          record={record}
          isPlaceholder={record._rowKind === 'group-placeholder'}
          masked={masked}
          activeFamilyGroupId={activeFamilyGroupId}
          onFilterGroup={onFilterFamilyGroup}
          onNavigateGroup={onNavigateFamilyGroup}
          onCopyEmail={(email) => onCopyText(email, '邮箱')}
        />
      ),
    },
    {
      title: '地区',
      key: 'region',
      width: 88,
      render: (_, record) => {
        if (record._rowKind === 'group-placeholder') return null
        const meta = getAccountRegionMeta({
          regionCode: record.region_code,
          regionSource: record.region_source,
          regionProfileId: record.region_profile_id,
          paymentCountry: record.payment_country,
          paymentStatus: record.payment_status,
        })
        return (
          <Tooltip title={meta.tooltip}>
            <Tag
              color={meta.color}
              style={{
                margin: 0,
                fontSize: 11,
                borderStyle: meta.isManual ? 'dashed' : 'solid',
              }}
            >
              {meta.label}
            </Tag>
          </Tooltip>
        )
      },
    },
    {
      title: '充值',
      key: 'recharge',
      width: 96,
      render: (_, record) => {
        if (record._rowKind === 'group-placeholder') return null
        const meta = getAccountRechargeMeta({
          status: record.recharge_status,
          message: record.recharge_message,
          checkedAt: record.recharge_checked_at,
        })
        return (
          <Tooltip title={<span style={{ whiteSpace: 'pre-wrap' }}>{meta.tooltip}</span>}>
            <Tag color={meta.color} style={{ margin: 0, fontSize: 11 }}>
              {meta.label}
            </Tag>
          </Tooltip>
        )
      },
    },
    {
      title: '备注',
      dataIndex: 'notes',
      key: 'notes',
      width: 86,
      ellipsis: true,
      render: (notes: string | null, record) => {
        if (record._rowKind === 'group-placeholder') return null
        return notes ? <Text type="secondary" style={{ fontSize: 12 }}>{notes}</Text> : null
      },
    },
    {
      title: '状态',
      key: 'use_status',
      width: 112,
      render: (_: unknown, record: AccountTableRow) => {
        if (record._rowKind === 'group-placeholder') return null
        return (
          <AccountStatusSelect
            status={record.status}
            loading={statusUpdating.has(record.id)}
            onChange={(status) => onStatusChange(record.id, status)}
          />
        )
      },
    },
    {
      title: '进展',
      key: 'progress',
      width: 190,
      render: (_, record) => {
        if (record._rowKind === 'group-placeholder') return null
        const opState = opStates[record.id] ?? null
        const needsManualPassword = passwordNeedsManual?.has(record.id) ?? false
        const needsManualSignout = signoutNeedsManual?.has(record.id) ?? false
        const readyPassword = passwordReadyToResume?.has(record.id) ?? false
        const readySignout = signoutReadyToResume?.has(record.id) ?? false
        const busyHint = browserLoading.has(record.id)
          ? '浏览器处理中…'
          : passwordRunning.has(record.id)
            ? '修改密码中…'
            : regionLoading.has(record.id)
              ? '检测地区中…'
              : rechargeLoading.has(record.id)
                ? '检测充值中…'
              : null

        if (!opState?.runningOpKey && (needsManualPassword || needsManualSignout)) {
          const isManualPassword = needsManualPassword
          const ready = isManualPassword ? readyPassword : readySignout
          const manualLabel = isManualPassword ? '继续改密' : '继续登出其他设备'
          const buttonLabel = ready
            ? isManualPassword
              ? '可继续改密'
              : '可继续登出设备'
            : '需人工验证'
          const tooltip = ready
            ? `当前账号页面已就绪，点击打开远程桌面后${manualLabel}`
            : `触发人机验证，点击打开远程桌面完成验证后${manualLabel}`
          return (
            <Tooltip title={tooltip}>
              <Button
                type="link"
                size="small"
                danger={!ready}
                icon={ready ? <DesktopOutlined /> : <WarningOutlined />}
                style={{ padding: 0, height: 'auto', fontSize: 12 }}
                onClick={(e) => {
                  e.stopPropagation()
                  if (needsManualPassword) onOpenPasswordManualVerify?.(record.id)
                  else onOpenSignoutManualVerify?.(record.id)
                }}
              >
                {buttonLabel}
              </Button>
            </Tooltip>
          )
        }

        // HTTP 类操作（检测地区 / 批量改密 / 浏览器启动）不走 WebSocket opState，
        // 这里用各自的 loading 集合给出即时反馈；opState 正在运行时优先展示步骤。
        if (!opState?.runningOpKey && busyHint) {
          return (
            <span
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                gap: 4,
                fontSize: 12,
                color: '#1677ff',
              }}
            >
              <LoadingOutlined spin style={{ fontSize: 12 }} />
              {busyHint}
            </span>
          )
        }

        return (
          <AccountOperationProgress
            opState={opState}
            onOpenLog={() => onOpenOperationLog(record)}
          />
        )
      },
    },
    {
      title: '创建时间',
      dataIndex: 'created_at',
      key: 'created_at',
      width: 94,
      sorter: true,
      render: (value: string | null, record) => {
        if (record._rowKind === 'group-placeholder' || !value) {
          return null
        }
        const date = new Date(value)
        return (
          <Text type="secondary" style={{ fontSize: 12 }}>
            {date.toLocaleDateString('zh-CN', { month: '2-digit', day: '2-digit' })}{' '}
            {date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })}
          </Text>
        )
      },
    },
    {
      title: '操作',
      key: 'actions',
      width: 404,
      render: (_, record) => {
        if (record._rowKind === 'group-placeholder') return null
        const isRunning = browserRunning.has(record.id)
        const isBrowserLoading = browserLoading.has(record.id)
        const isPasswordRunning = passwordRunning.has(record.id)
        const isRebindRunning = opStates[record.id]?.runningOpKey === 'rebind-2fa'
        const isSignoutRunning = opStates[record.id]?.runningOpKey === 'signout-others'
        const hasAutomationRunning = Boolean(opStates[record.id]?.runningOpKey)
        const hasTotpSecret = Boolean(record.totp_secret)
        const rebindHint = isRebindRunning
          ? '正在换绑 2FA...'
          : !hasTotpSecret
            ? '该账号未配置 2FA 密钥，无法换绑'
            : hasAutomationRunning
              ? '当前有其它自动化任务在运行，请稍候'
              : '换绑 Google Authenticator 2FA'
        const signoutHint = isSignoutRunning
          ? '正在登出其他设备...'
          : hasAutomationRunning
            ? '当前有其它自动化任务在运行，请稍候'
            : '登出除本机之外的所有 Google 设备'
        const isRegionLoading = regionLoading.has(record.id)
        const isRechargeLoading = rechargeLoading.has(record.id)
        const isShareGoogleOneRunning = shareGoogleOneRunning.has(record.id)
        const canShareGoogleOne = Boolean(record.has_cookies) || isRunning
        const browserHint = browserActionHint(isRunning, isBrowserLoading)
        const failHint = loginFailHints[record.id]
        const regionHint = isRegionLoading
          ? '正在纯 HTTP 检测地区...'
          : record.has_cookies
            ? '纯 HTTP 检测 Google 地区（无需开浏览器）'
            : '未保存 Cookies，请先登录后再检测地区'
        const canCheckRecharge = Boolean(record.has_cookies) || isRunning
        const rechargeHint = isRechargeLoading
          ? '正在检测 Ultra 20x 充值支持…'
          : canCheckRecharge
            ? '检测 Ultra 20x 是否支持充值（是否弹出添加支付方式）'
            : '未保存 Cookies 且浏览器未启动，请先登录后再检测充值'
        const shareGoogleOneHint = isShareGoogleOneRunning
          ? '正在开启 Share Google One with family...'
          : canShareGoogleOne
            ? '开启 Share Google One with family'
            : '未保存 Cookies 且浏览器未启动，请先登录主号后再开启共享'

        return (
          <Space size={0}>
            <Tooltip title={browserHint}>
              <Button
                aria-label={browserHint}
                type="text"
                size="small"
                disabled={isBrowserLoading}
                icon={
                  isBrowserLoading ? (
                    <LoadingOutlined style={{ color: '#1677ff' }} />
                  ) : isRunning ? (
                    <PoweroffOutlined style={{ color: '#ff4d4f' }} />
                  ) : (
                    <LoginOutlined style={{ color: '#4285f4' }} />
                  )
                }
                onClick={() => (isRunning ? onStopBrowser(record.id) : onLaunchAndLogin(record))}
              />
            </Tooltip>
            {isRunning ? (
              <Tooltip title={failHint ? `打开远程桌面 (noVNC)：${failHint}` : '打开远程桌面 (noVNC)'}>
                <Button
                  aria-label="打开远程桌面"
                  type="text"
                  size="small"
                  icon={<DesktopOutlined style={{ color: failHint ? '#fa8c16' : '#1677ff' }} />}
                  onClick={() => onOpenRemoteDesktop(record, failHint)}
                />
              </Tooltip>
            ) : null}
            <Tooltip title={regionHint}>
              <Button
                aria-label="检测地区"
                type="text"
                size="small"
                disabled={isRegionLoading || !record.has_cookies}
                icon={
                  isRegionLoading ? (
                    <LoadingOutlined style={{ color: '#1677ff' }} />
                  ) : (
                    <GlobalOutlined style={{ color: record.has_cookies ? '#13c2c2' : '#d9d9d9' }} />
                  )
                }
                onClick={() => onCheckRegion(record)}
              />
            </Tooltip>
            <Tooltip title={rechargeHint}>
              <Button
                aria-label="检测充值支持"
                type="text"
                size="small"
                disabled={isRechargeLoading || !canCheckRecharge}
                icon={
                  isRechargeLoading ? (
                    <LoadingOutlined style={{ color: '#1677ff' }} />
                  ) : (
                    <CreditCardOutlined style={{ color: canCheckRecharge ? '#2f54eb' : '#d9d9d9' }} />
                  )
                }
                onClick={() => onCheckRecharge(record)}
              />
            </Tooltip>
            {record.is_family_owner ? (
              <Tooltip title={shareGoogleOneHint}>
                <Button
                  aria-label="开启 Google One 家庭共享"
                  type="text"
                  size="small"
                  disabled={isShareGoogleOneRunning || !canShareGoogleOne}
                  icon={
                    isShareGoogleOneRunning ? (
                      <LoadingOutlined style={{ color: '#52c41a' }} />
                    ) : (
                      <ShareAltOutlined style={{ color: canShareGoogleOne ? '#52c41a' : '#d9d9d9' }} />
                    )
                  }
                  onClick={() => onShareGoogleOne(record)}
                />
              </Tooltip>
            ) : null}
            {record.password ? (
              <Tooltip title="复制密码">
                <Button type="text" size="small" icon={<LockOutlined style={{ color: '#faad14' }} />} onClick={() => onCopyText(record.password, '密码')} />
              </Tooltip>
            ) : null}
            <Tooltip title={isPasswordRunning ? '正在修改 Google 密码...' : '修改 Google 密码'}>
              <Button
                aria-label="修改密码"
                type="text"
                size="small"
                disabled={isPasswordRunning}
                icon={
                  isPasswordRunning ? (
                    <LoadingOutlined style={{ color: '#722ed1' }} />
                  ) : (
                    <SafetyOutlined style={{ color: '#722ed1' }} />
                  )
                }
                onClick={() => onChangePassword(record)}
              />
            </Tooltip>
            <Tooltip title={rebindHint}>
              <Button
                aria-label="换绑 2FA"
                type="text"
                size="small"
                disabled={isRebindRunning || hasAutomationRunning || !hasTotpSecret}
                icon={
                  isRebindRunning ? (
                    <LoadingOutlined style={{ color: '#13c2c2' }} />
                  ) : (
                    <TotpQrIcon style={{ color: hasTotpSecret ? '#13c2c2' : '#d9d9d9' }} />
                  )
                }
                onClick={() => onRebind2FA(record)}
              />
            </Tooltip>
            <Tooltip title={signoutHint}>
              <Button
                aria-label="登出其他设备"
                type="text"
                size="small"
                disabled={isSignoutRunning || hasAutomationRunning}
                icon={
                  isSignoutRunning ? (
                    <LoadingOutlined style={{ color: '#1677ff' }} />
                  ) : (
                    <LogoutOutlined style={{ color: '#1677ff' }} />
                  )
                }
                onClick={() => onSignoutOtherDevices(record)}
              />
            </Tooltip>
            {record.totp_secret ? (
              <Tooltip title="复制 2FA 验证码">
                <Button type="text" size="small" icon={<TotpQrIcon style={{ color: '#52c41a' }} />} onClick={() => onCopyTotpCode(record.totp_secret!)} />
              </Tooltip>
            ) : null}
            <Tooltip title="复制全部信息">
              <Button type="text" size="small" icon={<CopyOutlined style={{ color: '#1677ff' }} />} onClick={() => onCopyFullAccount(record)} />
            </Tooltip>
            <Tooltip title="导出此账号 (.txt)">
              <Button type="text" size="small" icon={<DownloadOutlined style={{ color: '#13c2c2' }} />} onClick={() => onExportAccount(record)} />
            </Tooltip>
            <Tooltip title="编辑">
              <Button type="text" size="small" icon={<EditOutlined style={{ color: '#8c8c8c' }} />} onClick={() => onEdit(record)} />
            </Tooltip>
            <Tooltip title="删除">
              <Button type="text" size="small" icon={<DeleteOutlined style={{ color: '#ff4d4f' }} />} onClick={() => onDelete(record.id)} />
            </Tooltip>
          </Space>
        )
      },
    },
  ]
}
