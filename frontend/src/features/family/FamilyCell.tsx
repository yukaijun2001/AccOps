import React, { useState } from 'react'
import { Button, Divider, Flex, Popover, Space, Tag, Typography } from 'antd'
import {
  ArrowRightOutlined,
  ClockCircleOutlined,
  CrownOutlined,
  FilterOutlined,
  TeamOutlined,
  UserOutlined,
} from '@ant-design/icons'

import type { Account } from '@/types'
import { maskEmail } from '@/utils/mask'
import {
  getFamilyGroupAccent,
  getFamilyRelationSubtext,
} from './familyUtils'

const { Text } = Typography

interface FamilyCellProps {
  record: Account
  isPlaceholder?: boolean
  masked: boolean
  activeFamilyGroupId?: number
  onFilterGroup: (groupId: number | null) => void
  onNavigateGroup: (groupId: number) => void
  onCopyEmail: (email: string) => void
}

export const FamilyCell: React.FC<FamilyCellProps> = ({
  record,
  isPlaceholder = false,
  masked,
  activeFamilyGroupId,
  onFilterGroup,
  onNavigateGroup,
  onCopyEmail,
}) => {
  const [open, setOpen] = useState(false)
  const groupId = record.family_group_id

  if (!groupId) {
    return <Text type="secondary" style={{ fontSize: 12 }}>-</Text>
  }

  const accent = getFamilyGroupAccent(groupId)
  const memberCount = record.family_member_count ?? 0
  const memberSlots = memberCount > 0 ? `${Math.max(memberCount - 1, 0)}/5` : ''
  const subtext = getFamilyRelationSubtext(record, masked)
  const isFilteringThisGroup = activeFamilyGroupId === groupId
  const members = record.family_members ?? []
  const externalExtraCount = Math.max(memberCount - members.length, 0)

  const renderRoleBadge = () => {
    if (isPlaceholder) {
      return (
        <Tag color="gold" style={{ margin: 0, fontSize: 11, lineHeight: '18px' }}>
          <TeamOutlined style={{ marginRight: 3 }} />
          家庭组{memberSlots ? ` ${memberSlots}` : ''}
        </Tag>
      )
    }
    if (record.is_family_pending) {
      return (
        <Tag color="orange" style={{ margin: 0, fontSize: 11, lineHeight: '18px' }}>
          <ClockCircleOutlined style={{ marginRight: 3 }} />
          待接受
        </Tag>
      )
    }
    if (record.is_family_owner) {
      return (
        <Tag color="gold" style={{ margin: 0, fontSize: 11, lineHeight: '18px' }}>
          <CrownOutlined style={{ marginRight: 3 }} />
          管理{memberSlots ? ` ${memberSlots}` : ''}
        </Tag>
      )
    }
    return (
      <Tag color="blue" style={{ margin: 0, fontSize: 11, lineHeight: '18px' }}>
        <UserOutlined style={{ marginRight: 3 }} />
        成员
      </Tag>
    )
  }

  const popoverContent = (
    <div style={{ width: 296 }} onClick={(e) => e.stopPropagation()}>
      <Flex justify="space-between" align="center" gap={8} style={{ marginBottom: 8 }}>
        <Flex align="center" gap={6} style={{ minWidth: 0 }}>
          <span
            style={{
              width: 8,
              height: 8,
              borderRadius: '50%',
              background: accent.dot,
              flexShrink: 0,
            }}
          />
          <Text strong ellipsis style={{ fontSize: 13 }}>
            {record.family_group_name || `家庭组 #${groupId}`}
          </Text>
        </Flex>
        {memberSlots ? (
          <Text type="secondary" style={{ fontSize: 11, flexShrink: 0 }}>
            成员槽位 {memberSlots}
          </Text>
        ) : null}
      </Flex>

      <div style={{ display: 'flex', flexDirection: 'column', gap: 5, maxHeight: 220, overflowY: 'auto' }}>
        {members.length > 0 ? (
          members.map((member) => {
            const isSelf = !isPlaceholder && member.id === record.id
            const displayEmail = masked ? maskEmail(member.email) : member.email
            return (
              <Flex
                key={member.id}
                justify="space-between"
                align="center"
                gap={6}
                style={{
                  padding: '4px 6px',
                  borderRadius: 6,
                  background: isSelf ? 'rgba(22, 119, 255, 0.08)' : 'transparent',
                }}
              >
                <Flex align="center" gap={6} style={{ minWidth: 0, flex: 1 }}>
                  {member.is_owner ? (
                    <CrownOutlined style={{ color: '#faad14', fontSize: 12, flexShrink: 0 }} />
                  ) : member.is_pending ? (
                    <ClockCircleOutlined style={{ color: '#fa8c16', fontSize: 12, flexShrink: 0 }} />
                  ) : (
                    <UserOutlined style={{ color: '#1677ff', fontSize: 12, flexShrink: 0 }} />
                  )}
                  <Text
                    ellipsis
                    style={{ fontSize: 12, cursor: 'pointer' }}
                    title={`点击复制：${displayEmail}`}
                    onClick={() => onCopyEmail(member.email)}
                  >
                    {displayEmail}
                  </Text>
                </Flex>
                <Space size={4} style={{ flexShrink: 0 }}>
                  {member.region_code && member.region_code !== 'NONE' ? (
                    <Tag
                      color={member.region_code === 'US' ? 'green' : 'orange'}
                      style={{ margin: 0, fontSize: 10, lineHeight: '16px', padding: '0 4px' }}
                    >
                      {member.region_code}
                    </Tag>
                  ) : null}
                  {member.is_pending ? (
                    <Tag color="orange" style={{ margin: 0, fontSize: 10, lineHeight: '16px', padding: '0 4px' }}>
                      待接受
                    </Tag>
                  ) : null}
                  {isSelf ? (
                    <Tag color="blue" style={{ margin: 0, fontSize: 10, lineHeight: '16px', padding: '0 4px' }}>
                      当前
                    </Tag>
                  ) : null}
                </Space>
              </Flex>
            )
          })
        ) : (
          <Text type="secondary" style={{ fontSize: 12 }}>
            暂无系统内成员记录
          </Text>
        )}
        {externalExtraCount > 0 ? (
          <Text type="secondary" style={{ fontSize: 11, paddingLeft: 6 }}>
            另有 {externalExtraCount} 名未录入系统的成员
          </Text>
        ) : null}
      </div>

      <Divider style={{ margin: '10px 0 8px' }} />

      <Flex justify="space-between" align="center" gap={8}>
        <Button
          size="small"
          type={isFilteringThisGroup ? 'default' : 'primary'}
          ghost={!isFilteringThisGroup}
          icon={<FilterOutlined />}
          onClick={() => {
            setOpen(false)
            onFilterGroup(isFilteringThisGroup ? null : groupId)
          }}
        >
          {isFilteringThisGroup ? '取消本组筛选' : '仅看本组'}
        </Button>
        <Button
          size="small"
          type="link"
          icon={<ArrowRightOutlined />}
          iconPosition="end"
          style={{ paddingInline: 4 }}
          onClick={() => {
            setOpen(false)
            onNavigateGroup(groupId)
          }}
        >
          分组详情
        </Button>
      </Flex>
    </div>
  )

  return (
    <Popover
      content={popoverContent}
      trigger="click"
      placement="bottomLeft"
      open={open}
      onOpenChange={setOpen}
    >
      <div
        className="family-cell-trigger"
        role="button"
        tabIndex={0}
        aria-label={`查看家庭组归属详情 ${subtext}`}
        onClick={(e) => e.stopPropagation()}
        onKeyDown={(e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault()
            e.stopPropagation()
            setOpen((prev) => !prev)
          }
        }}
      >
        <Flex align="center" gap={5}>
          <span
            className="family-group-dot"
            style={{ background: accent.dot }}
          />
          {renderRoleBadge()}
        </Flex>
        {subtext ? (
          <Text
            type="secondary"
            ellipsis
            className="family-cell-subtext"
            title={record.family_owner_email && !record.is_family_owner
              ? `所属管理：${masked ? maskEmail(record.family_owner_email) : record.family_owner_email}${record.family_group_name ? ` · ${record.family_group_name}` : ''}`
              : subtext}
          >
            {subtext}
          </Text>
        ) : null}
      </div>
    </Popover>
  )
}
