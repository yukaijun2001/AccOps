import {
  ControlOutlined,
  DashboardOutlined,
  IdcardOutlined,
  PhoneOutlined,
  SettingOutlined,
  TeamOutlined,
} from '@ant-design/icons';

/** 导航菜单与快速切换共用同一份标题、路径和图标。 */
export const pages = [
  { key: 'dashboard', title: '仪表盘', path: '/dashboard', icon: DashboardOutlined, keywords: '总览 运营 首页 yibiaopan ybp home overview' },
  { key: 'accounts', title: '账号管理', path: '/accounts', icon: IdcardOutlined, keywords: '帐号 账户 账号列表 zhanghaoguanli zhgl' },
  { key: 'groups', title: '分组管理', path: '/groups', icon: TeamOutlined, keywords: '家庭组 fenzuguanli jiatingzu fzgl family' },
  { key: 'sms', title: '接码管理', path: '/sms', icon: PhoneOutlined, keywords: '短信 jiemaguanli jmgl duanxin phone' },
  { key: 'settings', title: '系统设置', path: '/settings', icon: SettingOutlined, keywords: '偏好 系统配置 xitongshezhi xtsz preferences' },
  { key: 'environment', title: '环境配置', path: '/environment', icon: ControlOutlined, keywords: '网络 端口 数据库 huanjingpeizhi hjpz network config' },
] as const;

export function findPages(query: string) {
  const terms = query.normalize('NFKC').toLowerCase().trim().split(/\s+/);
  return pages.filter(({ title, path, keywords }) => {
    const text = [title, path, keywords].join(' ');
    return terms.every((term) => text.includes(term));
  });
}
