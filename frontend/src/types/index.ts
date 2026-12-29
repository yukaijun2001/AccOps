/** 数据类型定义 */

import type { AccountStatus } from '@/constants/accountStatus'

export interface Tag {
  id: number;
  name: string;
  sort_order?: number;
  accounts_count?: number;
  created_at?: string;
  updated_at?: string;
}

export interface FamilyMemberSummary {
  id: number;
  email: string;
  is_owner: boolean;
  is_pending: boolean;
  region_code?: string;
  region_source?: string;
}

export interface Account {
  id: number;
  email: string;
  password: string;
  new_password?: string;
  password_changed_at?: string | null;
  recovery_email?: string;
  totp_secret?: string;
  new_totp_secret?: string;
  totp_secret_changed_at?: string | null;
  family_group_id?: number;
  family_group_name?: string;
  is_family_owner?: boolean;
  is_family_pending?: boolean;
  family_member_count?: number;
  family_owner_id?: number | null;
  family_owner_email?: string;
  family_members?: FamilyMemberSummary[];
  subscription_status?: string;
  subscription_expiry?: string;
  has_cookies?: boolean;
  has_oauth_credential?: boolean;
  validation_url?: string;
  region_code?: string;
  region_source?: '' | 'verified' | 'manual' | string;
  region_profile_id?: string;
  region_verified_at?: string | null;
  recharge_status?: '' | 'supported' | 'unsupported' | 'error' | string;
  recharge_message?: string;
  recharge_checked_at?: string | null;
  payment_status?: string;
  payment_country?: string;
  notes?: string;
  retired_at?: string;
  status?: AccountStatus;
  tags?: Tag[];
  created_at?: string;
  updated_at?: string;
}

/** 账号创建/更新请求体 (与响应 Account 区分开) */
export interface AccountInput {
  email: string;
  password?: string;
  recovery_email?: string;
  totp_secret?: string;
  group_id?: number | null;
  notes?: string;
  tag_ids?: number[];
  region_code?: string;
}

export interface Group {
  id: number;
  name: string;
  main_account_id?: number;
  main_account_email?: string;
  notes?: string;
  accounts?: Account[];
  created_at?: string;
  updated_at?: string;
}

export interface TOTPResponse {
  code: string;
  remaining: number;
  formatted: string;
}

export interface TokenResponse {
  access_token: string;
  token_type: string;
}
