import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { UpdateLockOverlayContent } from './UpdateLockOverlay';

const props = {
  branch: 'main',
  deployedSha: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
  targetSha: 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
};

describe('更新页面锁定层', () => {
  it('更新中显示模态锁定层且不提供关闭入口', () => {
    const view = renderToStaticMarkup(
      <UpdateLockOverlayContent {...props} status="running" />,
    );

    expect(view).toContain('role="dialog"');
    expect(view).toContain('aria-modal="true"');
    expect(view).toContain('正在更新 AccOps');
    expect(view).toContain('页面已锁定');
    expect(view).toContain('bbbbbbb');
    expect(view).not.toContain('<button');
    expect(view).not.toContain('关闭');
  });

  it('更新完成后继续保持锁定直到页面刷新', () => {
    const view = renderToStaticMarkup(
      <UpdateLockOverlayContent {...props} status="completed" />,
    );

    expect(view).toContain('更新完成');
    expect(view).toContain('正在刷新页面');
    expect(view).toContain('aria-valuetext="已完成"');
  });
});
