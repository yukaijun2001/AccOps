import React from 'react'
import { Alert, Flex, Tag, Typography } from 'antd'
import {
  CheckCircleFilled,
  CloseCircleFilled,
  ExclamationCircleFilled,
} from '@ant-design/icons'

import type { SelfCheckResult } from '@/api/onboarding'

const { Text } = Typography

interface SelfCheckPanelProps {
  result: SelfCheckResult | null
  compact?: boolean
}

export const SelfCheckPanel: React.FC<SelfCheckPanelProps> = ({ result, compact = false }) => {
  if (!result) return null

  return (
    <div className={`onboarding-selfcheck-panel${compact ? ' is-compact' : ''}`}>
      <Alert
        type={result.ok ? 'success' : 'warning'}
        showIcon
        title={result.summary}
        style={{ marginBottom: 10 }}
      />
      <div className="onboarding-selfcheck-list">
        {result.checks.map((item) => {
          const icon =
            item.status === 'ok' ? (
              <CheckCircleFilled style={{ color: '#52c41a', fontSize: 14, flexShrink: 0 }} />
            ) : item.status === 'warn' ? (
              <ExclamationCircleFilled style={{ color: '#faad14', fontSize: 14, flexShrink: 0 }} />
            ) : (
              <CloseCircleFilled style={{ color: '#ff4d4f', fontSize: 14, flexShrink: 0 }} />
            )

          return (
            <div key={item.key} className="onboarding-selfcheck-item">
              <Flex justify="space-between" align="center" gap={8} wrap>
                <Flex align="center" gap={8} style={{ minWidth: 0 }}>
                  {icon}
                  <Text strong style={{ fontSize: 12.5 }}>
                    {item.label}
                  </Text>
                </Flex>
                <Flex align="center" gap={6}>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {item.message}
                  </Text>
                  {item.latency_ms !== null && item.latency_ms !== undefined ? (
                    <Tag
                      color={item.status === 'ok' ? 'green' : item.status === 'warn' ? 'orange' : 'red'}
                      style={{ margin: 0, fontSize: 10, lineHeight: '16px', padding: '0 4px' }}
                    >
                      {item.latency_ms}ms
                    </Tag>
                  ) : null}
                </Flex>
              </Flex>
              {item.suggestion ? (
                <Text
                  type="danger"
                  style={{ display: 'block', fontSize: 11.5, marginTop: 4, paddingLeft: 22 }}
                >
                  排查建议：{item.suggestion}
                </Text>
              ) : null}
            </div>
          )
        })}
      </div>
    </div>
  )
}
