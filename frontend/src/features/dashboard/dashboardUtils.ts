/** 仪表盘纯函数工具（时间解析、任务动作映射、耗时与容量计算） */

import { getAccountRegionMeta } from '@/features/region/regionUtils';

/** 部署后仪表盘默认开启自动刷新 */
export const DEFAULT_DASHBOARD_AUTO_REFRESH = true;

const TIMEZONE_SUFFIX_RE = /(?:[zZ]|[+-]\d{2}:?\d{2})$/;
const BARE_DATETIME_RE = /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/;

/**
 * 解析后端返回的时间字符串：
 * - 已携带 `Z` 或 `±HH:MM` / `±HHMM` 时区后缀的 ISO 字符串直接解析；
 * - 仅对无时区后缀的裸时间（含 SQLite 空格分隔格式）补 `Z` 按 UTC 解释；
 * - 非法或空值返回 null。
 */
export function parseDashboardDate(raw: string | null | undefined): Date | null {
  const text = (raw ?? '').trim();
  if (!text) return null;

  let normalized = text;
  if (!TIMEZONE_SUFFIX_RE.test(normalized) && BARE_DATETIME_RE.test(normalized)) {
    normalized = `${normalized.replace(' ', 'T')}Z`;
  }

  const date = new Date(normalized);
  if (Number.isNaN(date.getTime())) {
    return null;
  }
  return date;
}

/** 格式化仪表盘时间（固定 Asia/Shanghai，非法日期安全回退 '-'） */
export function formatDashboardTime(
  raw: string | null | undefined,
  options?: { includeSeconds?: boolean },
): string {
  const date = parseDashboardDate(raw);
  if (!date) return '-';

  return date.toLocaleString('zh-CN', {
    timeZone: 'Asia/Shanghai',
    hour12: false,
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    ...(options?.includeSeconds ? { second: '2-digit' } : {}),
  });
}

/** 格式化时分秒（用于顶部“最近刷新时间”） */
export function formatClockTime(date: Date | null): string {
  if (!date || Number.isNaN(date.getTime())) return '-';
  return date.toLocaleTimeString('zh-CN', {
    timeZone: 'Asia/Shanghai',
    hour12: false,
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
}

/** 格式化毫秒耗时 */
export function formatDurationMs(durationMs: number | null | undefined): string {
  if (durationMs == null || !Number.isFinite(durationMs) || durationMs < 0) {
    return '-';
  }
  if (durationMs < 1000) {
    return '<1s';
  }
  const totalSeconds = Math.floor(durationMs / 1000);
  if (totalSeconds < 60) {
    return `${totalSeconds}s`;
  }
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  if (hours > 0) {
    return minutes > 0 ? `${hours}h ${minutes}m` : `${hours}h`;
  }
  return seconds > 0 ? `${minutes}m ${seconds}s` : `${minutes}m`;
}

export interface ActionMeta {
  label: string;
  color: string;
}

const ACTION_META_MAP: Record<string, ActionMeta> = {
  login: { label: '自动登录', color: 'blue' },
  'payments-country': { label: '切换美区', color: 'cyan' },
  'family-discover': { label: '同步家庭组', color: 'geekblue' },
  'family-create': { label: '创建家庭组', color: 'purple' },
  'family-invite': { label: '邀请成员', color: 'processing' },
  'family-batch-invite': { label: '批量邀请', color: 'processing' },
  'family-accept': { label: '接受邀请', color: 'green' },
  'family-remove': { label: '移除成员', color: 'volcano' },
  'family-batch-remove': { label: '批量移除', color: 'volcano' },
  'family-swap': { label: '家庭组换号', color: 'gold' },
  'family-leave': { label: '退出家庭组', color: 'orange' },
  oauth: { label: 'OAuth 凭证', color: 'magenta' },
  'phone-verify': { label: '手机验证', color: 'lime' },
};

/** 获取自动化动作中文名称与 Tag 颜色 */
export function getAutomationActionMeta(actionOrOpKey: string | null | undefined): ActionMeta {
  const raw = (actionOrOpKey ?? '').trim();
  if (!raw) {
    return { label: '后台任务', color: 'default' };
  }
  if (ACTION_META_MAP[raw]) {
    return ACTION_META_MAP[raw];
  }
  const normalized = raw.toLowerCase();
  if (ACTION_META_MAP[normalized]) {
    return ACTION_META_MAP[normalized];
  }
  return { label: raw, color: 'default' };
}

export interface JobStatusMeta {
  label: string;
  color: string;
  badgeStatus: 'processing' | 'success' | 'error' | 'default';
}

export function getJobStatusMeta(status: string | null | undefined): JobStatusMeta {
  switch ((status ?? '').toLowerCase()) {
    case 'running':
      return { label: '运行中', color: 'processing', badgeStatus: 'processing' };
    case 'completed':
      return { label: '已完成', color: 'success', badgeStatus: 'success' };
    case 'failed':
      return { label: '失败', color: 'error', badgeStatus: 'error' };
    case 'cancelled':
      return { label: '已取消', color: 'default', badgeStatus: 'default' };
    default:
      return { label: status || '未知', color: 'default', badgeStatus: 'default' };
  }
}

export interface SeatUsageMeta {
  occupied: number;
  available: number;
  percent: number;
  tone: 'full' | 'high' | 'normal';
}

/** 计算家庭组席位占用与进度条状态 */
export function getSeatUsageMeta(
  memberCount: number,
  pendingCount: number,
  maxSeats: number,
): SeatUsageMeta {
  const safeMax = Math.max(1, maxSeats);
  const safeMembers = Math.max(0, memberCount);
  const safePending = Math.max(0, pendingCount);
  const occupied = Math.min(safeMax, safeMembers + safePending);
  const available = Math.max(0, safeMax - safeMembers - safePending);
  const percent = Math.min(100, Math.round((occupied / safeMax) * 100));

  let tone: SeatUsageMeta['tone'] = 'normal';
  if (available === 0) {
    tone = 'full';
  } else if (percent >= 80) {
    tone = 'high';
  }

  return { occupied, available, percent, tone };
}

export interface PaymentBadgeMeta {
  label: string;
  color: string;
}

/** 推导账号美区/付款资料展示徽标 */
export function getPaymentBadgeMeta(
  paymentCountry: string | null | undefined,
  paymentStatus: string | null | undefined,
  regionCode?: string | null,
  regionSource?: string | null,
): PaymentBadgeMeta {
  const meta = getAccountRegionMeta({
    regionCode,
    regionSource,
    paymentCountry,
    paymentStatus,
  });
  return { label: meta.label, color: meta.color };
}

/** 账号主状态展示 */
export function getAccountStatusMeta(status: string | null | undefined): {
  label: string;
  color: string;
} | null {
  switch ((status ?? '').trim().toLowerCase()) {
    case 'unusable':
      return { label: '不可用', color: 'error' };
    case 'retired':
      return { label: '已退组', color: 'default' };
    default:
      return null;
  }
}

/** 订阅状态展示 */
export function getSubscriptionMeta(subscriptionStatus: string | null | undefined): {
  label: string;
  color: string;
} | null {
  const normalized = (subscriptionStatus ?? '').trim().toLowerCase();
  if (!normalized) return null;
  if (normalized === 'ultra') {
    return { label: 'Ultra', color: 'purple' };
  }
  if (normalized === 'free') {
    return { label: 'Free', color: 'default' };
  }
  return { label: subscriptionStatus!.trim(), color: 'blue' };
}

/** 计算带目标定位的跳转地址 */
export function buildAccountSearchRoute(email: string | null | undefined): string {
  const trimmed = (email ?? '').trim();
  if (!trimmed) return '/accounts';
  return `/accounts?search=${encodeURIComponent(trimmed)}`;
}
