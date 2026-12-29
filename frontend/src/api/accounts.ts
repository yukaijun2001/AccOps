/** 账号相关 API */
import client, { API_PREFIX } from './client';
import type { Account, AccountInput, TOTPResponse } from '@/types';
import type { AccountStatus } from '@/constants/accountStatus';

export interface GetAccountsParams {
  search?: string;
  page?: number;
  pageSize?: number;
  ownerOnly?: boolean;
  sortBy?: string;
  sortOrder?: string;
  tagIds?: number[];
  region?: string;
  familyRole?: string;
  familyGroupId?: number;
  viewMode?: 'flat' | 'grouped';
}

export interface GetAccountsResponse {
  accounts: Account[];
  total: number;
  page: number;
  page_size: number;
  unit_total?: number;
  grouped_count?: number;
  ungrouped_count?: number;
}

export const getAccounts = ({
  search,
  page = 1,
  pageSize = 20,
  ownerOnly = false,
  sortBy = 'created_at',
  sortOrder = 'desc',
  tagIds,
  region,
  familyRole,
  familyGroupId,
  viewMode = 'flat',
}: GetAccountsParams = {}) => {
  const params = new URLSearchParams();
  if (search) params.append('search', search);
  params.append('page', String(page));
  params.append('page_size', String(pageSize));
  if (ownerOnly) params.append('owner_only', 'true');
  params.append('sort_by', sortBy);
  params.append('sort_order', sortOrder);
  if (tagIds && tagIds.length > 0) {
    params.append('tag_ids', tagIds.join(','));
  }
  if (region && region !== 'all') {
    params.append('region', region);
  }
  if (familyRole) {
    params.append('family_role', familyRole);
  }
  if (familyGroupId !== undefined && familyGroupId !== null) {
    params.append('family_group_id', String(familyGroupId));
  }
  if (viewMode === 'grouped') {
    params.append('view_mode', 'grouped');
  }
  return client.get<GetAccountsResponse>(`${API_PREFIX}/accounts?${params}`);
};

export const getAccount = (id: number) =>
  client.get<Account>(`${API_PREFIX}/accounts/${id}`);

export const createAccount = (data: AccountInput) =>
  client.post<{ id: number; message: string }>(`${API_PREFIX}/accounts`, data);

export const updateAccount = (id: number, data: AccountInput) =>
  client.put<{ message: string }>(`${API_PREFIX}/accounts/${id}`, data);

export const deleteAccount = (id: number) =>
  client.delete<{ message: string }>(`${API_PREFIX}/accounts/${id}`);

export interface BatchDeleteAccountsResponse {
  message: string;
  deleted_count: number;
  deleted_ids: number[];
  missing_count: number;
  missing_ids: number[];
}

export const batchDeleteAccounts = (accountIds: number[]) =>
  client.post<BatchDeleteAccountsResponse>(`${API_PREFIX}/accounts/batch-delete`, {
    account_ids: accountIds,
  });

export const getTOTP = (accountId: number) =>
  client.get<TOTPResponse>(`${API_PREFIX}/accounts/${accountId}/totp`);

export interface ImportResult {
  message: string;
  success: number;
  skipped: number;
  failed: number;
  total_lines?: number;
  total_details?: number;
  details_truncated?: boolean;
  details: { email?: string; line?: string; status: string; reason?: string; id?: number }[];
}

export const importAccounts = (text: string, notes?: string) =>
  client.post<ImportResult>(`${API_PREFIX}/accounts/import`, { text, notes });

export const getAvailableAccounts = (search?: string) => {
  const params = new URLSearchParams();
  if (search) params.append('search', search);
  return client.get<{ accounts: { id: number; email: string }[] }>(`${API_PREFIX}/accounts/available?${params}`);
};

export const setAccountStatus = (id: number, status: AccountStatus) =>
  client.put<{ message: string; status: AccountStatus }>(`${API_PREFIX}/accounts/${id}/status`, { status });

export const markAccountUnusable = (id: number) =>
  client.post<{ message: string }>(`${API_PREFIX}/accounts/${id}/mark-unusable`);

export const clearAccountStatus = (id: number) =>
  client.post<{ message: string }>(`${API_PREFIX}/accounts/${id}/clear-status`);

export const batchUpdateTags = (
  accountIds: number[],
  tagIds: number[],
  mode: 'add' | 'replace' | 'remove' = 'add',
  replaceFromId?: number,
) =>
  client.post<{ message: string; count: number }>(`${API_PREFIX}/accounts/batch-tags`, {
    account_ids: accountIds,
    tag_ids: tagIds,
    mode,
    replace_from_id: replaceFromId,
  });

export interface RegionProbeItem {
  account_id: number;
  email: string;
  status: 'detected' | 'no_profile' | 'no_cookies' | 'auth_expired' | 'not_found' | 'error' | string;
  region_code: string;
  region_source: string;
  region_profile_id: string;
  country_name: string;
  message: string;
}

export interface BatchRegionProbeResponse {
  total: number;
  us_count: number;
  other_count: number;
  no_profile_count: number;
  no_cookies_count: number;
  auth_expired_count: number;
  error_count: number;
  message: string;
  results: RegionProbeItem[];
}

export const batchUpdateRegion = (accountIds: number[], regionCode: string) =>
  client.post<{ message: string; count: number; region_code: string }>(
    `${API_PREFIX}/accounts/batch-region`,
    {
      account_ids: accountIds,
      region_code: regionCode,
    },
  );

export const batchCheckRegions = (
  options: { accountIds?: number[]; onlyUnknown?: boolean } = {},
) =>
  client.post<BatchRegionProbeResponse>(`${API_PREFIX}/accounts/check-region`, {
    account_ids: options.accountIds && options.accountIds.length > 0 ? options.accountIds : null,
    only_unknown: options.onlyUnknown ?? true,
  });

export const checkAccountRegion = (accountId: number) =>
  client.post<RegionProbeItem>(`${API_PREFIX}/accounts/${accountId}/check-region`);

export interface RechargeProbeItem {
  account_id: number;
  email: string;
  status:
    | 'supported'
    | 'unsupported'
    | 'no_login'
    | 'auth_expired'
    | 'not_found'
    | 'busy'
    | 'error'
    | string;
  recharge_status: '' | 'supported' | 'unsupported' | 'error' | string;
  message: string;
  checked_at?: string | null;
}

export interface BatchRechargeProbeResponse {
  total: number;
  supported_count: number;
  unsupported_count: number;
  error_count: number;
  no_login_count: number;
  message: string;
  results: RechargeProbeItem[];
}

export const batchCheckRecharges = (
  options: { accountIds?: number[]; onlyUnknown?: boolean } = {},
) =>
  client.post<BatchRechargeProbeResponse>(`${API_PREFIX}/accounts/check-recharge`, {
    account_ids: options.accountIds && options.accountIds.length > 0 ? options.accountIds : null,
    only_unknown: options.onlyUnknown ?? true,
  });

export const checkAccountRecharge = (accountId: number) =>
  client.post<RechargeProbeItem>(`${API_PREFIX}/accounts/${accountId}/check-recharge`);

export interface ExportAccountItem {
  id: number;
  email: string;
  password: string;
  totp_secret: string;
}

export interface ExportAccountsParams {
  accountIds?: number[];
  search?: string;
  ownerOnly?: boolean;
  sortBy?: string;
  sortOrder?: string;
  tagIds?: number[];
  region?: string;
  familyRole?: string;
  familyGroupId?: number;
}

export interface ExportAccountsResponse {
  accounts: ExportAccountItem[];
  total: number;
}

/** 从后端实时拉取最新账号数据用于导出（不分页，确保始终导出修改后的最新密码） */
export const exportAccounts = ({
  accountIds,
  search,
  ownerOnly = false,
  sortBy = 'created_at',
  sortOrder = 'desc',
  tagIds,
  region,
  familyRole,
  familyGroupId,
}: ExportAccountsParams = {}) => {
  const params = new URLSearchParams();
  params.append('format', 'json');
  if (accountIds && accountIds.length > 0) {
    params.append('account_ids', accountIds.join(','));
  } else {
    if (search) params.append('search', search);
    if (ownerOnly) params.append('owner_only', 'true');
    params.append('sort_by', sortBy);
    params.append('sort_order', sortOrder);
    if (tagIds && tagIds.length > 0) {
      params.append('tag_ids', tagIds.join(','));
    }
    if (region && region !== 'all') {
      params.append('region', region);
    }
    if (familyRole) {
      params.append('family_role', familyRole);
    }
    if (familyGroupId !== undefined && familyGroupId !== null) {
      params.append('family_group_id', String(familyGroupId));
    }
  }
  return client.get<ExportAccountsResponse>(`${API_PREFIX}/accounts/export?${params}`);
};
