import { useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent } from 'react';
import { Badge, Button, Drawer, Grid, Layout, Segmented, Tooltip } from 'antd';
import { NavLink, Outlet, useLocation } from 'react-router-dom';
import {
  CompassOutlined, DesktopOutlined, LogoutOutlined, MenuFoldOutlined,
  MenuOutlined, MenuUnfoldOutlined, MoonOutlined, SunOutlined,
} from '@ant-design/icons';
import { useThemeMode, type ThemeMode } from '@/hooks/useThemeMode';
import ErrorBoundary from '@/components/ErrorBoundary';
import PageSwitcher from '@/components/PageSwitcher';
import { RemoteDesktopModal } from '@/features/browser/components/RemoteDesktopModal';
import { OnboardingProvider } from '@/features/onboarding/OnboardingProvider';
import { useOnboarding } from '@/features/onboarding/onboardingContext';
import { OnboardingDrawer } from '@/features/onboarding/OnboardingDrawer';
import { OnboardingTour } from '@/features/onboarding/OnboardingTour';
import UpdateBanner from '@/features/update/UpdateBanner';
import DesktopUpdateBanner from '@/features/update/DesktopUpdateBanner';
import DesktopVersionControl from '@/features/update/DesktopVersionControl';
import { pages } from './pages';
import './MainLayout.css';

const { Header, Sider, Content } = Layout;

function Brand({ collapsed = false }: { collapsed?: boolean }) {
  return (
    <div className="app-brand">
      <img src="/logo-64.png" width={32} height={32} alt={collapsed ? 'AccOps' : ''} />
      {!collapsed && 'AccOps'}
    </div>
  );
}

function ThemePicker({ compact = false }: { compact?: boolean }) {
  const { mode, setMode } = useThemeMode();
  return (
    <Segmented<ThemeMode>
      className="theme-picker" aria-label="主题模式" value={mode} onChange={setMode} block={!compact}
      options={[
        { value: 'system' as const, title: '跟随系统', icon: <DesktopOutlined aria-hidden="true" /> },
        { value: 'light' as const, title: '浅色', icon: <SunOutlined aria-hidden="true" /> },
        { value: 'dark' as const, title: '深色', icon: <MoonOutlined aria-hidden="true" /> },
      ].map(({ value, title, icon }) => ({
        value, icon: compact ? icon : undefined, tooltip: compact ? title : undefined,
        label: <span className={compact ? 'sr-only' : undefined}>{title}</span>,
      }))}
    />
  );
}

function Navigation({ collapsed = false, onSelect }: { collapsed?: boolean; onSelect?: () => void }) {
  const nav = useRef<HTMLElement>(null);
  const [target, setTarget] = useState<HTMLAnchorElement | null>(null);

  // 一块背景跟随指针和键盘，不改变链接的布局或原生打开方式。
  useLayoutEffect(() => {
    const root = nav.current;
    if (!target || !root) return;
    const position = () => {
      root.style.setProperty('--nav-top', target.offsetTop + 'px');
      root.style.setProperty('--nav-height', target.offsetHeight + 'px');
    };
    position();
    const resize = new ResizeObserver(position);
    resize.observe(root);
    resize.observe(target);
    const clear = () => setTarget(null);
    window.addEventListener('blur', clear);
    return () => {
      resize.disconnect();
      window.removeEventListener('blur', clear);
    };
  }, [target]);

  function moveFocus(event: KeyboardEvent<HTMLElement>) {
    if (event.altKey || event.metaKey || event.ctrlKey || event.shiftKey) return;
    const links = Array.from(event.currentTarget.querySelectorAll('a'));
    const current = links.indexOf(event.target as HTMLAnchorElement);
    if (current < 0) return;
    const positions: Record<string, number> = {
      ArrowDown: (current + 1) % links.length,
      ArrowUp: (current - 1 + links.length) % links.length,
      Home: 0, End: links.length - 1,
    };
    const next = links[positions[event.key]];
    if (next) {
      event.preventDefault();
      next.focus();
    }
  }

  return (
    <nav ref={nav} aria-label="主导航" className="app-navigation" data-highlight={Boolean(target)}
      onKeyDown={moveFocus} onPointerLeave={() => setTarget(null)}
      onBlur={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) setTarget(null); }}>
      {pages.map(({ key, path, icon: Icon, title }) => (
        <Tooltip key={key} placement="right" title={collapsed ? title : null}>
          <NavLink to={path} data-tour={'nav-' + key} aria-label={title} onClick={onSelect}
            onPointerEnter={(event) => { if (event.pointerType === 'mouse') setTarget(event.currentTarget); }}
            onFocus={(event) => setTarget(event.currentTarget)}>
            <Icon aria-hidden="true" />
            {!collapsed && <span>{title}</span>}
          </NavLink>
        </Tooltip>
      ))}
    </nav>
  );
}

interface MainLayoutProps {
  onLogout: () => void;
}

function MobileNavigation({ onLogout }: MainLayoutProps) {
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const close = () => setOpen(false);
  return (
    <>
      <Button ref={trigger} type="text" icon={<MenuOutlined />} aria-label="展开导航菜单"
        aria-expanded={open} aria-haspopup="dialog" onClick={() => setOpen(true)} />
      <Drawer rootClassName="app-nav-drawer" title={<Brand />} open={open} onClose={close}
        afterOpenChange={(shown) => {
          if (!shown) {
            // rc-drawer restores focus after this callback. Queue our own
            // restore one tick later so keyboard users reliably return to the
            // button that opened the navigation.
            window.setTimeout(() => {
              trigger.current?.focus({ preventScroll: true });
            }, 0);
          }
        }}
        placement="left" closable={{ placement: 'end' }} size="min(304px, 90vw)" destroyOnHidden
        footer={<><ThemePicker /><Button type="text" icon={<LogoutOutlined />} block onClick={onLogout}>退出登录</Button></>}>
        <Navigation onSelect={close} />
      </Drawer>
    </>
  );
}

interface ShellProps extends MainLayoutProps {
  collapsed: boolean;
  onToggle: () => void;
  onOpenRemoteDesktop: () => void;
}

function MainLayoutShell({ onLogout, collapsed, onToggle, onOpenRemoteDesktop }: ShellProps) {
  const { pathname } = useLocation();
  const mobile = Grid.useBreakpoint().md === false;
  const { state, openDrawer } = useOnboarding();
  const segment = pathname.split('/')[1];
  const current = pages.find((page) => page.key === segment) ?? pages[0];
  const content = useRef<HTMLElement>(null);
  const toggleLabel = collapsed ? '展开侧栏' : '收起侧栏';

  useLayoutEffect(() => { content.current?.scrollTo(0, 0); }, [pathname]);

  useEffect(() => {
    document.title = current.title + ' · AccOps';
    return () => { document.title = 'AccOps'; };
  }, [current.title]);

  return (
    <Layout className="main-layout-root" data-page={current.key} hasSider={!mobile}>
      {!mobile && (
        <Sider className="app-sider" width={214} collapsedWidth={72} collapsed={collapsed} trigger={null}>
          <Brand collapsed={collapsed} />
          <Navigation collapsed={collapsed} />
          <div className="app-sider-footer">
            <Tooltip title={collapsed ? '退出登录' : null} placement="right">
              <Button type="text" block icon={<LogoutOutlined />} aria-label="退出登录" onClick={onLogout}>
                {!collapsed && '退出登录'}
              </Button>
            </Tooltip>
          </div>
        </Sider>
      )}
      <Layout className="app-workspace">
        <Header className="main-header">
          <div className="header-left">
            {mobile ? <MobileNavigation onLogout={onLogout} /> : (
              <Tooltip title={toggleLabel}>
                <Button type="text" icon={collapsed ? <MenuUnfoldOutlined /> : <MenuFoldOutlined />}
                  aria-label={toggleLabel} aria-expanded={!collapsed} onClick={onToggle} />
              </Tooltip>
            )}
            <h1>{current.title}</h1>
          </div>
          <div className="header-right">
            <PageSwitcher />
            <DesktopVersionControl />
            <Tooltip title="打开人工验证浏览器或远程桌面">
              <Button type="text" aria-label="人工验证" data-tour="header-vnc"
                icon={<DesktopOutlined />} onClick={onOpenRemoteDesktop}>
                <span className="header-action-text">人工验证</span>
              </Button>
            </Tooltip>
            <Tooltip title="使用引导与环境检测">
              <Button type="text" aria-label="使用引导" data-tour="header-guide"
                icon={<Badge dot={Boolean(state?.should_show_banner)} offset={[-2, 2]}><CompassOutlined /></Badge>}
                onClick={() => openDrawer('checklist')}>
                <span className="header-action-text">使用引导</span>
              </Button>
            </Tooltip>
            {!mobile && <ThemePicker compact />}
          </div>
        </Header>
        <Content ref={content} className="content-wrapper" aria-label={current.title}>
          {window.accopsDesktop?.updater ? <DesktopUpdateBanner /> : <UpdateBanner />}
          <div className="site-layout-content" key={current.key}>
            <ErrorBoundary><Outlet /></ErrorBoundary>
          </div>
        </Content>
      </Layout>
      <OnboardingDrawer />
      <OnboardingTour />
    </Layout>
  );
}

export default function MainLayout({ onLogout }: MainLayoutProps) {
  const [collapsed, setCollapsed] = useState(false);
  const [remoteDesktopOpen, setRemoteDesktopOpen] = useState(false);
  const openDesktop = () => setRemoteDesktopOpen(true);

  return (
    <OnboardingProvider onBeforeStartTour={() => setCollapsed(false)} onOpenRemoteDesktop={openDesktop}>
      <MainLayoutShell onLogout={onLogout} collapsed={collapsed} onToggle={() => setCollapsed(!collapsed)}
        onOpenRemoteDesktop={openDesktop} />
      <RemoteDesktopModal open={remoteDesktopOpen} target={remoteDesktopOpen ? {} : null}
        onClose={() => setRemoteDesktopOpen(false)} />
    </OnboardingProvider>
  );
}
