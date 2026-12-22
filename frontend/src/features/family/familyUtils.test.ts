import { describe, expect, it } from 'vitest'

import type { Account, Group } from '@/types'
import {
  buildFamilyFilterOptions,
  buildGroupedAccountRows,
  collectExpandableRowKeys,
  flattenRealAccounts,
  getEmailPrefix,
  getFamilyGroupAccent,
  getFamilyRelationSubtext,
  parseFamilyFilterValue,
} from './familyUtils'

function makeAccount(overrides: Partial<Account> = {}): Account {
  return {
    id: 1,
    email: 'owner@gmail.com',
    password: '',
    ...overrides,
  }
}

describe('familyUtils', () => {
  it('extracts email prefix with optional masking', () => {
    expect(getEmailPrefix('alpha_owner@example.com', false)).toBe('alpha_owner')
    expect(getEmailPrefix('alpha_owner@example.com', true)).toBe('alp***')
    expect(getEmailPrefix('', false)).toBe('')
  })

  it('returns deterministic group accent per groupId', () => {
    expect(getFamilyGroupAccent(7)).toEqual(getFamilyGroupAccent(7))
    expect(getFamilyGroupAccent(7).dot).toMatch(/^#/)
  })

  it('formats relation subtext for owner and member rows', () => {
    const owner = makeAccount({
      id: 10,
      email: 'alpha_owner@example.com',
      family_group_id: 7,
      is_family_owner: true,
      family_member_count: 2,
      family_members: [
        { id: 10, email: 'alpha_owner@example.com', is_owner: true, is_pending: false },
        { id: 11, email: 'beta_member@example.com', is_owner: false, is_pending: false },
      ],
    })
    expect(getFamilyRelationSubtext(owner, false)).toBe('成员 beta_member')

    const ownerMulti = makeAccount({
      ...owner,
      family_members: [
        { id: 10, email: 'alpha_owner@example.com', is_owner: true, is_pending: false },
        { id: 11, email: 'beta_member@example.com', is_owner: false, is_pending: false },
        { id: 12, email: 'gamma_pending@example.com', is_owner: false, is_pending: true },
      ],
    })
    expect(getFamilyRelationSubtext(ownerMulti, false)).toBe('成员 beta_member 等2人')

    const member = makeAccount({
      id: 11,
      email: 'beta_member@example.com',
      family_group_id: 7,
      is_family_owner: false,
      family_owner_email: 'alpha_owner@example.com',
    })
    expect(getFamilyRelationSubtext(member, false)).toBe('→ alpha_owner')
    expect(getFamilyRelationSubtext(member, true)).toBe('→ alp***')
  })

  it('parses and builds family filter options', () => {
    expect(parseFamilyFilterValue('role:owner')).toEqual({ familyRole: 'owner' })
    expect(parseFamilyFilterValue('role:pending')).toEqual({ familyRole: 'pending' })
    expect(parseFamilyFilterValue('group:7')).toEqual({ familyGroupId: 7 })
    expect(parseFamilyFilterValue('')).toEqual({})

    const groups: Group[] = [
      {
        id: 7,
        name: '美区1组',
        main_account_email: 'alpha_owner@example.com',
        accounts: [makeAccount({ id: 1 }), makeAccount({ id: 2 })],
      },
    ]
    const options = buildFamilyFilterOptions(groups, false)
    expect(options).toHaveLength(2)
    expect(options[0].options).toHaveLength(4)
    expect(options[1].options[0]).toMatchObject({
      value: 'group:7',
      label: 'alpha_owner (美区1组) · 2人',
    })
  })

  it('builds grouped tree rows with owners as parents and placeholder when owner is filtered out', () => {
    const ownerA = makeAccount({
      id: 1,
      email: 'ownerA@gmail.com',
      family_group_id: 10,
      is_family_owner: true,
    })
    const memberA = makeAccount({
      id: 2,
      email: 'memberA@gmail.com',
      family_group_id: 10,
      is_family_owner: false,
      family_owner_email: 'ownerA@gmail.com',
    })
    const memberBOnly = makeAccount({
      id: 3,
      email: 'memberB@gmail.com',
      family_group_id: 20,
      family_group_name: 'B组',
      is_family_owner: false,
      family_owner_email: 'ownerB@gmail.com',
    })
    const solo = makeAccount({ id: 4, email: 'solo@gmail.com' })

    const rows = buildGroupedAccountRows([ownerA, memberA, memberBOnly, solo])
    expect(rows).toHaveLength(3)
    expect(rows[0].rowKey).toBe('1')
    expect(rows[0].children?.map((c) => c.rowKey)).toEqual(['2'])
    expect(rows[0].children?.[0]._isChildRow).toBe(true)

    expect(rows[1]._rowKind).toBe('group-placeholder')
    expect(rows[1].rowKey).toBe('group-placeholder-20')
    expect(rows[1].children?.map((c) => c.rowKey)).toEqual(['3'])

    expect(rows[2].rowKey).toBe('4')
    expect(rows[2].children).toBeUndefined()

    expect(collectExpandableRowKeys(rows)).toEqual(['1', 'group-placeholder-20'])
    expect(flattenRealAccounts(rows).map((a) => a.id)).toEqual([1, 2, 3, 4])
  })
})
