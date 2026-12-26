import { useLayoutEffect, useRef, type FC, type ReactNode } from 'react';
import { Card, Skeleton, Tag, Tooltip, theme as antTheme } from 'antd';
import {
  ArrowRightOutlined,
  ContactsOutlined,
  DesktopOutlined,
  GlobalOutlined,
  PhoneOutlined,
  TeamOutlined,
} from '@ant-design/icons';

import type { DashboardStats } from '@/api/dashboard';
import { formatMemoryUsageSummary, getMemoryPressureMeta } from './dashboardUtils';

interface DashboardKpiRowProps {
  stats: DashboardStats | null;
  loading: boolean;
  onNavigate: (path: string) => void;
  onOpenDesktop: () => void;
}

// SmoothUI Digit Roll：按个位对齐，首屏和轮询数值未变时不播放动画。
function MetricValue({ value }: { value: number }) {
  const root = useRef<HTMLSpanElement>(null);
  const previous = useRef(value);
  const text = value.toLocaleString('zh-CN');

  useLayoutEffect(() => {
    const before = previous.current;
    previous.current = value;
    if (before === value || !root.current || window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      return;
    }
    const oldText = before.toLocaleString('zh-CN').padStart(text.length).slice(-text.length);
    const direction = value > before ? 1 : -1;
    const animations: Animation[] = [];
    for (const [i, digit] of Array.from(root.current.children).entries()) {
      if (text[i] === ',' || text[i] === oldText[i] || !digit.animate) continue;
      animations.push(digit.animate([
        { opacity: 0.25, transform: 'translateY(' + direction * 0.42 + 'em)' },
        { opacity: 1, transform: 'translateY(0)' },
      ], { duration: 240, easing: 'cubic-bezier(.2,.8,.25,1)' }));
    }
    return () => animations.forEach((animation) => animation.cancel());
  }, [text, value]);

  return (
    <strong className="dashboard-figure">
      <span className="sr-only">{text}</span>
      <span ref={root} aria-hidden="true">
        {Array.from(text, (digit, index) => <span key={text.length - index}>{digit}</span>)}
      </span>
    </strong>
  );
}

// Interior Segment Meter：刻度由 CSS 绘制，读屏和填充长度保留实际占比。
function MetricMeter({ label, percent, color }: { label: string; percent: number; color?: string }) {
  const value = Math.max(0, Math.min(100, percent));
  return (
    <div
      className="dashboard-meter"
      role="meter"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={value}
      title={label + ' ' + value + '%'}
    >
      <span style={{ transform: 'scaleX(' + value / 100 + ')', backgroundColor: color }} />
    </div>
  );
}

interface MetricCardProps {
  loading: boolean;
  label: string;
  icon: ReactNode;
  value: number;
  suffix?: ReactNode;
  actionLabel?: string;
  active?: boolean;
  onClick: () => void;
  children: ReactNode;
}

function MetricCard({ loading, label, icon, value, suffix, actionLabel, active, onClick, children }: MetricCardProps) {
  return (
    <Card className="dashboard-kpi-card" aria-busy={loading} onClick={loading ? undefined : onClick}>
      <div className="dashboard-kpi-heading">
        <span className="dashboard-kpi-icon" aria-hidden="true">{icon}</span>
        <button type="button" className="dashboard-kpi-action" aria-label={actionLabel} disabled={loading}>
          {label}
        </button>
        {active && <span className="dashboard-pulse-dot" aria-hidden="true" />}
        <ArrowRightOutlined className="dashboard-kpi-arrow" aria-hidden="true" />
      </div>
      {loading ? (
        <Skeleton title={{ width: '30%' }} paragraph={{ rows: 2, width: ['90%', '70%'] }} active />
      ) : (
        <>
          <div className="dashboard-kpi-number">
            <MetricValue value={value} />
            {suffix && <span>{suffix}</span>}
          </div>
          <div className="dashboard-kpi-meta">{children}</div>
        </>
      )}
    </Card>
  );
}

export const DashboardKpiRow: FC<DashboardKpiRowProps> = ({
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
  const activePercent = totalAccounts > 0 ? Math.round(((acc?.active ?? 0) / totalAccounts) * 100) : 0;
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
  const browserPoolLabel = maxBrowsers == null
    ? runningBrowsers
    : [runningBrowsers, maxBrowsers > 0 ? maxBrowsers : '无上限'].join('/');
  const runningJobs = rt?.running_jobs ?? 0;
  const queuedJobs = res?.queued_jobs ?? 0;
  const totalRunning = runningBrowsers + runningJobs + queuedJobs;
  const memory = res?.memory;
  const memorySummaryText = formatMemoryUsageSummary(memory);
  const pressureMeta = getMemoryPressureMeta(memory?.pressure_level);
  const memoryStrokeColor = pressureMeta.tone === 'critical'
    ? token.colorError
    : pressureMeta.tone === 'high' || pressureMeta.tone === 'elevated'
      ? token.colorWarning
      : undefined;

  return (
    <>
      {sms && sms.provider_count > 0 && (
        <button type="button" className="dashboard-sms-strip" onClick={() => onNavigate('/sms')}>
          <PhoneOutlined aria-hidden="true" />
          <strong>接码余额</strong>
          {sms.providers.map((provider) => (
            <Tag key={provider.id}>{provider.name}：{provider.balance || '未查询'}</Tag>
          ))}
          <span>前往接码管理 <ArrowRightOutlined /></span>
        </button>
      )}
      <section className="dashboard-kpis" aria-label="关键指标">
        <MetricCard
          loading={loading}
          label="总账号数"
          icon={<ContactsOutlined />}
          value={totalAccounts}
          onClick={() => onNavigate('/accounts')}
        >
          <div className="dashboard-stat-line">
            <span>正常 <b>{acc?.active ?? 0}</b></span>
            <span>退组 <b>{acc?.retired ?? 0}</b></span>
            {(acc?.abandoned ?? 0) > 0 && <span style={{ color: token.colorWarningText }}>废弃号 {acc?.abandoned}</span>}
            <span style={{ color: (acc?.unusable ?? 0) > 0 ? token.colorErrorText : undefined }}>
              不可用 <b>{acc?.unusable ?? 0}</b>
            </span>
          </div>
          <MetricMeter label="正常账号占比" percent={activePercent} />
          <div className="dashboard-stat-line dashboard-labels">
            <Tag>Cookies {acc?.with_cookies ?? 0}/{totalAccounts}</Tag>
            <Tag>2FA {acc?.with_2fa ?? 0}/{totalAccounts}</Tag>
            {(acc?.subscriptions.ultra ?? 0) > 0 && <Tag color="processing">Ultra {acc?.subscriptions.ultra}</Tag>}
          </div>
        </MetricCard>
        <MetricCard
          loading={loading}
          label="家庭组与席位"
          icon={<TeamOutlined />}
          value={grp?.total_groups ?? stats?.total_groups ?? 0}
          suffix="个家庭组"
          onClick={() => onNavigate('/groups')}
        >
          <div className="dashboard-stat-line dashboard-stat-line--split">
            <span>已用席位 <b>{seatsUsed}/{seatCapacity}</b></span>
            <span>空余 {grp?.available_seats ?? 0} 位</span>
          </div>
          <MetricMeter label="已用席位" percent={seatPercent} color={seatPercent >= 90 ? token.colorWarning : undefined} />
          {(grp?.pending_invites ?? 0) > 0 ? (
            <span style={{ color: token.colorWarningText }}>待接受邀请 {grp?.pending_invites}</span>
          ) : (
            <span>满员 {grp?.full_groups ?? 0} 组 · 无待接受邀请</span>
          )}
        </MetricCard>
        <MetricCard
          loading={loading}
          label="美区已就绪"
          icon={<GlobalOutlined />}
          value={verifiedUs}
          suffix={<>/ {totalAccounts}</>}
          onClick={() => onNavigate('/accounts')}
        >
          <div className="dashboard-stat-line dashboard-stat-line--split">
            <span>覆盖率</span><b>{usPercent}%</b>
          </div>
          <MetricMeter label="覆盖率" percent={usPercent} color={(pay?.failed ?? 0) > 0 ? token.colorWarning : undefined} />
          <div className="dashboard-stat-line">
            {(pay?.failed ?? 0) > 0 && <span style={{ color: token.colorErrorText }}>失败 {pay?.failed}</span>}
            {needChangeCount > 0 && <span style={{ color: token.colorWarningText }}>待改区 {needChangeCount}</span>}
            <span>地区未知 {unknownRegionCount}{verifiedUsManual > 0 && <> · 含手动 {verifiedUsManual}</>}</span>
          </div>
        </MetricCard>
        <Tooltip title="点击打开容器远程桌面 (noVNC)">
          <div className="dashboard-runtime-metric">
            <MetricCard
              loading={loading}
              label="运行概况"
              actionLabel="运行概况，打开远程桌面"
              icon={<DesktopOutlined />}
              active={totalRunning > 0}
              value={totalRunning}
              suffix={totalRunning === 0 ? '当前空闲' : undefined}
              onClick={onOpenDesktop}
            >
              <div className="dashboard-stat-line">
                <span>浏览器 <b>{browserPoolLabel}</b></span>
                <span>任务 <b>{runningJobs}</b></span>
                {queuedJobs > 0 && <span style={{ color: token.colorWarningText }}>排队 {queuedJobs}</span>}
              </div>
              {memorySummaryText && (
                <>
                  <MetricMeter label="内存使用率" percent={Math.round(memory?.usage_percent ?? 0)} color={memoryStrokeColor} />
                  <div className="dashboard-memory-line">
                    <span title={memorySummaryText}>{memorySummaryText}</span>
                    <Tag color={pressureMeta.color}>{pressureMeta.label}</Tag>
                  </div>
                </>
              )}
              {totalRunning > 0 ? (
                <div className="dashboard-stat-line">
                  {rt?.running_browser_accounts.slice(0, 2).map((browser) => (
                    <span key={browser.profile_id} className="dashboard-ellipsis">{browser.email}</span>
                  ))}
                  {(rt?.running_browser_accounts.length ?? 0) > 2 && (
                    <span>+{(rt?.running_browser_accounts.length ?? 0) - 2}</span>
                  )}
                  {runningJobs > 0 && runningBrowsers === 0 && <span>{runningJobs} 个后台任务执行中</span>}
                </div>
              ) : !memorySummaryText && (
                <div className="dashboard-stat-line dashboard-stat-line--split">
                  <span>无活跃会话</span><span>远程桌面 →</span>
                </div>
              )}
            </MetricCard>
          </div>
        </Tooltip>
      </section>
    </>
  );
};
