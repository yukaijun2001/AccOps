import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  App,
  Button,
  Col,
  Flex,
  Row,
  Switch,
  Tag,
  Tooltip,
  Typography,
  theme as antTheme,
} from 'antd';
import {
  CheckCircleOutlined,
  ExclamationCircleOutlined,
  ReloadOutlined,
  SyncOutlined,
} from '@ant-design/icons';
import { useNavigate } from 'react-router-dom';

import { getDashboardStats } from '@/api';
import type { DashboardStats } from '@/api/dashboard';
import { useAutomationEvents } from '@/contexts/automationContext';
import {
  RemoteDesktopModal,
  type RemoteDesktopTarget,
} from '@/features/browser/components/RemoteDesktopModal';
import { DashboardKpiRow } from '@/features/dashboard/DashboardKpiRow';
import {
  AlertsPanel,
  GroupCapacityPanel,
  RecentAccountsPanel,
  RuntimeJobsPanel,
} from '@/features/dashboard/DashboardPanels';
import {
  DEFAULT_DASHBOARD_AUTO_REFRESH,
  formatClockTime,
} from '@/features/dashboard/dashboardUtils';
import { OnboardingBannerCard } from '@/features/onboarding/OnboardingBannerCard';
import '@/features/dashboard/dashboard.css';

const { Text } = Typography;

const AUTO_REFRESH_INTERVAL_MS = 10_000;

const DashboardPage: React.FC = () => {
  const { message } = App.useApp();
  const { token } = antTheme.useToken();
  const navigate = useNavigate();

  const [stats, setStats] = useState<DashboardStats | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [lastRefreshedAt, setLastRefreshedAt] = useState<Date | null>(null);
  const [autoRefresh, setAutoRefresh] = useState(DEFAULT_DASHBOARD_AUTO_REFRESH);
  const [remoteDesktopTarget, setRemoteDesktopTarget] = useState<RemoteDesktopTarget | null>(null);
  const [remoteDesktopOpen, setRemoteDesktopOpen] = useState(false);

  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const loadStats = useCallback(async (opts?: { silent?: boolean }) => {
    const silent = Boolean(opts?.silent);
    if (!silent) {
      setRefreshing(true);
    }
    try {
      const { data } = await getDashboardStats();
      if (!mountedRef.current) return;
      setStats(data);
      setLastRefreshedAt(new Date());
    } catch {
      if (!silent && mountedRef.current) {
        message.error('加载统计数据失败');
      }
    } finally {
      if (mountedRef.current) {
        setLoading(false);
        setRefreshing(false);
      }
    }
  }, [message]);

  useEffect(() => {
    void loadStats();
  }, [loadStats]);

  useEffect(() => {
    if (!autoRefresh) return;
    const timer = window.setInterval(() => {
      void loadStats({ silent: true });
    }, AUTO_REFRESH_INTERVAL_MS);
    return () => window.clearInterval(timer);
  }, [autoRefresh, loadStats]);

  useAutomationEvents({
    onSuccess: () => {
      void loadStats({ silent: true });
    },
    onFail: () => {
      void loadStats({ silent: true });
    },
  });

  const handleToggleAutoRefresh = (checked: boolean) => {
    setAutoRefresh(checked);
  };

  const handleOpenDesktop = (target?: RemoteDesktopTarget) => {
    setRemoteDesktopTarget(target ?? {});
    setRemoteDesktopOpen(true);
  };

  const alerts = stats?.alerts ?? [];
  const errorAlertCount = alerts.filter((a) => a.severity === 'error').length;
  const warningAlertCount = alerts.filter((a) => a.severity === 'warning').length;
  const queuedJobs = stats?.resources_summary?.queued_jobs ?? 0;
  const hasRuntimeActive =
    (stats?.runtime_summary?.running_jobs ?? 0) > 0 ||
    (stats?.runtime_summary?.running_browsers ?? 0) > 0 ||
    queuedJobs > 0;

  return (
    <div className="fade-in dashboard-page">
      {/* 顶部运营状态操作条 */}
      <Flex
        justify="space-between"
        align="center"
        gap={12}
        wrap
        style={{
          marginBottom: 16,
          padding: '10px 14px',
          borderRadius: 10,
          background: token.colorFillAlter,
          border: `1px solid ${token.colorBorderSecondary}`,
        }}
      >
        <Flex align="center" gap={10} wrap>
          <Text strong style={{ fontSize: 14 }}>
            运营总览
          </Text>
          {!loading && stats && (
            <>
              {alerts.length === 0 ? (
                <Tag color="success" icon={<CheckCircleOutlined />} style={{ margin: 0 }}>
                  全部就绪
                </Tag>
              ) : (
                <Tag
                  color={
                    errorAlertCount > 0
                      ? 'error'
                      : warningAlertCount > 0
                        ? 'warning'
                        : 'processing'
                  }
                  icon={<ExclamationCircleOutlined />}
                  style={{ margin: 0 }}
                >
                  {alerts.length} 类待处理
                </Tag>
              )}
              {hasRuntimeActive && (
                <Tag color="processing" icon={<SyncOutlined spin />} style={{ margin: 0 }}>
                  运行中
                </Tag>
              )}
              {queuedJobs > 0 && (
                <Tag color="gold" style={{ margin: 0 }}>
                  排队 {queuedJobs}
                </Tag>
              )}
            </>
          )}
        </Flex>

        <Flex align="center" gap={12} wrap>
          <Text type="secondary" className="dashboard-tabular" style={{ fontSize: 12 }}>
            更新于 {formatClockTime(lastRefreshedAt)}
          </Text>
          <Tooltip title="每 10 秒自动静默刷新一次仪表盘数据">
            <Flex align="center" gap={6}>
              <Text type="secondary" style={{ fontSize: 12 }}>
                自动刷新
              </Text>
              <Switch
                size="small"
                checked={autoRefresh}
                onChange={handleToggleAutoRefresh}
              />
            </Flex>
          </Tooltip>
          <Button
            size="small"
            icon={<ReloadOutlined />}
            loading={refreshing && !loading}
            onClick={() => void loadStats()}
          >
            刷新
          </Button>
        </Flex>
      </Flex>

      {/* 新设备快速上手引导卡片（全部 5 步完成或手动收起后自动隐藏） */}
      <OnboardingBannerCard />

      {/* 顶部 4 张 KPI 卡片 + 可选接码余额汇总条 */}
      <div className="dashboard-grid-wrap">
      <DashboardKpiRow
        stats={stats}
        loading={loading}
        onNavigate={(path) => navigate(path)}
        onOpenDesktop={() => handleOpenDesktop()}
      />

      {/* 中部两栏：家庭组容量一览 + 待处理与异常提醒 */}
      <Row gutter={[16, 16]} style={{ marginBottom: 16 }}>
        <Col xs={24} lg={13}>
          <GroupCapacityPanel
            items={stats?.groups_summary?.items ?? []}
            totalGroups={stats?.groups_summary?.total_groups ?? 0}
            loading={loading}
            onNavigate={(path) => navigate(path)}
          />
        </Col>
        <Col xs={24} lg={11}>
          <AlertsPanel
            alerts={alerts}
            loading={loading}
            onNavigate={(path) => navigate(path)}
          />
        </Col>
      </Row>

      {/* 下部两栏：最近后台自动化任务 + 最近更新账号（升级版） */}
      <Row gutter={[16, 16]} style={{ paddingBottom: 8 }}>
        <Col xs={24} lg={12}>
          <RuntimeJobsPanel
            runtime={stats?.runtime_summary ?? null}
            resources={stats?.resources_summary ?? null}
            loading={loading}
            onNavigate={(path) => navigate(path)}
            onOpenDesktop={handleOpenDesktop}
            onRefresh={() => loadStats({ silent: true })}
          />
        </Col>
        <Col xs={24} lg={12}>
          <RecentAccountsPanel
            accounts={stats?.recent_accounts ?? []}
            loading={loading}
            onNavigate={(path) => navigate(path)}
          />
        </Col>
      </Row>
      </div>

      <RemoteDesktopModal
        open={remoteDesktopOpen}
        target={remoteDesktopOpen ? remoteDesktopTarget : null}
        onClose={() => setRemoteDesktopOpen(false)}
      />
    </div>
  );
};

export default DashboardPage;
