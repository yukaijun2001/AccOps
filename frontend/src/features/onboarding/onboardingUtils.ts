import type { OnboardingState, OnboardingStep } from '@/api/onboarding'

export type OnboardingDrawerTab = 'checklist' | 'faq'

export function getOnboardingPercent(state: OnboardingState | null): number {
  if (!state || state.total_steps <= 0) return 0
  return Math.round((state.completed_count / state.total_steps) * 100)
}

export function getNextRecommendedStep(state: OnboardingState | null): OnboardingStep | null {
  if (!state) return null
  return state.steps.find((step) => !step.done) ?? null
}

export const IMPORT_FORMAT_SAMPLE = [
  'user01@example.com----MyPass123----recovery01@example.com----JBSWY3DPEHPK3PXP',
  'user02@example.com----MyPass456----recovery02@example.com',
].join('\n')

export interface NoviceFaqItem {
  key: string
  question: string
  summary: string
  bullets: string[]
  showCopySample?: boolean
  showRemoteDesktopAction?: boolean
}

export const NOVICE_FAQ_ITEMS: readonly NoviceFaqItem[] = [
  {
    key: 'import-format',
    question: '账号批量导入格式怎么写？少几个字段行不行？',
    summary: '每行写一个账号，用四个减号 ----（或竖线 |）隔开，系统会自动识别字段类型。',
    bullets: [
      '最少只需要「邮箱----密码」，辅助邮箱和 2FA 密钥有就填、没有可以留空。',
      '第 3 段开始自动识别：带 @ 认作辅助邮箱，http 开头认作备注链接，其余认作 2FA 密钥。',
      '已经存在的邮箱会自动跳过，不用担心重复导入覆盖数据。',
    ],
    showCopySample: true,
  },
  {
    key: 'manual-verification',
    question: '自动登录卡在 Google 验证码或安全确认怎么办？',
    summary: '不用慌，AccOps 提供统一的人工验证入口，会按当前运行方式打开可见的验证浏览器或远程画面。',
    bullets: [
      '点击顶部右上角的「人工验证」，或直接点账号行内亮起的显示器图标。',
      'Docker 版可直接在远程画面中操作；独立 Mac 客户端会打开或聚焦本机自动化 Chrome。像操作自己电脑一样完成滑块、点选图片或点「确认」。',
      '通过验证后按窗口提示点击继续操作，程序就会接着自动执行当前任务！',
    ],
    showRemoteDesktopAction: true,
  },
  {
    key: 'region-us',
    question: '为什么要统一「美区 US」？改区时绑卡提示被拒绝正常吗？',
    summary: 'Google 家庭组要求管理员和成员位于同一个国家/地区，否则成员接受邀请会失败。',
    bullets: [
      '拿到一批账号后，先在账号管理点「检测地区」（纯 HTTP 秒测，不开浏览器），本来就是美区的账号会直接显示绿色「美区 US」，无需再改。',
      '非美区账号在「分组详情」中执行一键改美区即可；注意卡信息在绑定阶段哪怕被银行拒绝，Google 付款资料的国家也往往已成功切换为美国，系统会自动复核地区。',
      '如果没有 Cookies 或你已经明确知道某些号是美区，也可以勾选后点「标地区」手动标记。',
    ],
  },
  {
    key: 'family-view',
    question: '账号多了以后，怎么一眼看清谁是谁的成员、谁是谁的管理？',
    summary: '在「账号管理」右上角可以把列表从「平铺」切换到「按组」视图。',
    bullets: [
      '「平铺」模式下，每个成员都会直接写明「→ 管理员前缀」，鼠标移到任意一行会自动高亮同组所有账号。',
      '点击「家庭组」列的标签会弹出整组名单卡片，支持一键「仅看本组」或直达「分组详情」。',
      '切到「按组」视图后，管理员作父行、名下成员缩进排在下面，同一家庭组绝不会被分页拆开。',
    ],
  },
  {
    key: 'docker-network',
    question: '新设备自检提示「无法连接 Google」怎么排查？',
    summary: '自动化浏览器与 HTTP 探测需要能访问 accounts.google.com 与 payments.google.com。',
    bullets: [
      '确认当前电脑或服务器本身能正常打开 Google；如果开了本地代理软件，请勾选「允许局域网连接 (Allow LAN)」。',
      '使用 Docker 部署时，容器访问宿主机代理请填写 host.docker.internal:端口；独立 Mac 客户端沿用本机网络和代理设置。',
      '配置好网络后，回到「上手清单」再点一次「一键检测环境」，全部变绿即可开始使用。',
    ],
  },
]
