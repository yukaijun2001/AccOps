import { Select, Tag } from 'antd'
import type { CSSProperties } from 'react'

import { ACCOUNT_STATUS_OPTIONS, type AccountStatus } from '@/constants/accountStatus'

interface AccountStatusSelectProps {
  status?: AccountStatus | null
  loading?: boolean
  disabled?: boolean
  style?: CSSProperties
  onChange: (status: AccountStatus) => void
}

/** 账号手动状态下拉框：正常 / 无法使用 / 已退组 / 废弃号 */
export function AccountStatusSelect({
  status,
  loading = false,
  disabled = false,
  style,
  onChange,
}: AccountStatusSelectProps) {
  return (
    <span
      style={{ display: 'inline-flex' }}
      onClick={(event) => event.stopPropagation()}
      onMouseDown={(event) => event.stopPropagation()}
    >
      <Select<AccountStatus>
        aria-label="账号状态"
        size="small"
        value={(status || '') as AccountStatus}
        loading={loading}
        disabled={disabled || loading}
        popupMatchSelectWidth={false}
        style={{ width: 100, ...style }}
        options={ACCOUNT_STATUS_OPTIONS.map((item) => ({
          value: item.value,
          label: (
            <Tag color={item.color} style={{ margin: 0, fontSize: 11, lineHeight: '16px' }}>
              {item.label}
            </Tag>
          ),
        }))}
        onChange={onChange}
      />
    </span>
  )
}
