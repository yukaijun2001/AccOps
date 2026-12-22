import React from 'react'
import {
  Alert,
  App,
  Button,
  Card,
  Collapse,
  Divider,
  Drawer,
  Flex,
  Grid,
  Progress,
  Segmented,
  Space,
  Switch,
  Tag,
  Typography,
} from 'antd'
import {
  CheckOutlined,
  CompassOutlined,
  CopyOutlined,
  DesktopOutlined,
  PlayCircleOutlined,
  QuestionCircleOutlined,
  SafetyCertificateOutlined,
} from '@ant-design/icons'
import { useNavigate } from 'react-router-dom'

import type { OnboardingStep } from '@/api/onboarding'
import { useOnboarding } from './onboardingContext'
import {
  getNextRecommendedStep,
  getOnboardingPercent,
  IMPORT_FORMAT_SAMPLE,
  NOVICE_FAQ_ITEMS,
  type OnboardingDrawerTab,
} from './onboardingUtils'
import { SelfCheckPanel } from './SelfCheckPanel'
import './onboarding.css'

const { Text, Paragraph } = Typography

export const OnboardingDrawer: React.FC = () => {
  const { message } = App.useApp()
  const navigate = useNavigate()
  const screens = Grid.useBreakpoint()
  const isMobile = screens.md === false

  const {
    state,
    selfChecking,
    selfCheckResult,
    updatingDismissed,
    drawerOpen,
    drawerTab,
    closeDrawer,
    setDrawerTab,
    runSelfCheck,
    setDismissed,
    startTour,
    openRemoteDesktop,
  } = useOnboarding()

  const percent = getOnboardingPercent(state)
  const nextStep = getNextRecommendedStep(state)

  const copyText = (text: string, label: string) => {
    navigator.clipboard.writeText(text).then(
      () => message.success(`${label}已复制`),
      () => message.error('复制失败，请手动选中复制'),
    )
  }

  const handleStepAction = (step: OnboardingStep) => {
    if (step.action_type === 'self_check') {
      void runSelfCheck()
      return
    }
    if (step.target_path) {
      closeDrawer()
      navigate(step.target_path)
    }
  }

  const renderChecklistTab = () => (
    <Flex vertical gap={14}>
      <Card size="small" style={{ borderRadius: 10 }}>
        <Flex justify="space-between" align="center" gap={8} wrap>
          <div>
            <Text strong style={{ fontSize: 14 }}>
              新设备上手进度
            </Text>
            <Text type="secondary" style={{ display: 'block', fontSize: 12 }}>
              {state?.all_completed
                ? '恭喜，全部 5 步上手任务已经完成！'
                : '跟着清单一步一步点，零基础也能快速跑通'}
            </Text>
          </div>
          <Tag color={state?.all_completed ? 'success' : 'blue'} style={{ margin: 0 }}>
            {state?.completed_count ?? 0} / {state?.total_steps ?? 5}
          </Tag>
        </Flex>
        <Progress
          percent={percent}
          size="small"
          strokeColor={{ from: '#1677ff', to: '#52c41a' }}
          style={{ marginTop: 10, marginBottom: 10 }}
        />
        <Flex gap={8} wrap>
          <Button
            size="small"
            type="primary"
            ghost
            icon={<SafetyCertificateOutlined />}
            loading={selfChecking}
            onClick={() => void runSelfCheck()}
          >
            一键检测环境与 Google
          </Button>
          <Button
            size="small"
            icon={<PlayCircleOutlined />}
            onClick={startTour}
          >
            界面功能导览
          </Button>
        </Flex>
        <SelfCheckPanel result={selfCheckResult} compact />
      </Card>

      <div className="onboarding-step-list" style={{ marginTop: 0 }}>
        {(state?.steps ?? []).map((step, index) => {
          const isActive = nextStep?.key === step.key
          const isSelfCheck = step.action_type === 'self_check'
          return (
            <div
              key={step.key}
              className={`onboarding-step-row${step.done ? ' is-done' : ''}${isActive ? ' is-active' : ''}`}
              style={{ flexDirection: 'column', alignItems: 'stretch' }}
            >
              <Flex justify="space-between" align="flex-start" gap={8}>
                <Flex align="flex-start" gap={8} style={{ flex: 1, minWidth: 0 }}>
                  <span className={`onboarding-step-index${step.done ? ' is-done' : ''}`}>
                    {step.done ? <CheckOutlined style={{ fontSize: 11 }} /> : index + 1}
                  </span>
                  <div style={{ minWidth: 0 }}>
                    <Text strong style={{ fontSize: 13 }}>
                      {step.title}
                    </Text>
                    <Text type="secondary" style={{ display: 'block', fontSize: 12, marginTop: 2 }}>
                      {step.description}
                    </Text>
                    {step.detail ? (
                      <Text type="secondary" style={{ display: 'block', fontSize: 11, marginTop: 2 }}>
                        {step.detail}
                      </Text>
                    ) : null}
                  </div>
                </Flex>
              </Flex>
              <Flex justify="flex-end" gap={6} style={{ marginTop: 8 }}>
                {step.key === 'login_cookies' ? (
                  <Button
                    size="small"
                    icon={<DesktopOutlined />}
                    onClick={() => {
                      closeDrawer()
                      openRemoteDesktop()
                    }}
                  >
                    远程桌面
                  </Button>
                ) : null}
                <Button
                  size="small"
                  type={isActive ? 'primary' : 'default'}
                  loading={isSelfCheck && selfChecking}
                  onClick={() => handleStepAction(step)}
                >
                  {isSelfCheck && step.done ? '重新检测' : step.action_label}
                </Button>
              </Flex>
            </div>
          )
        })}
      </div>

      {state ? (
        <Card size="small" style={{ borderRadius: 10 }}>
          <Text strong style={{ fontSize: 13, display: 'block', marginBottom: 8 }}>
            按需进阶配置（用到时再配）
          </Text>
          <Flex vertical gap={8}>
            {state.optional_configs.map((cfg) => (
              <Flex key={cfg.key} justify="space-between" align="center" gap={8}>
                <div style={{ minWidth: 0 }}>
                  <Flex align="center" gap={6}>
                    <Text style={{ fontSize: 12.5 }}>{cfg.title}</Text>
                    <Tag
                      color={cfg.configured ? 'green' : 'default'}
                      style={{ margin: 0, fontSize: 10, lineHeight: '16px' }}
                    >
                      {cfg.configured ? '已配置' : '按需'}
                    </Tag>
                  </Flex>
                  <Text type="secondary" style={{ fontSize: 11.5 }}>
                    {cfg.hint}
                  </Text>
                </div>
                <Button
                  size="small"
                  type="link"
                  onClick={() => {
                    closeDrawer()
                    navigate(cfg.target_path)
                  }}
                >
                  前往
                </Button>
              </Flex>
            ))}
          </Flex>
          <Divider style={{ margin: '12px 0' }} />
          <Flex justify="space-between" align="center">
            <div>
              <Text style={{ fontSize: 12.5 }}>在仪表盘显示上手卡片</Text>
              <Text type="secondary" style={{ display: 'block', fontSize: 11 }}>
                全部 5 步完成后卡片会自动收起
              </Text>
            </div>
            <Switch
              size="small"
              checked={!state.dismissed}
              loading={updatingDismissed}
              onChange={(checked) => void setDismissed(!checked)}
            />
          </Flex>
        </Card>
      ) : null}
    </Flex>
  )

  const renderFaqTab = () => (
    <Flex vertical gap={12}>
      <Alert
        type="info"
        showIcon
        title="零基础高频问题速查"
        description="把最容易卡壳的 5 个问题都整理在这里了，照着做基本零踩坑。"
      />
      <Collapse
        defaultActiveKey={['import-format', 'novnc-captcha']}
        items={NOVICE_FAQ_ITEMS.map((item) => ({
          key: item.key,
          label: <Text strong style={{ fontSize: 13 }}>{item.question}</Text>,
          children: (
            <div>
              <Paragraph style={{ fontSize: 12.5, marginBottom: 8 }}>
                {item.summary}
              </Paragraph>
              <ul style={{ paddingLeft: 18, margin: '0 0 8px', fontSize: 12 }}>
                {item.bullets.map((line) => (
                  <li key={line} style={{ marginBottom: 4 }}>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      {line}
                    </Text>
                  </li>
                ))}
              </ul>
              {item.showCopySample ? (
                <div>
                  <div className="onboarding-code-block">{IMPORT_FORMAT_SAMPLE}</div>
                  <Space size={8}>
                    <Button
                      size="small"
                      icon={<CopyOutlined />}
                      onClick={() => copyText(IMPORT_FORMAT_SAMPLE, '导入示例')}
                    >
                      复制格式示例
                    </Button>
                    <Button
                      size="small"
                      type="primary"
                      ghost
                      onClick={() => {
                        closeDrawer()
                        navigate('/accounts?action=import')
                      }}
                    >
                      打开批量导入
                    </Button>
                  </Space>
                </div>
              ) : null}
              {item.showRemoteDesktopAction ? (
                <Button
                  size="small"
                  type="primary"
                  ghost
                  icon={<DesktopOutlined />}
                  onClick={() => {
                    closeDrawer()
                    openRemoteDesktop()
                  }}
                >
                  现在打开远程桌面 (noVNC)
                </Button>
              ) : null}
            </div>
          ),
        }))}
      />
    </Flex>
  )

  return (
    <Drawer
      title={
        <Flex align="center" gap={8}>
          <CompassOutlined style={{ color: '#1677ff' }} />
          <span>AccOps 新手使用引导</span>
        </Flex>
      }
      placement="right"
      width={isMobile ? '100%' : 500}
      open={drawerOpen}
      onClose={closeDrawer}
      styles={{ body: { paddingTop: 12 } }}
    >
      <Segmented
        block
        value={drawerTab}
        onChange={(v) => setDrawerTab(v as OnboardingDrawerTab)}
        style={{ marginBottom: 14 }}
        options={[
          { label: <Space size={4}><CompassOutlined />上手清单</Space>, value: 'checklist' },
          { label: <Space size={4}><QuestionCircleOutlined />小白避坑</Space>, value: 'faq' },
        ]}
      />
      {drawerTab === 'checklist' ? renderChecklistTab() : renderFaqTab()}
    </Drawer>
  )
}
