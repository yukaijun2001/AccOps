import { describe, expect, it } from 'vitest';
import { findPages, pages } from './pages';

describe('快速切换页面', () => {
  it('不输入关键词时按导航顺序显示所有页面，路径不重复', () => {
    expect(findPages('　 ')).toEqual(pages);
    expect(new Set(pages.map(({ path }) => path)).size).toBe(6);
  });

  it.each([
    ['总览', '/dashboard'],
    ['账号', '/accounts'],
    ['家庭组', '/groups'],
    ['  JieMa  GUANLI ', '/sms'],
    ['ＸＴＳＺ', '/settings'],
    ['Network  配置', '/environment'],
    ['/groups', '/groups'],
  ])('按关键词 %s 匹配 %s', (query, path) => {
    expect(findPages(query).map((page) => page.path)).toEqual([path]);
  });

  it('不把不同页面的关键词合并匹配', () => {
    expect(findPages('账号 数据库')).toEqual([]);
  });
});
