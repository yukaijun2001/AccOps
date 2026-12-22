import type { Account, Group } from '@/types'
import { maskEmail } from '@/utils/mask'

export type AccountsViewMode = 'flat' | 'grouped'

export interface FamilyGroupAccent {
  dot: string
  tintLight: string
  tintDark: string
}

const FAMILY_GROUP_PALETTE: readonly FamilyGroupAccent[] = [
  { dot: '#2563eb', tintLight: 'rgba(37, 99, 235, 0.08)', tintDark: 'rgba(59, 130, 246, 0.16)' },
  { dot: '#0d9488', tintLight: 'rgba(13, 148, 136, 0.08)', tintDark: 'rgba(20, 184, 166, 0.16)' },
  { dot: '#d97706', tintLight: 'rgba(217, 119, 6, 0.09)', tintDark: 'rgba(245, 158, 11, 0.16)' },
  { dot: '#7c3aed', tintLight: 'rgba(124, 58, 237, 0.08)', tintDark: 'rgba(139, 92, 246, 0.16)' },
  { dot: '#db2777', tintLight: 'rgba(219, 39, 119, 0.08)', tintDark: 'rgba(236, 72, 153, 0.16)' },
  { dot: '#059669', tintLight: 'rgba(5, 150, 105, 0.08)', tintDark: 'rgba(16, 185, 129, 0.16)' },
  { dot: '#0284c7', tintLight: 'rgba(2, 132, 199, 0.08)', tintDark: 'rgba(14, 165, 233, 0.16)' },
  { dot: '#ea580c', tintLight: 'rgba(234, 88, 12, 0.08)', tintDark: 'rgba(249, 115, 22, 0.16)' },
]

export function getFamilyGroupAccent(groupId?: number | null): FamilyGroupAccent {
  if (!groupId || groupId <= 0) {
    return FAMILY_GROUP_PALETTE[0]
  }
  const idx = Math.abs(groupId * 2654435761) % FAMILY_GROUP_PALETTE.length
  return FAMILY_GROUP_PALETTE[idx]
}

/** 提取邮箱 @ 前缀，兼容脱敏模式 */
export function getEmailPrefix(email?: string | null, masked = false): string {
  const clean = (email || '').trim()
  if (!clean) return ''
  const display = masked ? maskEmail(clean) : clean
  const at = display.indexOf('@')
  return at > 0 ? display.slice(0, at) : display
}

/** 家庭组单元格第二行归属副标题：成员显示管理员前缀，管理员显示成员摘要 */
export function getFamilyRelationSubtext(account: Account, masked = false): string {
  if (!account.family_group_id) return ''

  if (account.is_family_owner) {
    const peers = (account.family_members ?? []).filter((m) => !m.is_owner)
    if (peers.length === 1) {
      const prefix = getEmailPrefix(peers[0].email, masked)
      return peers[0].is_pending ? `待接受 ${prefix}` : `成员 ${prefix}`
    }
    if (peers.length > 1) {
      const prefix = getEmailPrefix(peers[0].email, masked)
      return `成员 ${prefix} 等${peers.length}人`
    }
    const totalMembers = account.family_member_count ?? 0
    if (totalMembers > 1) {
      return `含 ${totalMembers - 1} 名外部成员`
    }
    const groupName = (account.family_group_name || '').trim()
    if (groupName && groupName.toLowerCase() !== (account.email || '').trim().toLowerCase()) {
      return groupName
    }
    return '暂无成员'
  }

  const ownerPrefix = getEmailPrefix(account.family_owner_email, masked)
  if (ownerPrefix) {
    return `→ ${ownerPrefix}`
  }
  const groupName = (account.family_group_name || '').trim()
  return groupName ? `→ ${groupName}` : `→ 组 #${account.family_group_id}`
}

export const FAMILY_ROLE_FILTER_OPTIONS = [
  { label: '仅管理员', value: 'role:owner' },
  { label: '仅成员', value: 'role:member' },
  { label: '待接受邀请', value: 'role:pending' },
  { label: '未入组账号', value: 'role:ungrouped' },
] as const

export interface ParsedFamilyFilter {
  familyRole?: 'owner' | 'member' | 'pending' | 'ungrouped'
  familyGroupId?: number
}

export function parseFamilyFilterValue(value?: string | null): ParsedFamilyFilter {
  const raw = (value || '').trim()
  if (!raw) return {}
  if (raw.startsWith('role:')) {
    const role = raw.slice(5)
    if (role === 'owner' || role === 'member' || role === 'pending' || role === 'ungrouped') {
      return { familyRole: role }
    }
    return {}
  }
  if (raw.startsWith('group:')) {
    const id = Number(raw.slice(6))
    if (Number.isInteger(id) && id > 0) {
      return { familyGroupId: id }
    }
  }
  return {}
}

export function formatGroupFilterValue(groupId: number): string {
  return `group:${groupId}`
}

export interface FamilySelectOptionGroup {
  label: string
  options: { label: string; value: string; searchText: string }[]
}

export function buildFamilyFilterOptions(groups: Group[], masked = false): FamilySelectOptionGroup[] {
  const roleGroup: FamilySelectOptionGroup = {
    label: '按身份筛选',
    options: FAMILY_ROLE_FILTER_OPTIONS.map((item) => ({
      label: item.label,
      value: item.value,
      searchText: item.label,
    })),
  }

  if (!groups.length) {
    return [roleGroup]
  }

  const groupItems = groups.map((group) => {
    const ownerPrefix = getEmailPrefix(group.main_account_email, masked)
    const groupName = (group.name || '').trim()
    const memberTotal = group.accounts?.length ?? 0
    let title = ownerPrefix || groupName || `家庭组 #${group.id}`
    if (
      ownerPrefix &&
      groupName &&
      groupName.toLowerCase() !== ownerPrefix.toLowerCase() &&
      groupName.toLowerCase() !== (group.main_account_email || '').trim().toLowerCase()
    ) {
      title = `${ownerPrefix} (${groupName})`
    }
    const label = memberTotal > 0 ? `${title} · ${memberTotal}人` : title
    return {
      label,
      value: formatGroupFilterValue(group.id),
      searchText: `${group.main_account_email || ''} ${groupName} ${group.id}`.toLowerCase(),
    }
  })

  return [
    roleGroup,
    {
      label: '按家庭组筛选',
      options: groupItems,
    },
  ]
}

export interface AccountTableRow extends Account {
  rowKey: string
  _rowKind: 'account' | 'group-placeholder'
  _isChildRow?: boolean
  _matchedMemberCount?: number
  children?: AccountTableRow[]
}

export function buildFlatAccountRows(accounts: Account[]): AccountTableRow[] {
  return accounts.map((acc) => ({
    ...acc,
    rowKey: String(acc.id),
    _rowKind: 'account',
  }))
}

export function buildGroupedAccountRows(accounts: Account[]): AccountTableRow[] {
  const groupedMap = new Map<number, Account[]>()
  const groupOrder: number[] = []
  const ungrouped: Account[] = []

  for (const acc of accounts) {
    if (acc.family_group_id) {
      if (!groupedMap.has(acc.family_group_id)) {
        groupedMap.set(acc.family_group_id, [])
        groupOrder.push(acc.family_group_id)
      }
      groupedMap.get(acc.family_group_id)!.push(acc)
    } else {
      ungrouped.push(acc)
    }
  }

  const rows: AccountTableRow[] = []

  for (const gid of groupOrder) {
    const bucket = groupedMap.get(gid) ?? []
    const owner = bucket.find((a) => a.is_family_owner)
    if (owner) {
      const childAccounts = bucket.filter((a) => a.id !== owner.id)
      const parentRow: AccountTableRow = {
        ...owner,
        rowKey: String(owner.id),
        _rowKind: 'account',
      }
      if (childAccounts.length > 0) {
        parentRow.children = childAccounts.map((child) => ({
          ...child,
          rowKey: String(child.id),
          _rowKind: 'account',
          _isChildRow: true,
        }))
      }
      rows.push(parentRow)
    } else if (bucket.length > 0) {
      const sample = bucket[0]
      rows.push({
        id: -gid,
        email: sample.family_owner_email || sample.family_group_name || `家庭组 #${gid}`,
        password: '',
        family_group_id: gid,
        family_group_name: sample.family_group_name,
        is_family_owner: true,
        is_family_pending: false,
        family_member_count: sample.family_member_count,
        family_owner_id: sample.family_owner_id,
        family_owner_email: sample.family_owner_email,
        family_members: sample.family_members,
        rowKey: `group-placeholder-${gid}`,
        _rowKind: 'group-placeholder',
        _matchedMemberCount: bucket.length,
        children: bucket.map((child) => ({
          ...child,
          rowKey: String(child.id),
          _rowKind: 'account',
          _isChildRow: true,
        })),
      })
    }
  }

  for (const acc of ungrouped) {
    rows.push({
      ...acc,
      rowKey: String(acc.id),
      _rowKind: 'account',
    })
  }

  return rows
}

export function collectExpandableRowKeys(rows: AccountTableRow[]): string[] {
  return rows.filter((row) => Array.isArray(row.children) && row.children.length > 0).map((row) => row.rowKey)
}

export function flattenRealAccounts(rows: AccountTableRow[]): Account[] {
  const result: Account[] = []
  for (const row of rows) {
    if (row._rowKind === 'account') {
      result.push(row)
    }
    if (row.children) {
      for (const child of row.children) {
        if (child._rowKind === 'account') {
          result.push(child)
        }
      }
    }
  }
  return result
}
