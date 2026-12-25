export const ABNORMAL_STATUSES = ['unusable', 'retired', 'abandoned'] as const

export type AccountStatus = '' | 'unusable' | 'retired' | 'abandoned'

export interface AccountStatusMeta {
  value: AccountStatus
  label: string
  color: string
}

/** 手动状态下拉框的全部选项（顺序即展示顺序） */
export const ACCOUNT_STATUS_OPTIONS: readonly AccountStatusMeta[] = [
  { value: '', label: '正常', color: 'green' },
  { value: 'unusable', label: '无法使用', color: 'red' },
  { value: 'retired', label: '已退组', color: 'default' },
  { value: 'abandoned', label: '废弃号', color: 'gold' },
]

export const ACCOUNT_STATUS_SUCCESS_TEXT: Record<AccountStatus, string> = {
  '': '已恢复正常状态',
  unusable: '已标记为无法使用',
  retired: '已标记为已退组',
  abandoned: '已标记为废弃号',
}

export function getAccountStatusMeta(status: AccountStatus | undefined | null): AccountStatusMeta {
  return ACCOUNT_STATUS_OPTIONS.find((item) => item.value === (status || '')) ?? ACCOUNT_STATUS_OPTIONS[0]
}

export function isAbnormalStatus(status: AccountStatus | undefined | null): boolean {
  return status ? (ABNORMAL_STATUSES as readonly string[]).includes(status) : false
}
