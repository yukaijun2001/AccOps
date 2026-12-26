import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { DashboardKpiRow } from './DashboardKpiRow';
import { AlertsPanel } from './DashboardPanels';

describe('仪表盘信息状态', () => {
  it('首次加载时显示骨架而不是零值', () => {
    const view = renderToStaticMarkup(
      <DashboardKpiRow stats={null} loading onNavigate={() => {}} onOpenDesktop={() => {}} />,
    );
    expect(view.match(/aria-busy="true"/g)).toHaveLength(4);
    expect(view).not.toContain('dashboard-figure');
    expect(view).not.toContain('当前空闲');
  });

  it.each([
    { loading: true, stale: false, healthy: false },
    { loading: false, stale: true, healthy: false },
    { loading: false, stale: false, healthy: true },
  ])('加载中和过期时不声称健康：%o', ({ loading, stale, healthy }) => {
    const view = renderToStaticMarkup(
      <AlertsPanel alerts={[]} loading={loading} stale={stale} onNavigate={() => {}} />,
    );
    expect(view.includes('健康')).toBe(healthy);
    expect(view.includes('上次数据')).toBe(stale);
  });
});
