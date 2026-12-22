import React, { useState } from 'react';
import { Layout, Menu, Button, Typography, Tooltip, Segmented, Grid } from 'antd';
import { Outlet, useNavigate, useLocation } from 'react-router-dom';
import {
  DashboardOutlined,
  IdcardOutlined,
  TeamOutlined,
  LogoutOutlined,
  SettingOutlined,
  ControlOutlined,
  PhoneOutlined,
  DesktopOutlined,
  SunOutlined,
  MoonOutlined,
  MenuOutlined,
} from '@ant-design/icons';
import { theme as antTheme } from 'antd';
import { useThemeMode, type ThemeMode } from '@/hooks/useThemeMode';
import ErrorBoundary from '@/components/ErrorBoundary';
import { RemoteDesktopModal } from '@/features/browser/components/RemoteDesktopModal';
import './MainLayout.css';

const { Header, Sider, Content } = Layout;
const { Text } = Typography;

interface MainLayoutProps {
  onLogout: () => void;
}

const menuItems = [
  { key: 'dashboard', icon: <DashboardOutlined />, label: '仪表盘' },
  { key: 'accounts', icon: <IdcardOutlined />, label: '账号管理' },
  { key: 'groups', icon: <TeamOutlined />, label: '分组管理' },
  { key: 'sms', icon: <PhoneOutlined />, label: '接码管理' },
  { key: 'settings', icon: <SettingOutlined />, label: '系统设置' },
  { key: 'environment', icon: <ControlOutlined />, label: '环境配置' },
];

const pageTitles: Record<string, string> = {
  dashboard: '仪表盘',
  accounts: '账号管理',
  groups: '分组管理',
  sms: '接码管理',
  settings: '系统设置',
  environment: '环境配置',
};

const menuKeyToPath: Record<string, string> = {
  dashboard: '/dashboard',
  accounts: '/accounts',
  groups: '/groups',
  sms: '/sms',
  settings: '/settings',
  environment: '/environment',
};

const themeModeOptions = [
  { label: <DesktopOutlined />, value: 'system' },
  { label: <SunOutlined />, value: 'light' },
  { label: <MoonOutlined />, value: 'dark' },
];

const MainLayout: React.FC<MainLayoutProps> = ({ onLogout }) => {
  const screens = Grid.useBreakpoint();
  const isMobile = screens.md === false;
  const [desktopCollapsed, setDesktopCollapsed] = useState(false);
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const [remoteDesktopOpen, setRemoteDesktopOpen] = useState(false);
  const navigate = useNavigate();
  const location = useLocation();
  const { token: themeToken } = antTheme.useToken();
  const { mode, isDark, setMode } = useThemeMode();

  const pathSegment = location.pathname.split('/')[1] || 'dashboard';
  const selectedKey = Object.keys(menuKeyToPath).includes(pathSegment) ? pathSegment : 'dashboard';
  const pageTitle = pageTitles[selectedKey] || '仪表盘';

  const handleMenuClick = ({ key }: { key: string }) => {
    const path = menuKeyToPath[key];
    if (path) navigate(path);
    if (isMobile) setMobileMenuOpen(false);
  };

  const borderColor = themeToken.colorBorderSecondary;
  const siderCollapsed = isMobile ? !mobileMenuOpen : desktopCollapsed;

  return (
    <Layout style={{ height: '100vh', overflow: 'hidden' }}>
      {isMobile && mobileMenuOpen && (
        <div
          className="mobile-sider-mask"
          onClick={() => setMobileMenuOpen(false)}
          aria-hidden="true"
        />
      )}
      <Sider
        collapsible={!isMobile}
        collapsed={siderCollapsed}
        collapsedWidth={isMobile ? 0 : 80}
        trigger={isMobile ? null : undefined}
        onCollapse={setDesktopCollapsed}
        theme={isDark ? 'dark' : 'light'}
        width={200}
        className={isMobile ? 'mobile-sider' : undefined}
        style={{
          borderRight: `1px solid ${borderColor}`,
          height: '100vh',
          overflow: 'auto',
        }}
      >
        <div className="logo-header" style={{ borderBottomColor: borderColor }}>
          <img src="/logo-64.png" alt="AccOps" className="logo-icon" />
          {!siderCollapsed && (
            <Text strong style={{ fontSize: 15, whiteSpace: 'nowrap' }}>
              账号管理
            </Text>
          )}
        </div>

        <Menu
          mode="inline"
          selectedKeys={[selectedKey]}
          onClick={handleMenuClick}
          items={menuItems}
          style={{ border: 'none', marginTop: 8 }}
        />
      </Sider>

      <Layout style={{ height: '100vh', overflow: 'hidden' }}>
        <Header
          className="main-header"
          style={{
            background: themeToken.colorBgContainer,
            borderBottomColor: borderColor,
          }}
        >
          <div className="header-left">
            {isMobile && (
              <Button
                type="text"
                size="small"
                icon={<MenuOutlined />}
                aria-label="展开导航菜单"
                onClick={() => setMobileMenuOpen((prev) => !prev)}
                style={{ color: themeToken.colorText }}
              />
            )}
            <Text strong style={{ fontSize: 16, whiteSpace: 'nowrap' }}>
              {pageTitle}
            </Text>
          </div>
          <div className="header-right">
            <Tooltip title="打开容器远程桌面 (noVNC)">
              <Button
                type="text"
                size="small"
                icon={<DesktopOutlined />}
                onClick={() => setRemoteDesktopOpen(true)}
                style={{ color: themeToken.colorTextSecondary }}
              >
                <span className="header-action-text">远程桌面</span>
              </Button>
            </Tooltip>
            <Segmented
              size="small"
              options={themeModeOptions}
              value={mode}
              onChange={(v) => setMode(v as ThemeMode)}
            />
            <Tooltip title="退出登录">
              <Button
                type="text"
                icon={<LogoutOutlined />}
                onClick={onLogout}
                style={{ color: themeToken.colorTextTertiary }}
              >
                <span className="header-action-text">退出</span>
              </Button>
            </Tooltip>
          </div>
        </Header>

        <Content className="content-wrapper">
          <div
            className="site-layout-content"
            style={{
              background: themeToken.colorBgContainer,
              boxShadow: isDark
                ? '0 1px 4px rgba(0, 0, 0, 0.2)'
                : '0 1px 4px rgba(0, 0, 0, 0.04)',
            }}
          >
            <ErrorBoundary>
              <Outlet />
            </ErrorBoundary>
          </div>
        </Content>
      </Layout>
      <RemoteDesktopModal
        open={remoteDesktopOpen}
        target={remoteDesktopOpen ? {} : null}
        onClose={() => setRemoteDesktopOpen(false)}
      />
    </Layout>
  );
};

export default MainLayout;
