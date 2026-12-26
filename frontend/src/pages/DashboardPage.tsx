import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  Alert,
  Button,
  Flex,
  Switch,
  Tag,
  Tooltip,
  Typography,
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
  const navigate = useNavigate();

  const [stats, setStats] = useState<DashboardStats | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [lastRefreshedAt, setLastRefreshedAt] = useState<Date | null>(null);
  const [autoRefresh, setAutoRefresh] = useState(DEFAULT_DASHBOARD_AUTO_REFRESH);
  const [remoteDesktopTarget, setRemoteDesktopTarget] = useState<RemoteDesktopTarget | null>(null);
  const [remoteDesktopOpen, setRemoteDesktopOpen] = useState(false);

  // 刷新、轮询和事件可能同时返回，禁止旧响应覆盖已经展示的新结果。
  const requests = useRef({ next: 0, applied: 0 });

  const loadStats = useCallback(async (opts?: { silent?: boolean }) => {
    const silent = Boolean(opts?.silent);
    const ids = requests.current;
    const requestId = ++ids.next;
    if (!silent) {
      setRefreshing(true);
    }
    try {
      const { data } = await getDashboardStats();
      if (requestId <= ids.applied) return;
      if (!data || !Array.isArray(data.alerts)) throw new Error('仪表盘数据不完整');
      setStats(data);
      setLoadFailed(false);
      setLastRefreshedAt(new Date());
    } catch {
      if (requestId > ids.applied) setLoadFailed(true);
    } finally {
      if (requestId > ids.applied) {
        ids.applied = requestId;
        setRefreshing(false);
      }
    }
  }, []);

  useEffect(() => {
    const ids = requests.current;
    void loadStats();
    return () => { ids.applied = ids.next; };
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

  const handleOpenDesktop = (target?: RemoteDesktopTarget) => {
    setRemoteDesktopTarget(target ?? {});
    setRemoteDesktopOpen(true);
  };

  const loading = !stats && !loadFailed;
  const alerts = stats?.alerts ?? [];
  const errorAlertCount = alerts.filter((a) => a.severity === 'error').length;
  const warningAlertCount = alerts.filter((a) => a.severity === 'warning').length;
  const queuedJobs = stats?.resources_summary?.queued_jobs ?? 0;
  const hasRuntimeActive =
    (stats?.runtime_summary?.running_jobs ?? 0) > 0 ||
    (stats?.runtime_summary?.running_browsers ?? 0) > 0 ||
    queuedJobs > 0;

  return (
    <div className="dashboard-page">
      {/* 顶部运营状态操作条 */}
      <Flex
        className="dashboard-status-bar"
        justify="space-between"
        align="center"
        gap={12}
        wrap
      >
        <Flex align="center" gap={10} wrap>
          <Text strong style={{ fontSize: 16 }}>
            运营总览
          </Text>
          {loadFailed && stats && (
            <Tag color="warning" role="status">刷新失败，显示上次数据</Tag>
          )}
          {!loadFailed && stats && (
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

        <Flex className="dashboard-refresh" align="center" gap={12} wrap>
          <Text type="secondary" className="dashboard-tabular" style={{ fontSize: 12 }}>
            {lastRefreshedAt ? '更新于 ' + formatClockTime(lastRefreshedAt) : loading ? '正在加载…' : '未更新'}
          </Text>
          <Tooltip title="每 10 秒自动静默刷新一次仪表盘数据">
            <label className="dashboard-auto-refresh">
              自动刷新
              <Switch
                size="small"
                aria-label="自动刷新"
                checked={autoRefresh}
                onChange={setAutoRefresh}
              />
            </label>
          </Tooltip>
          <Button
            size="small"
            icon={<ReloadOutlined />}
            aria-busy={refreshing}
            loading={refreshing && { delay: 120 }}
            disabled={refreshing || loading}
            onClick={() => void loadStats()}
          >
            {loadFailed ? '重试' : '刷新'}
          </Button>
        </Flex>
      </Flex>

      {/* 新设备快速上手引导卡片（全部 5 步完成或手动收起后自动隐藏） */}
      <OnboardingBannerCard />

      {loadFailed && !stats ? (
        <Alert type="error" showIcon title="暂时无法加载仪表盘数据，请点击重试。" />
      ) : (
        <>
          <DashboardKpiRow
            stats={stats}
            loading={loading}
            onNavigate={(path) => navigate(path)}
            onOpenDesktop={() => handleOpenDesktop()}
          />

          <div className="dashboard-panels">
            <GroupCapacityPanel
              items={stats?.groups_summary?.items ?? []}
              totalGroups={stats?.groups_summary?.total_groups ?? 0}
              loading={loading}
              onNavigate={(path) => navigate(path)}
            />
            <AlertsPanel
              alerts={alerts}
              stale={loadFailed}
              loading={loading}
              onNavigate={(path) => navigate(path)}
            />
            <RuntimeJobsPanel
              runtime={stats?.runtime_summary ?? null}
              resources={stats?.resources_summary ?? null}
              loading={loading}
              onNavigate={(path) => navigate(path)}
              onOpenDesktop={handleOpenDesktop}
              onRefresh={() => loadStats({ silent: true })}
            />
            <RecentAccountsPanel
              accounts={stats?.recent_accounts ?? []}
              loading={loading}
              onNavigate={(path) => navigate(path)}
            />
          </div>
        </>
      )}

      <RemoteDesktopModal
        open={remoteDesktopOpen}
        target={remoteDesktopOpen ? remoteDesktopTarget : null}
        onClose={() => setRemoteDesktopOpen(false)}
      />
    </div>
  );
};

export default DashboardPage;
