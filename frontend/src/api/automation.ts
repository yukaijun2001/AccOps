/** 自动化操作相关 API */
import type { AutomationJobSnapshot, StepMsg } from '@/types/automation';
import client, { API_PREFIX } from './client';

const BASE = `${API_PREFIX}/automation`;

export interface AutomationResult {
  success: boolean;
  message: string;
  step: string;
  details: Record<string, unknown>;
}

/** 自动登录 Google */
export const autoLogin = (accountId: number) =>
  client.post<AutomationResult>(`${BASE}/login`, { account_id: accountId });

/** 创建家庭组 */
export const createFamilyGroup = (accountId: number) =>
  client.post<AutomationResult>(`${BASE}/family/create`, { account_id: accountId });

/** 发送家庭组邀请 */
export const sendFamilyInvite = (accountId: number, inviteEmail: string) =>
  client.post<AutomationResult>(`${BASE}/family/invite`, {
    account_id: accountId,
    invite_email: inviteEmail,
  });

/** 接受家庭组邀请 */
export const acceptFamilyInvite = (accountId: number) =>
  client.post<AutomationResult>(`${BASE}/family/accept`, { account_id: accountId });

/** 移除家庭组成员 */
export const removeFamilyMember = (accountId: number, memberEmail: string) =>
  client.post<AutomationResult>(`${BASE}/family/remove-member`, {
    account_id: accountId,
    member_email: memberEmail,
  });

/** 退出家庭组 */
export const leaveFamilyGroup = (accountId: number) =>
  client.post<AutomationResult>(`${BASE}/family/leave`, { account_id: accountId });

/** 同步家庭组状态 (纯 HTTP, 不需要浏览器) */
export interface DiscoverResult {
  success: boolean;
  has_group: boolean;
  role: string;
  members: { name: string; email: string; role: string }[];
  member_count: number;
  message: string;
  cookies_expired?: boolean;
}

export const discoverFamily = (accountId: number) =>
  client.post<DiscoverResult>(`${BASE}/family/discover`, { account_id: accountId });

/** 为管理号开启 Share Google One with family (纯 HTTP 优先, 运行中浏览器自动兜底) */
export const enableFamilyGoogleOneSharing = (accountId: number) =>
  client.post<AutomationResult>(`${BASE}/family/share-google-one`, { account_id: accountId });

/** 获取 OAuth 凭证 JSON */
export type OAuthCredential = Record<string, unknown>;

export const getOAuthCredential = (accountId: number) =>
  client.get<OAuthCredential>(`${BASE}/oauth/credential/${accountId}`);

/** 下载 OAuth 凭证文件 */
export const downloadOAuthCredential = async (accountId: number) => {
  const res = await client.get<Blob>(`${BASE}/oauth/credential/${accountId}/download`, {
    responseType: 'blob',
  });
  const disposition = (res.headers['content-disposition'] as string) || '';
  const match = disposition.match(/filename="?(.+?)"?$/i);
  const filename = match ? decodeURIComponent(match[1]) : 'credential.json';
  return { blob: res.data, filename };
};

/** 查询服务端正在运行及近期完成的自动化任务（用于刷新页面后恢复进度） */
export const getAutomationJobs = () =>
  client.get<{ jobs: AutomationJobSnapshot[] }>(`${BASE}/jobs`);

/** 显式取消指定账号的后台自动化任务 */
export const cancelAutomationJob = (accountId: number) =>
  client.post<{ cancelled: boolean; account_id: number }>(`${BASE}/jobs/${accountId}/cancel`);

/** 修改密码模式 */
export type PasswordChangeMode = 'random_each' | 'random_shared' | 'custom';

export type PasswordBatchStatus = 'running' | 'completed' | 'partial' | 'failed' | 'cancelled';
export type PasswordBatchItemStatus = 'pending' | 'running' | 'success' | 'failed' | 'cancelled' | 'skipped';

export interface PasswordBatchItem {
  account_id: number;
  email: string;
  status: PasswordBatchItemStatus;
  new_password: string;
  password_length: number;
  message: string;
  error_code: string | null;
  needs_manual: boolean;
  current_url: string;
  profile_id: number | null;
  browser_running: boolean;
  steps: StepMsg[];
  started_at: number | null;
  finished_at: number | null;
  duration_ms: number;
}

export interface PasswordBatchSnapshot {
  batch_id: string;
  mode: PasswordChangeMode;
  password_length: number;
  auto_close_browser: boolean;
  status: PasswordBatchStatus;
  total: number;
  completed_count: number;
  success_count: number;
  failed_count: number;
  cancelled_count: number;
  skipped_count: number;
  running_count: number;
  pending_count: number;
  active_account_id: number | null;
  active_account_ids?: number[];
  started_at: number;
  finished_at: number | null;
  items: PasswordBatchItem[];
}

export interface StartPasswordBatchRequest {
  account_ids: number[];
  mode: PasswordChangeMode;
  length: number;
  new_password?: string;
  auto_close_browser?: boolean;
}

/** 后端生成随机大小写字母+数字密码 */
export const generateRandomPasswords = (length: number, count: number = 1) =>
  client.post<{ password: string; passwords: string[]; length: number }>(
    `${BASE}/password/generate`,
    { length, count },
  );

/** 启动单次或批量修改 Google 密码后台任务 */
export const startPasswordBatch = (payload: StartPasswordBatchRequest) =>
  client.post<PasswordBatchSnapshot>(`${BASE}/password/batch`, payload);

/** 获取运行中及近期的改密任务列表（页面刷新后可恢复进度） */
export const listPasswordBatches = () =>
  client.get<{ batches: PasswordBatchSnapshot[] }>(`${BASE}/password/batch`);

/** 获取指定改密任务的实时快照 */
export const getPasswordBatch = (batchId: string) =>
  client.get<PasswordBatchSnapshot>(`${BASE}/password/batch/${batchId}`);

/** 取消正在运行的改密任务 */
export const cancelPasswordBatch = (batchId: string) =>
  client.post<{ cancelled: boolean; batch_id: string }>(`${BASE}/password/batch/${batchId}/cancel`);

/** 沿用原改密批次模式与密码配置，续跑指定或全部失败/已取消账号 */
export const retryPasswordBatch = (batchId: string, accountIds?: number[]) =>
  client.post<PasswordBatchSnapshot>(
    `${BASE}/password/batch/${batchId}/retry`,
    accountIds && accountIds.length > 0 ? { account_ids: accountIds } : {},
  );

export type DeviceSignoutBatchStatus = PasswordBatchStatus;
export type DeviceSignoutBatchItemStatus = PasswordBatchItemStatus;

export interface DeviceSignoutBatchItem {
  account_id: number;
  email: string;
  status: DeviceSignoutBatchItemStatus;
  message: string;
  error_code: string | null;
  needs_manual: boolean;
  current_url: string;
  profile_id: number | null;
  browser_running: boolean;
  signed_out_count: number;
  current_session_kept: boolean;
  steps: StepMsg[];
  started_at: number | null;
  finished_at: number | null;
  duration_ms: number;
}

export interface DeviceSignoutBatchSnapshot {
  batch_id: string;
  auto_close_browser: boolean;
  status: DeviceSignoutBatchStatus;
  total: number;
  completed_count: number;
  success_count: number;
  failed_count: number;
  cancelled_count: number;
  skipped_count: number;
  running_count: number;
  pending_count: number;
  active_account_id: number | null;
  active_account_ids?: number[];
  started_at: number;
  finished_at: number | null;
  items: DeviceSignoutBatchItem[];
}

export interface StartDeviceSignoutBatchRequest {
  account_ids: number[];
  auto_close_browser?: boolean;
}

/** 启动批量登出 Google 其他设备后台任务 */
export const startDeviceSignoutBatch = (payload: StartDeviceSignoutBatchRequest) =>
  client.post<DeviceSignoutBatchSnapshot>(`${BASE}/signout-others/batch`, payload);

/** 获取运行中及近期的批量登出任务列表 */
export const listDeviceSignoutBatches = () =>
  client.get<{ batches: DeviceSignoutBatchSnapshot[] }>(`${BASE}/signout-others/batch`);

/** 获取指定批量登出任务的实时快照 */
export const getDeviceSignoutBatch = (batchId: string) =>
  client.get<DeviceSignoutBatchSnapshot>(`${BASE}/signout-others/batch/${batchId}`);

/** 取消正在运行的批量登出任务 */
export const cancelDeviceSignoutBatch = (batchId: string) =>
  client.post<{ cancelled: boolean; batch_id: string }>(
    `${BASE}/signout-others/batch/${batchId}/cancel`,
  );

/** 在原批次内续跑指定或全部失败/已取消账号 */
export const retryDeviceSignoutBatch = (batchId: string, accountIds?: number[]) =>
  client.post<DeviceSignoutBatchSnapshot>(
    `${BASE}/signout-others/batch/${batchId}/retry`,
    accountIds && accountIds.length > 0 ? { account_ids: accountIds } : {},
  );
