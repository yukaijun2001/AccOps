export type AutomationOperationRole = 'any' | 'owner' | 'no-group'

export interface AutomationOperationField {
  name: string
  placeholder: string
}

export interface AutomationOperationDefinition {
  key:
    | 'family-discover'
    | 'family-create'
    | 'family-invite'
    | 'family-accept'
    | 'family-remove'
    | 'family-swap'
    | 'family-share-one'
    | 'payments-country'
    | 'payments-close-profile'
  label: string
  color: string
  needBrowser: boolean
  fields?: AutomationOperationField[]
  danger?: boolean
  role?: AutomationOperationRole
}

export interface AutomationAccountState {
  family_group_id?: number | null
  is_family_owner?: boolean
  family_member_count?: number | null
}

export const PAYMENTS_COUNTRY_OPERATION: AutomationOperationDefinition = {
  key: 'payments-country',
  label: '改美区',
  color: '#2f54eb',
  needBrowser: true,
  danger: true,
  role: 'any',
}

export const PAYMENTS_CLOSE_PROFILE_OPERATION: AutomationOperationDefinition = {
  key: 'payments-close-profile',
  label: '关闭支付资料',
  color: '#d4380d',
  needBrowser: true,
  danger: true,
  role: 'any',
}

export const FAMILY_AUTOMATION_OPERATIONS: AutomationOperationDefinition[] = [
  {
    key: 'family-discover',
    label: '同步',
    color: '#1677ff',
    needBrowser: false,
    role: 'owner',
  },
  {
    key: 'family-create',
    label: '建组',
    color: '#722ed1',
    needBrowser: true,
    role: 'no-group',
  },
  {
    key: 'family-invite',
    label: '邀请',
    color: '#13c2c2',
    needBrowser: true,
    fields: [{ name: 'invite_email', placeholder: '被邀请人邮箱（多个用逗号或换行分隔）' }],
    role: 'owner',
  },
  {
    key: 'family-accept',
    label: '接受',
    color: '#52c41a',
    needBrowser: true,
    role: 'no-group',
  },
  {
    key: 'family-remove',
    label: '移除',
    color: '#ff4d4f',
    needBrowser: true,
    fields: [{ name: 'member_email', placeholder: '要移除的成员邮箱（多个用逗号或换行分隔）' }],
    danger: true,
    role: 'owner',
  },
  {
    key: 'family-swap',
    label: '换号',
    color: '#eb2f96',
    needBrowser: false,
    danger: true,
    role: 'owner',
  },
  {
    key: 'family-share-one',
    label: '共享 Google One',
    color: '#52c41a',
    needBrowser: false,
    role: 'owner',
  },
  PAYMENTS_COUNTRY_OPERATION,
  PAYMENTS_CLOSE_PROFILE_OPERATION,
]

export function getVisibleAutomationOperations(
  account: AutomationAccountState,
): AutomationOperationDefinition[] {
  const hasGroup = Boolean(account.family_group_id)
  const isOwner = Boolean(account.is_family_owner)
  const memberCount = account.family_member_count ?? 0
  const isFull = memberCount >= 6

  return FAMILY_AUTOMATION_OPERATIONS.filter((operation) => {
    if (!operation.role || operation.role === 'any') {
      return true
    }

    if (operation.role === 'owner') {
      if (!isOwner) {
        return false
      }

      return !(isFull && operation.key === 'family-invite')
    }

    if (operation.role === 'no-group') {
      if (!hasGroup) {
        return true
      }
      // 手动创建的本地分组尚未在 Google 建组（memberCount === 0）时，允许主号直接点击“建组”
      return isOwner && operation.key === 'family-create' && memberCount === 0
    }

    return true
  })
}
