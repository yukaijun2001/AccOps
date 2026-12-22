/** 存储清理纯函数工具 */
import type { StorageLastAutoClean, StorageStats } from '@/api/browser';
import { formatDashboardTime } from '@/features/dashboard/dashboardUtils';

export const ONE_GB = 1024 * 1024 * 1024;
export const FIVE_GB = 5 * ONE_GB;

/** 字节数转可读单位 */
export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB'];
  const i = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
  const value = bytes / Math.pow(1024, i);
  return `${value.toFixed(i >= 2 ? 1 : 0)} ${units[i]}`;
}

/** 计算总可释放空间（缓存 + 孤儿目录 + 过期日志） */
export function getReclaimableBytes(stats: StorageStats | null): number {
  if (!stats) return 0;
  return (
    Math.max(0, stats.cleanable_bytes || 0) +
    Math.max(0, stats.orphan_bytes || 0) +
    Math.max(0, stats.expired_logs_bytes || 0)
  );
}

/** 计算可释放空间占比（0-100） */
export function getReclaimablePercent(stats: StorageStats | null): number {
  if (!stats || stats.total_bytes <= 0) return 0;
  const reclaimable = getReclaimableBytes(stats);
  return Math.min(100, Math.round((reclaimable / stats.total_bytes) * 100));
}

const TRIGGER_LABELS: Record<string, string> = {
  startup: '启动自动巡检',
  scheduled: '定时自动清理',
  threshold: '超阈值自动清理',
  browser_stop: '关闭浏览器自动清理',
  manual: '手动立即清理',
};

/** 映射自动/手动清理触发来源中文标签 */
export function formatCleanupTrigger(trigger: string | null | undefined): string {
  const key = (trigger ?? '').trim().toLowerCase();
  return TRIGGER_LABELS[key] ?? '自动清理';
}

/** 生成上次清理的单行可读摘要 */
export function formatCleanupSummary(record: StorageLastAutoClean): string {
  const timeStr = formatDashboardTime(record.ran_at);
  const triggerLabel = formatCleanupTrigger(record.trigger);
  const details: string[] = [];
  if (record.cleaned_count > 0) {
    details.push(`清理 ${record.cleaned_count} 个 Profile`);
  }
  if (record.removed_orphans > 0) {
    details.push(`回收 ${record.removed_orphans} 个孤儿目录`);
  }
  if (record.cleaned_logs > 0) {
    details.push(`清理 ${record.cleaned_logs} 个过期日志`);
  }
  if (record.pruned_dead > 0) {
    details.push(`剔除 ${record.pruned_dead} 个僵尸记录`);
  }
  const detailPart = details.length > 0 ? `（${details.join('，')}）` : '';
  return `${triggerLabel} · ${timeStr} · 释放 ${formatBytes(record.freed_bytes)}${detailPart}`;
}
