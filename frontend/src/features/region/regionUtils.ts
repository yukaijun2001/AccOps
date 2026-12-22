/** 账号 Google Payments 地区展示与筛选工具（仪表盘 / 账号页 / 家庭组详情共用） */

export type AccountRegionKind =
  | 'us'
  | 'non_us'
  | 'no_profile'
  | 'configured'
  | 'failed'
  | 'unknown';

export interface AccountRegionBadgeMeta {
  label: string;
  color: string;
  tooltip: string;
  kind: AccountRegionKind;
  isManual: boolean;
}

export interface AccountRegionInput {
  regionCode?: string | null;
  regionSource?: string | null;
  regionProfileId?: string | null;
  paymentCountry?: string | null;
  paymentStatus?: string | null;
}

export const REGION_FILTER_OPTIONS = [
  { label: '美区 US', value: 'us' },
  { label: '需改美区（非美区/无资料）', value: 'need_change' },
  { label: '仅非美区', value: 'non_us' },
  { label: '无付款资料', value: 'no_profile' },
  { label: '地区未知', value: 'unknown' },
] as const;

export const VALID_REGION_FILTERS = new Set<string>(
  REGION_FILTER_OPTIONS.map((item) => item.value),
);

export const MANUAL_REGION_OPTIONS = [
  { label: '未设置（可自动检测）', value: '' },
  { label: '美区 (US) · 手动标记', value: 'US' },
  { label: '日本 (JP)', value: 'JP' },
  { label: '英国 (GB)', value: 'GB' },
  { label: '新加坡 (SG)', value: 'SG' },
  { label: '香港 (HK)', value: 'HK' },
  { label: '台湾 (TW)', value: 'TW' },
  { label: '越南 (VN)', value: 'VN' },
  { label: '土耳其 (TR)', value: 'TR' },
  { label: '印度 (IN)', value: 'IN' },
  { label: '德国 (DE)', value: 'DE' },
  { label: '加拿大 (CA)', value: 'CA' },
  { label: '澳大利亚 (AU)', value: 'AU' },
] as const;

/** 推导账号当前地区徽标与说明（不区分改区与原生美区门槛，来源只认实测和手动） */
export function getAccountRegionMeta({
  regionCode,
  regionSource,
  regionProfileId,
  paymentCountry,
  paymentStatus,
}: AccountRegionInput): AccountRegionBadgeMeta {
  const directCode = (regionCode ?? '').trim().toUpperCase();
  const source = (regionSource ?? '').trim().toLowerCase();
  const profileId = (regionProfileId ?? '').trim();
  const payCountry = (paymentCountry ?? '').trim().toUpperCase();
  const payStatus = (paymentStatus ?? '').trim().toLowerCase();

  const effectiveCode = directCode || (payStatus === 'verified' ? payCountry : '');
  const isManual = Boolean(directCode) && source === 'manual';
  const pidSuffix = profileId ? ` · Profile ${profileId}` : '';

  if (effectiveCode === 'US') {
    return {
      label: '美区 US',
      color: 'success',
      tooltip: isManual
        ? '手动标记：美国 (US)（可随时点检测图标实测核验）'
        : `实测确认：美国 (US)${pidSuffix}`,
      kind: 'us',
      isManual,
    };
  }

  if (payStatus === 'failed') {
    return {
      label: '改区失败',
      color: 'error',
      tooltip: effectiveCode && effectiveCode !== 'NONE'
        ? `上次改美区失败，当前实测地区：${effectiveCode}${pidSuffix}`
        : '上次改美区未通过，请排查后重试',
      kind: 'failed',
      isManual: false,
    };
  }

  if (effectiveCode === 'NONE') {
    return {
      label: '无付款资料',
      color: 'warning',
      tooltip: payStatus === 'configured'
        ? '实测暂无 Google Payments 资料（已配置美区卡，待执行切换）'
        : '实测暂无 Google Payments 资料，可直接绑卡创建美区资料',
      kind: 'no_profile',
      isManual: false,
    };
  }

  if (effectiveCode) {
    const sourceLabel = isManual ? '手动标记' : '实测确认';
    const cfgHint = payStatus === 'configured' ? '（已配置美区卡，待执行切换）' : '（非美区，需改美区）';
    return {
      label: `地区 ${effectiveCode}`,
      color: 'warning',
      tooltip: `${sourceLabel}：${effectiveCode}${pidSuffix}${cfgHint}`,
      kind: 'non_us',
      isManual,
    };
  }

  if (payStatus === 'configured') {
    return {
      label: '待切换',
      color: 'processing',
      tooltip: '已配置美区卡与账单地址，待执行改美区',
      kind: 'configured',
      isManual: false,
    };
  }

  return {
    label: '地区未知',
    color: 'default',
    tooltip: '尚未检测地区，可一键纯 HTTP 检测或手动标记',
    kind: 'unknown',
    isManual: false,
  };
}
