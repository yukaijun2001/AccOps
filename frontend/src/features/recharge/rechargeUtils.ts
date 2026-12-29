/** 账号 Google AI Ultra 20x 充值支持状态展示。 */

export interface AccountRechargeBadgeMeta {
  label: string;
  color: string;
  tooltip: string;
}

export interface AccountRechargeInput {
  status?: string | null;
  message?: string | null;
  checkedAt?: string | null;
}

function checkedTimeLabel(value?: string | null): string {
  if (!value) return '';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return '';
  return `检测时间：${date.toLocaleString('zh-CN', { hour12: false })}`;
}

export function getAccountRechargeMeta({
  status,
  message,
  checkedAt,
}: AccountRechargeInput): AccountRechargeBadgeMeta {
  const normalized = (status ?? '').trim().toLowerCase();
  const detail = (message ?? '').trim();
  const timeLabel = checkedTimeLabel(checkedAt);
  const mergeTooltip = (fallback: string) =>
    [detail || fallback, timeLabel].filter(Boolean).join('\n');

  if (normalized === 'supported') {
    return {
      label: '支持充值',
      color: 'success',
      tooltip: mergeTooltip('Ultra 20x limits 已弹出添加支付方式入口'),
    };
  }
  if (normalized === 'unsupported') {
    return {
      label: '不支持',
      color: 'default',
      tooltip: mergeTooltip('Ultra 20x limits 未弹出添加支付方式入口'),
    };
  }
  if (normalized === 'error') {
    return {
      label: '检测失败',
      color: 'warning',
      tooltip: mergeTooltip('充值支持检测失败，可稍后重试'),
    };
  }
  return {
    label: '未检测',
    color: 'default',
    tooltip: mergeTooltip('尚未检测 Ultra 20x 是否支持充值'),
  };
}
