import React from 'react';
import { Card, Col, Flex, Progress, Row, Tag, Tooltip, Typography, theme as antTheme } from 'antd';
import {
  ContactsOutlined,
  DesktopOutlined,
  GlobalOutlined,
  PhoneOutlined,
  TeamOutlined,
} from '@ant-design/icons';

import type { DashboardStats } from '@/api/dashboard';
import {
  formatMemoryUsageSummary,
  getMemoryPressureMeta,
} from './dashboardUtils';

const { Text } = Typography;

interface DashboardKpiRowProps {
  stats: DashboardStats | null;
  loading: boolean;
  onNavigate: (path: string) => void;
  onOpenDesktop: () => void;
}

export const DashboardKpiRow: React.FC<DashboardKpiRowProps> = ({
  stats,
  loading,
  onNavigate,
  onOpenDesktop,
}) => {
  const { token } = antTheme.useToken();

  const acc = stats?.accounts_summary;
  const pay = stats?.payments_summary;
  const grp = stats?.groups_summary;
  const rt = stats?.runtime_summary;
  const res = stats?.resources_summary;
  const sms = stats?.sms_summary;

  const totalAccounts = acc?.total ?? stats?.total_accounts ?? 0;
  const verifiedUs = pay?.verified_us ?? 0;
  const verifiedUsManual = pay?.verified_us_manual ?? 0;
  const needChangeCount = (pay?.verified_other ?? 0) + (pay?.no_profile ?? 0) + (pay?.configured ?? 0);
  const unknownRegionCount = pay?.unknown ?? pay?.unconfigured ?? 0;
  const usPercent = totalAccounts > 0 ? Math.round((verifiedUs / totalAccounts) * 100) : 0;

  const seatCapacity = grp?.total_seats_capacity ?? 0;
  const seatsUsed = grp?.total_seats_used ?? 0;
  const seatPercent = seatCapacity > 0 ? Math.round((seatsUsed / seatCapacity) * 100) : 0;

  const runningBrowsers = res?.running_browsers ?? rt?.running_browsers ?? 0;
  const maxBrowsers = res?.max_concurrent_browsers;
  const browserPoolLabel =
    maxBrowsers == null
      ? `${runningBrowsers}`
      : maxBrowsers > 0
        ? `${runningBrowsers}/${maxBrowsers}`
        : `${runningBrowsers}/无上限`;
  const runningJobs = rt?.running_jobs ?? 0;
  const queuedJobs = res?.queued_jobs ?? 0;
  const isRuntimeActive = runningBrowsers > 0 || runningJobs > 0 || queuedJobs > 0;
  const memory = res?.memory;
  const memorySummaryText = formatMemoryUsageSummary(memory);
  const pressureMeta = getMemoryPressureMeta(memory?.pressure_level);
  const memoryPercent = memory?.available
    ? Math.min(100, Math.max(0, Math.round(memory.usage_percent ?? 0)))
    : 0;
  const memoryStrokeColor =
    pressureMeta.tone === 'critical'
      ? token.colorError
      : pressureMeta.tone === 'high' || pressureMeta.tone === 'elevated'
        ? token.colorWarning
        : token.colorSuccess;

  return (
    <>
      {sms && sms.provider_count > 0 && (
        <div
          onClick={() => onNavigate('/sms')}
          role="button"
          tabIndex={0}
          onKeyDown={(e) => {
            if (e.key === 'Enter' || e.key === ' ') onNavigate('/sms');
          }}
          style={{
            marginBottom: 14,
            padding: '8px 14px',
            borderRadius: 10,
            background: token.colorFillAlter,
            border: `1px solid ${token.colorBorderSecondary}`,
            cursor: 'pointer',
          }}
        >
          <Flex align="center" justify="space-between" gap={12} wrap>
            <Flex align="center" gap={8} wrap>
              <PhoneOutlined style={{ color: token.colorPrimary }} />
              <Text strong style={{ fontSize: 13 }}>
                接码余额
              </Text>
              {sms.providers.map((provider) => (
                <Tag key={provider.id} style={{ margin: 0 }}>
                  {provider.name}：{provider.balance ? provider.balance : '未查询'}
                </Tag>
              ))}
            </Flex>
            <Text type="secondary" style={{ fontSize: 12 }}>
              前往接码管理 →
            </Text>
          </Flex>
        </div>
      )}

      <Row gutter={[16, 16]} style={{ marginBottom: 16 }}>
        {/* 1. 总账号数 */}
        <Col xs={24} sm={12} xl={6}>
          <Card
            className="dashboard-kpi-card hover-card"
            loading={loading}
            onClick={() => onNavigate('/accounts')}
            style={{ borderColor: token.colorBorderSecondary }}
          >
            <Flex justify="space-between" align="flex-start" gap={8}>
              <div>
                <Text type="secondary" style={{ fontSize: 13 }}>
                  总账号数
                </Text>
                <div
                  className="dashboard-tabular"
                  style={{
                    fontSize: 28,
                    fontWeight: 700,
                    lineHeight: 1.25,
                    marginTop: 6,
                    color: token.colorTextHeading,
                  }}
                >
                  {totalAccounts}
                </div>
              </div>
              <span
                className="dashboard-kpi-icon"
                style={{
                  background: token.colorPrimaryBg,
                  color: token.colorPrimary,
                }}
              >
                <ContactsOutlined />
              </span>
            </Flex>

            <div style={{ marginTop: 14 }}>
              <Flex gap={10} wrap style={{ fontSize: 12, marginBottom: 8 }}>
                <Text type="secondary" className="dashboard-tabular">
                  正常 <Text strong style={{ fontSize: 12 }}>{acc?.active ?? 0}</Text>
                </Text>
                <Text type="secondary" className="dashboard-tabular">
                  退组 <Text strong style={{ fontSize: 12 }}>{acc?.retired ?? 0}</Text>
                </Text>
                {(acc?.abandoned ?? 0) > 0 ? (
                  <Text type="warning" className="dashboard-tabular">
                    废弃号{' '}
                    <Text strong type="warning" style={{ fontSize: 12 }}>
                      {acc?.abandoned}
                    </Text>
                  </Text>
                ) : null}
                <Text
                  type={(acc?.unusable ?? 0) > 0 ? 'danger' : 'secondary'}
                  className="dashboard-tabular"
                >
                  不可用{' '}
                  <Text
                    strong
                    type={(acc?.unusable ?? 0) > 0 ? 'danger' : undefined}
                    style={{ fontSize: 12 }}
                  >
                    {acc?.unusable ?? 0}
                  </Text>
                </Text>
              </Flex>
              <Flex gap={6} wrap>
                <Tag style={{ margin: 0, fontSize: 11 }} color="blue">
                  Cookies {acc?.with_cookies ?? 0}/{totalAccounts}
                </Tag>
                <Tag style={{ margin: 0, fontSize: 11 }} color="cyan">
                  2FA {acc?.with_2fa ?? 0}/{totalAccounts}
                </Tag>
                {(acc?.subscriptions.ultra ?? 0) > 0 && (
                  <Tag style={{ margin: 0, fontSize: 11 }} color="purple">
                    Ultra {acc?.subscriptions.ultra}
                  </Tag>
                )}
              </Flex>
            </div>
          </Card>
        </Col>

        {/* 2. 家庭组 & 席位 */}
        <Col xs={24} sm={12} xl={6}>
          <Card
            className="dashboard-kpi-card hover-card"
            loading={loading}
            onClick={() => onNavigate('/groups')}
            style={{ borderColor: token.colorBorderSecondary }}
          >
            <Flex justify="space-between" align="flex-start" gap={8}>
              <div>
                <Text type="secondary" style={{ fontSize: 13 }}>
                  家庭组 & 席位
                </Text>
                <Flex align="baseline" gap={6} style={{ marginTop: 6 }}>
                  <span
                    className="dashboard-tabular"
                    style={{
                      fontSize: 28,
                      fontWeight: 700,
                      lineHeight: 1.25,
                      color: token.colorTextHeading,
                    }}
                  >
                    {grp?.total_groups ?? stats?.total_groups ?? 0}
                  </span>
                  <Text type="secondary" style={{ fontSize: 13 }}>
                    个家庭组
                  </Text>
                </Flex>
              </div>
              <span
                className="dashboard-kpi-icon"
                style={{
                  background: 'rgba(146, 84, 222, 0.12)',
                  color: '#9254de',
                }}
              >
                <TeamOutlined />
              </span>
            </Flex>

            <div style={{ marginTop: 12 }}>
              <Flex justify="space-between" align="center" gap={8} style={{ marginBottom: 4 }}>
                <Text type="secondary" style={{ fontSize: 12 }} className="dashboard-tabular">
                  已用席位{' '}
                  <Text strong style={{ fontSize: 12 }}>
                    {seatsUsed}/{seatCapacity}
                  </Text>
                </Text>
                <Text
                  style={{
                    fontSize: 12,
                    color: (grp?.available_seats ?? 0) > 0 ? token.colorSuccess : token.colorTextTertiary,
                  }}
                  className="dashboard-tabular"
                >
                  空余 {grp?.available_seats ?? 0} 位
                </Text>
              </Flex>
              <Progress
                percent={seatPercent}
                showInfo={false}
                size={['100%', 6]}
                strokeColor={seatPercent >= 90 ? token.colorWarning : '#9254de'}
                railColor={token.colorFillSecondary}
                style={{ marginBottom: 6 }}
              />
              <Flex gap={6} wrap>
                {(grp?.pending_invites ?? 0) > 0 ? (
                  <Tag color="warning" style={{ margin: 0, fontSize: 11 }}>
                    待接受邀请 {grp?.pending_invites}
                  </Tag>
                ) : (
                  <Text type="secondary" style={{ fontSize: 11 }}>
                    满员 {grp?.full_groups ?? 0} 组 · 无待接受邀请
                  </Text>
                )}
              </Flex>
            </div>
          </Card>
        </Col>

        {/* 3. 美区已就绪 */}
        <Col xs={24} sm={12} xl={6}>
          <Card
            className="dashboard-kpi-card hover-card"
            loading={loading}
            onClick={() => onNavigate('/accounts')}
            style={{ borderColor: token.colorBorderSecondary }}
          >
            <Flex justify="space-between" align="flex-start" gap={8}>
              <div>
                <Text type="secondary" style={{ fontSize: 13 }}>
                  美区已就绪
                </Text>
                <Flex align="baseline" gap={4} style={{ marginTop: 6 }}>
                  <span
                    className="dashboard-tabular"
                    style={{
                      fontSize: 28,
                      fontWeight: 700,
                      lineHeight: 1.25,
                      color: token.colorTextHeading,
                    }}
                  >
                    {verifiedUs}
                  </span>
                  <Text type="secondary" className="dashboard-tabular" style={{ fontSize: 15 }}>
                    / {totalAccounts}
                  </Text>
                </Flex>
              </div>
              <span
                className="dashboard-kpi-icon"
                style={{
                  background: token.colorSuccessBg,
                  color: token.colorSuccess,
                }}
              >
                <GlobalOutlined />
              </span>
            </Flex>

            <div style={{ marginTop: 12 }}>
              <Flex justify="space-between" align="center" style={{ marginBottom: 4 }}>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  覆盖率
                </Text>
                <Text strong style={{ fontSize: 12 }} className="dashboard-tabular">
                  {usPercent}%
                </Text>
              </Flex>
              <Progress
                percent={usPercent}
                showInfo={false}
                size={['100%', 6]}
                strokeColor={(pay?.failed ?? 0) > 0 ? token.colorWarning : token.colorSuccess}
                railColor={token.colorFillSecondary}
                style={{ marginBottom: 6 }}
              />
              <Flex gap={8} wrap style={{ fontSize: 12 }}>
                {(pay?.failed ?? 0) > 0 && (
                  <Tag color="error" style={{ margin: 0, fontSize: 11 }}>
                    失败 {pay?.failed}
                  </Tag>
                )}
                {needChangeCount > 0 && (
                  <Tag color="warning" style={{ margin: 0, fontSize: 11 }}>
                    待改区 {needChangeCount}
                  </Tag>
                )}
                <Text type="secondary" style={{ fontSize: 11 }} className="dashboard-tabular">
                  地区未知 {unknownRegionCount}
                  {verifiedUsManual > 0 ? ` · 含手动 ${verifiedUsManual}` : ''}
                </Text>
              </Flex>
            </div>
          </Card>
        </Col>

        {/* 4. 活跃运行态 */}
        <Col xs={24} sm={12} xl={6}>
          <Tooltip title="点击快速打开容器远程桌面 (noVNC)">
            <Card
              className="dashboard-kpi-card hover-card"
              loading={loading}
              onClick={onOpenDesktop}
              style={{ borderColor: token.colorBorderSecondary }}
            >
              <Flex justify="space-between" align="flex-start" gap={8}>
                <div>
                  <Flex align="center" gap={6}>
                    <Text type="secondary" style={{ fontSize: 13 }}>
                      活跃运行态
                    </Text>
                    {isRuntimeActive && (
                      <span
                        className="dashboard-pulse-dot"
                        style={{ background: token.colorSuccess }}
                      />
                    )}
                  </Flex>
                  <Flex align="baseline" gap={8} style={{ marginTop: 6 }} wrap>
                    <span
                      className="dashboard-tabular"
                      style={{
                        fontSize: 28,
                        fontWeight: 700,
                        lineHeight: 1.25,
                        color: isRuntimeActive ? token.colorPrimary : token.colorTextHeading,
                      }}
                    >
                      {runningBrowsers + runningJobs + queuedJobs}
                    </span>
                    <Text type="secondary" style={{ fontSize: 12 }} className="dashboard-tabular">
                      浏览器 {browserPoolLabel} · 任务 {runningJobs}
                      {queuedJobs > 0 ? ` · 排队 ${queuedJobs}` : ''}
                    </Text>
                  </Flex>
                </div>
                <span
                  className="dashboard-kpi-icon"
                  style={{
                    background: isRuntimeActive ? token.colorPrimaryBg : token.colorFillAlter,
                    color: isRuntimeActive ? token.colorPrimary : token.colorTextSecondary,
                  }}
                >
                  <DesktopOutlined />
                </span>
              </Flex>

              <div style={{ marginTop: 12 }}>
                {memorySummaryText && (
                  <div style={{ marginBottom: 6 }}>
                    <Flex justify="space-between" align="center" gap={6} style={{ marginBottom: 3 }}>
                      <Text
                        type="secondary"
                        style={{ fontSize: 11 }}
                        className="dashboard-tabular dashboard-ellipsis"
                      >
                        {memorySummaryText}
                      </Text>
                      <Tag
                        color={pressureMeta.color}
                        style={{ margin: 0, fontSize: 10, lineHeight: '16px', paddingInline: 5, flexShrink: 0 }}
                      >
                        {pressureMeta.label}
                      </Tag>
                    </Flex>
                    <Progress
                      percent={memoryPercent}
                      showInfo={false}
                      size={['100%', 5]}
                      strokeColor={memoryStrokeColor}
                      railColor={token.colorFillSecondary}
                      style={{ margin: 0 }}
                    />
                  </div>
                )}
                {isRuntimeActive ? (
                  <Flex gap={6} wrap align="center">
                    {queuedJobs > 0 && (
                      <Tag color="gold" style={{ margin: 0, fontSize: 11 }}>
                        排队 {queuedJobs}
                      </Tag>
                    )}
                    {rt?.running_browser_accounts.slice(0, 2).map((b) => (
                      <Tag key={b.profile_id} color="processing" style={{ margin: 0, fontSize: 11 }}>
                        {b.email}
                      </Tag>
                    ))}
                    {(rt?.running_browser_accounts.length ?? 0) > 2 && (
                      <Text type="secondary" style={{ fontSize: 11 }}>
                        +{(rt?.running_browser_accounts.length ?? 0) - 2}
                      </Text>
                    )}
                    {runningJobs > 0 && runningBrowsers === 0 && (
                      <Tag color="processing" style={{ margin: 0, fontSize: 11 }}>
                        {runningJobs} 个后台任务执行中
                      </Tag>
                    )}
                  </Flex>
                ) : (
                  <Flex justify="space-between" align="center" gap={8}>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      当前空闲 · 无活跃会话
                    </Text>
                    <Text style={{ fontSize: 12, color: token.colorPrimary, flexShrink: 0 }}>
                      远程桌面 →
                    </Text>
                  </Flex>
                )}
              </div>
            </Card>
          </Tooltip>
        </Col>
      </Row>
    </>
  );
};
