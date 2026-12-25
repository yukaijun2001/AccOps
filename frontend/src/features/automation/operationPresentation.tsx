import {
  CheckCircleOutlined,
  ClockCircleOutlined,
  CloseCircleOutlined,
  CreditCardOutlined,
  GlobalOutlined,
  LoadingOutlined,
  ShareAltOutlined,
  StopOutlined,
  SwapOutlined,
  SyncOutlined,
  TeamOutlined,
  UserAddOutlined,
  UserDeleteOutlined,
} from '@ant-design/icons'
import { Tag } from 'antd'
import type { ReactNode } from 'react'

import type { AutomationJobStatus } from '@/types/automation'
import type { AutomationOperationDefinition } from './operationMeta'

const OPERATION_ICON_MAP: Record<AutomationOperationDefinition['key'], ReactNode> = {
  'family-discover': <SyncOutlined />,
  'family-create': <TeamOutlined />,
  'family-invite': <UserAddOutlined />,
  'family-accept': <CheckCircleOutlined />,
  'family-remove': <UserDeleteOutlined />,
  'family-swap': <SwapOutlined />,
  'family-share-one': <ShareAltOutlined />,
  'payments-country': <GlobalOutlined />,
  'payments-close-profile': <CreditCardOutlined />,
}

export function getAutomationOperationIcon(key: AutomationOperationDefinition['key']): ReactNode {
  return OPERATION_ICON_MAP[key]
}

export function renderAutomationJobStatusTag(
  status: AutomationJobStatus | string | null | undefined,
  cancelling?: boolean,
): ReactNode {
  const normalized = (status ?? '').toLowerCase()
  if (cancelling && (normalized === 'queued' || normalized === 'running')) {
    return (
      <Tag color="default" icon={<LoadingOutlined />} style={{ margin: 0 }}>
        取消中
      </Tag>
    )
  }
  switch (normalized) {
    case 'queued':
      return (
        <Tag color="gold" icon={<ClockCircleOutlined />} style={{ margin: 0 }}>
          排队中
        </Tag>
      )
    case 'running':
      return (
        <Tag color="processing" icon={<LoadingOutlined />} style={{ margin: 0 }}>
          运行中
        </Tag>
      )
    case 'completed':
      return (
        <Tag color="success" icon={<CheckCircleOutlined />} style={{ margin: 0 }}>
          已完成
        </Tag>
      )
    case 'cancelled':
      return (
        <Tag color="default" icon={<StopOutlined />} style={{ margin: 0 }}>
          已取消
        </Tag>
      )
    case 'failed':
      return (
        <Tag color="error" icon={<CloseCircleOutlined />} style={{ margin: 0 }}>
          失败
        </Tag>
      )
    default:
      return <Tag style={{ margin: 0 }}>{status || '未知'}</Tag>
  }
}
