/** 仪表盘 API */
import client, { API_PREFIX } from './client';
import type { BrowserInstanceState, ContainerMemorySnapshot } from './browser';

export interface DashboardSubscriptionBreakdown {
  ultra: number;
  free: number;
  unknown: number;
}

export interface DashboardAccountsSummary {
  total: number;
  active: number;
  retired: number;
  unusable: number;
  abandoned: number;
  with_cookies: number;
  without_cookies: number;
  with_2fa: number;
  without_2fa: number;
  with_group: number;
  ungrouped: number;
  pending_invites: number;
  subscriptions: DashboardSubscriptionBreakdown;
}

export interface DashboardPaymentsSummary {
  verified_us: number;
  verified_us_manual?: number;
  verified_other: number;
  failed: number;
  configured: number;
  no_profile?: number;
  unknown?: number;
  unconfigured: number;
}

export interface DashboardGroupItem {
  id: number;
  name: string;
  main_account_id: number | null;
  main_account_email: string;
  member_count: number;
  local_account_count: number;
  pending_count: number;
  max_seats: number;
  available_seats: number;
  subscription_status: string;
  subscription_expiry: string;
  updated_at: string | null;
}

export interface DashboardGroupsSummary {
  total_groups: number;
  total_seats_used: number;
  total_seats_capacity: number;
  available_seats: number;
  full_groups: number;
  pending_invites: number;
  items: DashboardGroupItem[];
}

export interface DashboardRunningBrowserAccount {
  profile_id: number;
  account_id: number | null;
  email: string;
}

export interface DashboardRecentJob {
  job_id: string;
  account_id: number | null;
  account_email: string;
  action: string;
  op_key: string;
  status: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled' | string;
  started_at: string | null;
  finished_at: string | null;
  duration_ms: number;
  step_count: number;
  current_step: string;
  message: string;
}

export interface DashboardRuntimeSummary {
  running_browsers: number;
  running_browser_accounts: DashboardRunningBrowserAccount[];
  running_jobs: number;
  recent_jobs: DashboardRecentJob[];
}

export interface DashboardBrowserInstance {
  profile_id: number;
  account_id: number | null;
  email: string;
  state: BrowserInstanceState | string;
  rss_mb: number;
  idle_seconds: number;
  task_count: number;
  manual_reason: string;
}

export interface DashboardResourcesSummary {
  max_concurrent_browsers: number;
  running_browsers: number;
  launching_browsers: number;
  busy_browsers: number;
  waiting_manual_browsers: number;
  idle_browsers: number;
  queued_jobs: number;
  browser_instances: DashboardBrowserInstance[];
  memory: Partial<ContainerMemorySnapshot>;
}

export interface DashboardAlertSample {
  id: number;
  email: string;
  detail: string;
  group_id: number | null;
}

export type DashboardAlertSeverity = 'error' | 'warning' | 'info';

export interface DashboardAlert {
  key: string;
  severity: DashboardAlertSeverity;
  title: string;
  count: number;
  description: string;
  route: string;
  samples: DashboardAlertSample[];
}

export interface DashboardRecentAccount {
  id: number;
  email: string;
  status: string;
  group_id: number | null;
  group_name: string;
  is_family_pending: boolean;
  subscription_status: string;
  subscription_expiry: string;
  has_cookies: boolean;
  has_2fa: boolean;
  region_code?: string;
  region_source?: string;
  region_profile_id?: string;
  payment_country: string;
  payment_status: string;
  updated_at: string | null;
}

export interface DashboardSmsProviderItem {
  id: number;
  name: string;
  provider_type: string;
  balance: string;
}

export interface DashboardSmsSummary {
  provider_count: number;
  providers: DashboardSmsProviderItem[];
}

export interface DashboardStats {
  total_accounts: number;
  total_groups: number;
  with_2fa: number;
  without_2fa: number;
  with_group: number;
  recent_accounts: DashboardRecentAccount[];
  accounts_summary: DashboardAccountsSummary;
  payments_summary: DashboardPaymentsSummary;
  groups_summary: DashboardGroupsSummary;
  runtime_summary: DashboardRuntimeSummary;
  resources_summary?: DashboardResourcesSummary;
  alerts: DashboardAlert[];
  sms_summary: DashboardSmsSummary;
}

export const getDashboardStats = () => client.get<DashboardStats>(`${API_PREFIX}/dashboard`);
