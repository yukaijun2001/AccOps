import React from 'react'
import { Button, Flex, Progress, Space, Tag, Tooltip, Typography } from 'antd'
import {
  CheckOutlined,
  CloseOutlined,
  CompassOutlined,
  DesktopOutlined,
  PlayCircleOutlined,
  RocketOutlined,
  SafetyCertificateOutlined,
} from '@ant-design/icons'
import { useNavigate } from 'react-router-dom'

import type { OnboardingStep } from '@/api/onboarding'
import { useOnboarding } from './onboardingContext'
import { getNextRecommendedStep, getOnboardingPercent } from './onboardingUtils'
import { SelfCheckPanel } from './SelfCheckPanel'
import './onboarding.css'

const { Text } = Typography

export const OnboardingBannerCard: React.FC = () => {
  const navigate = useNavigate()
  const {
    state,
    selfChecking,
    selfCheckResult,
    updatingDismissed,
    runSelfCheck,
    setDismissed,
    openDrawer,
    startTour,
    openRemoteDesktop,
  } = useOnboarding()

  // 用户在当前会话刚点完自检并凑齐全部 5 步时，保留卡片让用户看完绿色延迟明细，点收起或刷新后再隐藏
  if (!state || state.dismissed || (!state.should_show_banner && !selfCheckResult)) {
    return null
  }

  const percent = getOnboardingPercent(state)
  const nextStep = getNextRecommendedStep(state)

  const handleStepAction = (step: OnboardingStep) => {
    if (step.action_type === 'self_check') {
      void runSelfCheck()
      return
    }
    if (step.target_path) {
      navigate(step.target_path)
    }
  }

  return (
    <section className="onboarding-banner-card" aria-label="新设备新手上手引导">
      <Flex justify="space-between" align="flex-start" gap={12} wrap>
        <Flex align="center" gap={10} wrap>
          <RocketOutlined style={{ fontSize: 18, color: '#1677ff' }} />
          <div>
            <Flex align="center" gap={8} wrap>
              <Text strong style={{ fontSize: 15 }}>
                欢迎使用 AccOps · 新设备快速上手
              </Text>
              <Tag color={state.all_completed ? 'success' : 'blue'} style={{ margin: 0 }}>
                已完成 {state.completed_count} / {state.total_steps} 步
              </Tag>
            </Flex>
            <Text type="secondary" style={{ fontSize: 12 }}>
              按下面 5 步依次操作就能跑通全流程，每完成一步系统会自动打勾
            </Text>
          </div>
        </Flex>

        <Space size={6} wrap>
          <Button
            size="small"
            icon={<PlayCircleOutlined />}
            onClick={startTour}
          >
            界面功能导览
          </Button>
          <Button
            size="small"
            icon={<CompassOutlined />}
            onClick={() => openDrawer('faq')}
          >
            小白避坑指南
          </Button>
          <Tooltip title="暂时收起（随时可点右上角「使用引导」重新打开）">
            <Button
              size="small"
              type="text"
              icon={<CloseOutlined />}
              loading={updatingDismissed}
              onClick={() => void setDismissed(true)}
              aria-label="收起新手引导"
            >
              收起
            </Button>
          </Tooltip>
        </Space>
      </Flex>

      <Progress
        percent={percent}
        size="small"
        showInfo={false}
        strokeColor={{ from: '#1677ff', to: '#52c41a' }}
        style={{ marginTop: 10, marginBottom: 4 }}
      />

      <div className="onboarding-step-list">
        {state.steps.map((step, index) => {
          const isActive = nextStep?.key === step.key
          const isSelfCheck = step.action_type === 'self_check'
          return (
            <div key={step.key}>
              <div
                className={`onboarding-step-row${step.done ? ' is-done' : ''}${isActive ? ' is-active' : ''}`}
              >
                <Flex align="flex-start" gap={10} style={{ flex: 1, minWidth: 0 }}>
                  <span className={`onboarding-step-index${step.done ? ' is-done' : ''}`}>
                    {step.done ? <CheckOutlined style={{ fontSize: 11 }} /> : index + 1}
                  </span>
                  <div style={{ minWidth: 0 }}>
                    <Flex align="center" gap={6} wrap>
                      <Text strong style={{ fontSize: 13 }}>
                        {step.title}
                      </Text>
                      {step.done ? (
                        <Tag color="success" style={{ margin: 0, fontSize: 10, lineHeight: '16px' }}>
                          已完成
                        </Tag>
                      ) : isActive ? (
                        <Tag color="processing" style={{ margin: 0, fontSize: 10, lineHeight: '16px' }}>
                          推荐下一步
                        </Tag>
                      ) : null}
                    </Flex>
                    <Text type="secondary" style={{ display: 'block', fontSize: 12, marginTop: 2 }}>
                      {step.description}
                    </Text>
                    {step.detail ? (
                      <Text type="secondary" style={{ display: 'block', fontSize: 11, marginTop: 2 }}>
                        当前状态：{step.detail}
                      </Text>
                    ) : null}
                  </div>
                </Flex>

                <Flex align="center" gap={6} className="onboarding-step-actions" style={{ flexShrink: 0 }}>
                  {step.key === 'login_cookies' ? (
                    <Button
                      size="small"
                      icon={<DesktopOutlined />}
                      onClick={openRemoteDesktop}
                    >
                      远程桌面
                    </Button>
                  ) : null}
                  <Button
                    size="small"
                    type={isActive ? 'primary' : 'default'}
                    loading={isSelfCheck && selfChecking}
                    icon={isSelfCheck ? <SafetyCertificateOutlined /> : undefined}
                    onClick={() => handleStepAction(step)}
                  >
                    {isSelfCheck && step.done ? '重新检测' : step.action_label}
                  </Button>
                </Flex>
              </div>

              {isSelfCheck && selfCheckResult ? (
                <SelfCheckPanel result={selfCheckResult} compact />
              ) : null}
            </div>
          )
        })}
      </div>

      <Flex align="center" gap={6} wrap className="onboarding-optional-bar">
        <Text type="secondary" style={{ fontSize: 12 }}>
          按需配置（不用一开始全填）：
        </Text>
        {state.optional_configs.map((cfg) => (
          <Tooltip key={cfg.key} title={cfg.hint}>
            <Tag
              color={cfg.configured ? 'green' : 'default'}
              style={{ margin: 0, cursor: 'pointer', fontSize: 11 }}
              onClick={() => navigate(cfg.target_path)}
            >
              {cfg.title} · {cfg.configured ? '已配置' : '按需'}
            </Tag>
          </Tooltip>
        ))}
      </Flex>
    </section>
  )
}
