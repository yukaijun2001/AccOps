import React from 'react';
import {
  Badge,
  Button,
  Card,
  Empty,
  Flex,
  Progress,
  Tag,
  Tooltip,
  Typography,
  theme as antTheme,
} from 'antd';
import {
  AlertOutlined,
  CheckCircleOutlined,
  ClockCircleOutlined,
  DesktopOutlined,
  KeyOutlined,
  RightOutlined,
  RocketOutlined,
  SafetyCertificateOutlined,
  TeamOutlined,
} from '@ant-design/icons';

import type {
  DashboardAlert,
  DashboardGroupItem,
  DashboardRecentAccount,
  DashboardRuntimeSummary,
} from '@/api/dashboard';
import type { RemoteDesktopTarget } from '@/features/browser/components/RemoteDesktopModal';
import {
  buildAccountSearchRoute,
  formatDashboardTime,
  formatDurationMs,
  getAccountStatusMeta,
  getAutomationActionMeta,
  getJobStatusMeta,
  getSeatUsageMeta,
  getSubscriptionMeta,
} from './dashboardUtils';
import { getAccountRegionMeta } from '@/features/region/regionUtils';

const { Text } = Typography;

/* ------------------------------------------------------------------ */
/* 1. 家庭组容量一览                                                   */
/* ------------------------------------------------------------------ */

interface GroupCapacityPanelProps {
  items: DashboardGroupItem[];
  totalGroups: number;
  loading: boolean;
  onNavigate: (path: string) => void;
}

export const GroupCapacityPanel: React.FC<GroupCapacityPanelProps> = ({
  items,
  totalGroups,
  loading,
  onNavigate,
}) => {
  const { token } = antTheme.useToken();

  return (
    <Card
      loading={loading}
      style={{ height: '100%', borderColor: token.colorBorderSecondary }}
      title={
        <Flex align="center" gap={8}>
          <TeamOutlined style={{ color: '#9254de' }} />
          <span>家庭组容量一览</span>
          {totalGroups > 0 && (
            <Tag style={{ margin: 0, fontSize: 11 }}>{totalGroups} 组</Tag>
          )}
        </Flex>
      }
      extra={
        <Button type="link" size="small" style={{ padding: 0 }} onClick={() => onNavigate('/groups')}>
          全部家庭组 <RightOutlined style={{ fontSize: 11 }} />
        </Button>
      }
      styles={{ body: { padding: items.length > 0 ? '12px 16px' : '24px 16px' } }}
    >
      {items.length === 0 ? (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description="暂无家庭组"
        >
          <Button type="primary" size="small" onClick={() => onNavigate('/groups')}>
            去创建家庭组
          </Button>
        </Empty>
      ) : (
        <Flex vertical gap={10}>
          {items.map((group) => {
            const seat = getSeatUsageMeta(
              group.member_count,
              group.pending_count,
              group.max_seats,
            );
            const subMeta = getSubscriptionMeta(group.subscription_status);
            const strokeColor =
              seat.tone === 'full'
                ? token.colorTextTertiary
                : seat.tone === 'high'
                  ? token.colorWarning
                  : token.colorPrimary;

            return (
              <div
                key={group.id}
                className="dashboard-row-item dashboard-row-item-clickable hover-card"
                onClick={() => onNavigate(`/groups/${group.id}`)}
                style={{
                  background: token.colorFillAlter,
                  border: `1px solid ${token.colorBorderSecondary}`,
                }}
              >
                <Flex justify="space-between" align="center" gap={8} wrap>
                  <Flex align="center" gap={8} style={{ minWidth: 0, flex: '1 1 180px' }}>
                    <Text strong className="dashboard-ellipsis" style={{ fontSize: 14 }}>
                      {group.name}
                    </Text>
                    {subMeta && (
                      <Tag color={subMeta.color} style={{ margin: 0, fontSize: 11, flexShrink: 0 }}>
                        {subMeta.label}
                      </Tag>
                    )}
                    {group.pending_count > 0 && (
                      <Tag color="warning" style={{ margin: 0, fontSize: 11, flexShrink: 0 }}>
                        {group.pending_count} 待接受
                      </Tag>
                    )}
                  </Flex>

                  <Flex align="center" gap={8} style={{ flexShrink: 0 }}>
                    {group.subscription_expiry && (
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        到期 {group.subscription_expiry}
                      </Text>
                    )}
                    <Text
                      strong
                      className="dashboard-tabular"
                      style={{
                        fontSize: 12,
                        color: seat.available > 0 ? token.colorSuccess : token.colorTextTertiary,
                      }}
                    >
                      {seat.available > 0 ? `剩 ${seat.available} 位` : '已满'}
                    </Text>
                  </Flex>
                </Flex>

                <Flex
                  justify="space-between"
                  align="center"
                  gap={12}
                  style={{ marginTop: 8 }}
                  wrap
                >
                  <Text
                    type="secondary"
                    className="dashboard-ellipsis"
                    style={{ fontSize: 12, flex: '1 1 160px' }}
                    title={group.main_account_email || '未设置主号'}
                  >
                    主号：{group.main_account_email || '未设置'}
                  </Text>
                  <Flex align="center" gap={8} style={{ minWidth: 140, flex: '0 1 180px' }}>
                    <Progress
                      percent={seat.percent}
                      showInfo={false}
                      size={['100%', 6]}
                      strokeColor={strokeColor}
                      railColor={token.colorFillSecondary}
                      style={{ flex: 1, margin: 0 }}
                    />
                    <Text
                      type="secondary"
                      className="dashboard-tabular"
                      style={{ fontSize: 12, flexShrink: 0 }}
                    >
                      {group.member_count}
                      {group.pending_count > 0 ? `+${group.pending_count}` : ''}/{group.max_seats}
                    </Text>
                  </Flex>
                </Flex>
              </div>
            );
          })}
        </Flex>
      )}
    </Card>
  );
};

/* ------------------------------------------------------------------ */
/* 2. 待处理与异常提醒                                                 */
/* ------------------------------------------------------------------ */

interface AlertsPanelProps {
  alerts: DashboardAlert[];
  loading: boolean;
  onNavigate: (path: string) => void;
}

export const AlertsPanel: React.FC<AlertsPanelProps> = ({
  alerts,
  loading,
  onNavigate,
}) => {
  const { token } = antTheme.useToken();

  const totalCount = alerts.reduce((sum, item) => sum + item.count, 0);
  const hasError = alerts.some((a) => a.severity === 'error');
  const hasWarning = alerts.some((a) => a.severity === 'warning');
  const alertIconColor =
    alerts.length === 0
      ? token.colorSuccess
      : hasError
        ? token.colorError
        : hasWarning
          ? token.colorWarning
          : token.colorPrimary;

  const severityStyle = (severity: DashboardAlert['severity']) => {
    if (severity === 'error') {
      return { accent: token.colorError, tagColor: 'error' as const };
    }
    if (severity === 'warning') {
      return { accent: token.colorWarning, tagColor: 'warning' as const };
    }
    return { accent: token.colorPrimary, tagColor: 'processing' as const };
  };

  return (
    <Card
      loading={loading}
      style={{ height: '100%', borderColor: token.colorBorderSecondary }}
      title={
        <Flex align="center" gap={8}>
          <AlertOutlined
            style={{ color: alertIconColor }}
          />
          <span>待处理与异常提醒</span>
          {alerts.length > 0 ? (
            <Tag
              color={hasError ? 'error' : hasWarning ? 'warning' : 'blue'}
              style={{ margin: 0, fontSize: 11 }}
              className="dashboard-tabular"
            >
              {alerts.length} 类 · {totalCount} 项
            </Tag>
          ) : (
            <Tag color="success" style={{ margin: 0, fontSize: 11 }}>
              健康
            </Tag>
          )}
        </Flex>
      }
      styles={{ body: { padding: alerts.length > 0 ? '12px 16px' : '28px 16px' } }}
    >
      {alerts.length === 0 ? (
        <Flex vertical align="center" justify="center" gap={8} style={{ padding: '20px 0' }}>
          <CheckCircleOutlined style={{ fontSize: 32, color: token.colorSuccess }} />
          <Text strong style={{ fontSize: 14 }}>
            当前状态健康，暂无待处理异常
          </Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            所有正常账号均已登录、配置 2FA 且地区均已确认为美区
          </Text>
        </Flex>
      ) : (
        <Flex vertical gap={10}>
          {alerts.map((alert) => {
            const style = severityStyle(alert.severity);
            return (
              <div
                key={alert.key}
                className="dashboard-row-item"
                style={{
                  background: token.colorFillAlter,
                  border: `1px solid ${token.colorBorderSecondary}`,
                  borderLeft: `3px solid ${style.accent}`,
                  padding: '10px 14px',
                }}
              >
                <Flex justify="space-between" align="center" gap={8}>
                  <Flex align="center" gap={8} style={{ minWidth: 0 }}>
                    <Text strong style={{ fontSize: 13 }}>
                      {alert.title}
                    </Text>
                    <Tag
                      color={style.tagColor}
                      style={{ margin: 0, fontSize: 11 }}
                      className="dashboard-tabular"
                    >
                      {alert.count}
                    </Tag>
                  </Flex>
                  <Button
                    type="link"
                    size="small"
                    style={{ padding: 0, flexShrink: 0, fontSize: 12 }}
                    onClick={() => onNavigate(alert.route)}
                  >
                    去处理 <RightOutlined style={{ fontSize: 10 }} />
                  </Button>
                </Flex>

                <Text
                  type="secondary"
                  style={{ display: 'block', fontSize: 12, marginTop: 4 }}
                >
                  {alert.description}
                </Text>

                {alert.samples.length > 0 && (
                  <Flex gap={6} wrap style={{ marginTop: 8 }}>
                    {alert.samples.map((sample) => {
                      const targetRoute =
                        alert.key === 'pending_invites' && sample.group_id
                          ? `/groups/${sample.group_id}`
                          : buildAccountSearchRoute(sample.email);
                      return (
                        <Tooltip
                          key={`${alert.key}-${sample.id}`}
                          title={`点击定位 ${sample.email}`}
                        >
                          <Tag
                            onClick={() => onNavigate(targetRoute)}
                            style={{
                              margin: 0,
                              cursor: 'pointer',
                              fontSize: 11,
                              maxWidth: '100%',
                              overflow: 'hidden',
                              textOverflow: 'ellipsis',
                            }}
                          >
                            {sample.email}
                            {sample.detail ? ` · ${sample.detail}` : ''}
                          </Tag>
                        </Tooltip>
                      );
                    })}
                  </Flex>
                )}
              </div>
            );
          })}
        </Flex>
      )}
    </Card>
  );
};

/* ------------------------------------------------------------------ */
/* 3. 最近后台自动化任务                                               */
/* ------------------------------------------------------------------ */

interface RuntimeJobsPanelProps {
  runtime: DashboardRuntimeSummary | null;
  loading: boolean;
  onNavigate: (path: string) => void;
  onOpenDesktop: (target?: RemoteDesktopTarget) => void;
}

export const RuntimeJobsPanel: React.FC<RuntimeJobsPanelProps> = ({
  runtime,
  loading,
  onNavigate,
  onOpenDesktop,
}) => {
  const { token } = antTheme.useToken();
  const browsers = runtime?.running_browser_accounts ?? [];
  const jobs = runtime?.recent_jobs ?? [];

  return (
    <Card
      loading={loading}
      style={{ height: '100%', borderColor: token.colorBorderSecondary }}
      title={
        <Flex align="center" gap={8}>
          <RocketOutlined style={{ color: token.colorPrimary }} />
          <span>最近后台自动化任务</span>
          {(runtime?.running_jobs ?? 0) > 0 && (
            <Tag color="processing" style={{ margin: 0, fontSize: 11 }}>
              {runtime?.running_jobs} 运行中
            </Tag>
          )}
        </Flex>
      }
      extra={
        <Button
          type="link"
          size="small"
          icon={<DesktopOutlined />}
          style={{ padding: 0 }}
          onClick={() => onOpenDesktop()}
        >
          远程桌面
        </Button>
      }
      styles={{ body: { padding: '12px 16px' } }}
    >
      {browsers.length > 0 && (
        <div
          style={{
            marginBottom: 12,
            padding: '8px 12px',
            borderRadius: 8,
            background: token.colorPrimaryBg,
            border: `1px solid ${token.colorPrimaryBorder}`,
          }}
        >
          <Flex align="center" gap={8} wrap>
            <span
              className="dashboard-pulse-dot"
              style={{ background: token.colorSuccess }}
            />
            <Text style={{ fontSize: 12, fontWeight: 500 }}>
              运行中浏览器 ({browsers.length})：
            </Text>
            {browsers.map((browser) => (
              <Tooltip key={browser.profile_id} title="点击置顶该浏览器窗口">
                <Tag
                  color="blue"
                  style={{ margin: 0, cursor: 'pointer', fontSize: 11 }}
                  onClick={() =>
                    onOpenDesktop({
                      accountId: browser.account_id,
                      profileId: browser.profile_id,
                      email: browser.email,
                    })
                  }
                >
                  {browser.email}
                </Tag>
              </Tooltip>
            ))}
          </Flex>
        </div>
      )}

      {jobs.length === 0 ? (
        <Flex vertical align="center" justify="center" gap={8} style={{ padding: '28px 0' }}>
          <Text type="secondary" style={{ fontSize: 13 }}>
            近期暂无后台自动化任务记录
          </Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            自动登录、改美区与家庭组操作执行后将在此实时显示进度与结果
          </Text>
          <Button size="small" style={{ marginTop: 4 }} onClick={() => onNavigate('/accounts')}>
            前往账号管理发起操作
          </Button>
        </Flex>
      ) : (
        <Flex vertical gap={8}>
          {jobs.map((job) => {
            const actionMeta = getAutomationActionMeta(job.op_key || job.action);
            const statusMeta = getJobStatusMeta(job.status);
            const summaryText = job.message || job.current_step || '等待执行...';

            return (
              <div
                key={job.job_id}
                className="dashboard-row-item dashboard-row-item-clickable hover-card"
                onClick={() => {
                  if (job.account_email) {
                    onNavigate(buildAccountSearchRoute(job.account_email));
                  } else {
                    onNavigate('/accounts');
                  }
                }}
                style={{
                  background: token.colorFillAlter,
                  border: `1px solid ${token.colorBorderSecondary}`,
                  padding: '10px 12px',
                }}
              >
                <Flex justify="space-between" align="center" gap={8} wrap>
                  <Flex align="center" gap={6} style={{ minWidth: 0, flex: '1 1 180px' }}>
                    <Tag color={actionMeta.color} style={{ margin: 0, fontSize: 11, flexShrink: 0 }}>
                      {actionMeta.label}
                    </Tag>
                    <Text
                      strong
                      className="dashboard-ellipsis"
                      style={{ fontSize: 13 }}
                      title={job.account_email || `账号 #${job.account_id ?? '-'}`}
                    >
                      {job.account_email || `账号 #${job.account_id ?? '-'}`}
                    </Text>
                  </Flex>
                  <Flex align="center" gap={8} style={{ flexShrink: 0 }}>
                    <Badge status={statusMeta.badgeStatus} text={statusMeta.label} />
                    <Text
                      type="secondary"
                      className="dashboard-tabular"
                      style={{ fontSize: 12 }}
                    >
                      {formatDurationMs(job.duration_ms)}
                    </Text>
                  </Flex>
                </Flex>

                <Flex justify="space-between" align="center" gap={12} style={{ marginTop: 6 }}>
                  <Tooltip title={summaryText}>
                    <Text
                      type="secondary"
                      className="dashboard-ellipsis"
                      style={{ fontSize: 12, flex: 1 }}
                    >
                      {job.current_step && job.message && job.current_step !== job.message
                        ? `[${job.current_step}] ${job.message}`
                        : summaryText}
                    </Text>
                  </Tooltip>
                  <Text
                    type="secondary"
                    className="dashboard-tabular"
                    style={{ fontSize: 11, flexShrink: 0 }}
                  >
                    {formatDashboardTime(job.started_at)}
                  </Text>
                </Flex>
              </div>
            );
          })}
        </Flex>
      )}
    </Card>
  );
};

/* ------------------------------------------------------------------ */
/* 4. 最近更新账号（升级版）                                            */
/* ------------------------------------------------------------------ */

interface RecentAccountsPanelProps {
  accounts: DashboardRecentAccount[];
  loading: boolean;
  onNavigate: (path: string) => void;
}

export const RecentAccountsPanel: React.FC<RecentAccountsPanelProps> = ({
  accounts,
  loading,
  onNavigate,
}) => {
  const { token } = antTheme.useToken();

  return (
    <Card
      loading={loading}
      style={{ height: '100%', borderColor: token.colorBorderSecondary }}
      title={
        <Flex align="center" gap={8}>
          <ClockCircleOutlined style={{ color: token.colorPrimary }} />
          <span>最近更新账号</span>
        </Flex>
      }
      extra={
        <Button
          type="link"
          size="small"
          style={{ padding: 0 }}
          onClick={() => onNavigate('/accounts')}
        >
          管理账号 <RightOutlined style={{ fontSize: 11 }} />
        </Button>
      }
      styles={{ body: { padding: accounts.length > 0 ? '12px 16px' : '24px 16px' } }}
    >
      {accounts.length === 0 ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无账号数据" />
      ) : (
        <Flex vertical gap={8}>
          {accounts.map((item) => {
            const regionMeta = getAccountRegionMeta({
              regionCode: item.region_code,
              regionSource: item.region_source,
              regionProfileId: item.region_profile_id,
              paymentCountry: item.payment_country,
              paymentStatus: item.payment_status,
            });
            const statusMeta = getAccountStatusMeta(item.status);
            const subMeta = getSubscriptionMeta(item.subscription_status);

            return (
              <div
                key={item.id}
                className="dashboard-row-item dashboard-row-item-clickable hover-card"
                onClick={() => onNavigate(buildAccountSearchRoute(item.email))}
                style={{
                  background: token.colorFillAlter,
                  border: `1px solid ${token.colorBorderSecondary}`,
                  padding: '10px 12px',
                }}
              >
                <Flex justify="space-between" align="center" gap={8} wrap>
                  <Flex align="center" gap={6} style={{ minWidth: 0, flex: '1 1 180px' }}>
                    <Text
                      strong
                      className="dashboard-ellipsis"
                      style={{ fontSize: 13 }}
                      title={item.email}
                    >
                      {item.email}
                    </Text>
                    {statusMeta && (
                      <Tag color={statusMeta.color} style={{ margin: 0, fontSize: 11, flexShrink: 0 }}>
                        {statusMeta.label}
                      </Tag>
                    )}
                    {item.is_family_pending && (
                      <Tag color="warning" style={{ margin: 0, fontSize: 11, flexShrink: 0 }}>
                        待接受
                      </Tag>
                    )}
                  </Flex>

                  <Text
                    type="secondary"
                    className="dashboard-tabular"
                    style={{ fontSize: 12, flexShrink: 0 }}
                  >
                    {formatDashboardTime(item.updated_at)}
                  </Text>
                </Flex>

                <Flex
                  justify="space-between"
                  align="center"
                  gap={8}
                  wrap
                  style={{ marginTop: 6 }}
                >
                  <div style={{ minWidth: 0 }}>
                    {item.group_id && item.group_name ? (
                      <Text
                        className="clickable-link"
                        style={{ fontSize: 12, color: token.colorTextSecondary }}
                        onClick={(e) => {
                          e.stopPropagation();
                          onNavigate(`/groups/${item.group_id}`);
                        }}
                      >
                        分组：{item.group_name}
                      </Text>
                    ) : (
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        未分组
                      </Text>
                    )}
                  </div>

                  <Flex align="center" gap={5} wrap>
                    <Tooltip title={regionMeta.tooltip}>
                      <Tag
                        color={regionMeta.color}
                        style={{
                          margin: 0,
                          fontSize: 11,
                          borderStyle: regionMeta.isManual ? 'dashed' : 'solid',
                        }}
                      >
                        {regionMeta.label}
                      </Tag>
                    </Tooltip>
                    {subMeta && (
                      <Tag color={subMeta.color} style={{ margin: 0, fontSize: 11 }}>
                        {subMeta.label}
                      </Tag>
                    )}
                    <Tooltip title={item.has_cookies ? '已保存登录 Cookies' : '尚未保存登录 Cookies'}>
                      <Tag
                        color={item.has_cookies ? 'blue' : 'default'}
                        style={{ margin: 0, fontSize: 11 }}
                        icon={<KeyOutlined />}
                      >
                        CK
                      </Tag>
                    </Tooltip>
                    <Tooltip title={item.has_2fa ? '已配置 2FA 密钥' : '未配置 2FA 密钥'}>
                      <Tag
                        color={item.has_2fa ? 'cyan' : 'default'}
                        style={{ margin: 0, fontSize: 11 }}
                        icon={<SafetyCertificateOutlined />}
                      >
                        2FA
                      </Tag>
                    </Tooltip>
                  </Flex>
                </Flex>
              </div>
            );
          })}
        </Flex>
      )}
    </Card>
  );
};
