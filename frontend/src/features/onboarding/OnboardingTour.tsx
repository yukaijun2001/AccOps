import React, { useMemo } from 'react'
import { Tour, type TourProps } from 'antd'

import { useOnboarding } from './onboardingContext'

function queryTourTarget(selector: string): HTMLElement | null {
  const el = document.querySelector<HTMLElement>(selector)
  if (!el) return null
  // 移动端侧栏收起时 Sider 宽度为 0，菜单项可能仍保留内部宽度，需要显式判空
  if (el.closest('.mobile-sider.ant-layout-sider-collapsed')) return null
  const target = el.closest<HTMLElement>('.ant-menu-item') ?? el
  const rect = target.getBoundingClientRect()
  if (rect.width === 0 || rect.height === 0 || rect.right <= 0 || rect.left >= window.innerWidth) {
    return null
  }
  return target
}

export const OnboardingTour: React.FC = () => {
  const { tourOpen, closeTour } = useOnboarding()

  const steps = useMemo<TourProps['steps']>(
    () => [
      {
        title: '1. 仪表盘（每天先看这里）',
        description:
          '集中展示账号总数、美区覆盖率、家庭组剩余空位、后台运行任务和待处理提醒，一眼掌握全局状态。',
        placement: 'right',
        target: () => queryTourTarget('[data-tour="nav-dashboard"]')!,
      },
      {
        title: '2. 账号管理（核心操作区）',
        description:
          '在这里批量导入账号、一键自动登录保存 Cookies、免开浏览器秒测美区，还可以切换「按组」视图一眼看清谁管谁。',
        placement: 'right',
        target: () => queryTourTarget('[data-tour="nav-accounts"]')!,
      },
      {
        title: '3. 分组管理（家庭组与改美区）',
        description:
          '把美区主号设为管理员建组，批量邀请同地区成员、一键帮非美区账号改美区、以及自动换号都在这里完成。',
        placement: 'right',
        target: () => queryTourTarget('[data-tour="nav-groups"]')!,
      },
      {
        title: '4. 接码管理（按需配置）',
        description:
          '只有账号登录或验证要求填手机号收短信时，才需要来这里配置接码平台，平时可以跳过。',
        placement: 'right',
        target: () => queryTourTarget('[data-tour="nav-sms"]')!,
      },
      {
        title: '5. 系统设置（按需配置）',
        description:
          '配置改美区/年龄认证默认卡信息、管理浏览器缓存自动清理、切换调试或无头模式以及 CLIProxyAPI 凭证同步。',
        placement: 'right',
        target: () => queryTourTarget('[data-tour="nav-settings"]')!,
      },
      {
        title: '6. 环境配置（一般保持默认）',
        description:
          '不论 Docker 网页部署还是独立 Mac 客户端，基础运行配置都会由运行环境托管；通常只需按需调整登录有效期、Google OAuth，或网页部署的访问端口。',
        placement: 'right',
        target: () => queryTourTarget('[data-tour="nav-environment"]')!,
      },
      {
        title: '7. 人工验证入口（过验证码神器）',
        description:
          '自动登录遇到 Google 图片验证码或安全确认时，点这里打开人工验证入口：Docker 版显示远程画面，独立 Mac 客户端会聚焦本机自动化 Chrome 窗口，完成后继续自动执行。',
        placement: 'bottomRight',
        target: () => queryTourTarget('[data-tour="header-vnc"]')!,
      },
      {
        title: '8. 使用引导（随时回来查）',
        description:
          '忘记操作步骤、想做环境/Google 连通性自检，或查看小白避坑指南，随时点这里打开引导抽屉。',
        placement: 'bottomRight',
        target: () => queryTourTarget('[data-tour="header-guide"]')!,
      },
    ],
    [],
  )

  return (
    <Tour
      open={tourOpen}
      onClose={closeTour}
      onFinish={closeTour}
      steps={steps}
      indicatorsRender={(current, total) => (
        <span>
          第 {current + 1} / {total} 步
        </span>
      )}
    />
  )
}
