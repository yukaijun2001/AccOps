/** 浏览器配置相关 API */
import client, { API_PREFIX } from './client';

export interface BrowserProfile {
  id: number;
  name: string;
  account_id: number | null;
  account_email: string;
  proxy_type: string;
  proxy_host: string;
  proxy_port: number | null;
  proxy_username: string;
  proxy_password: string;
  user_agent: string;
  os_type: string;
  timezone: string;
  language: string;
  screen_width: number;
  screen_height: number;
  webrtc_disabled: boolean;
  notes: string;
  status: 'running' | 'stopped';
  created_at: string;
  updated_at: string;
}

export type BrowserProfileForm = Omit<BrowserProfile, 'id' | 'account_email' | 'status' | 'created_at' | 'updated_at'>;

const BASE = `${API_PREFIX}/browser-profiles`;

export const getBrowserProfiles = () =>
  client.get<{ profiles: BrowserProfile[] }>(BASE);

export const getBrowserProfile = (id: number) =>
  client.get<BrowserProfile>(`${BASE}/${id}`);

export const createBrowserProfile = (data: BrowserProfileForm) =>
  client.post(BASE, data);

export const updateBrowserProfile = (id: number, data: BrowserProfileForm) =>
  client.put(`${BASE}/${id}`, data);

export const deleteBrowserProfile = (id: number) =>
  client.delete(`${BASE}/${id}`);

export const launchBrowser = (id: number) =>
  client.post(`${BASE}/${id}/launch`);

export const stopBrowser = (id: number) =>
  client.post(`${BASE}/${id}/stop`);

export const focusBrowser = (id: number) =>
  client.post<{ focused: boolean }>(`${BASE}/${id}/focus`);

export const getBrowserStatus = (id: number) =>
  client.get(`${BASE}/${id}/status`);

export interface StorageLastAutoClean {
  ran_at: string;
  trigger: 'startup' | 'scheduled' | 'threshold' | 'browser_stop' | 'manual' | string;
  freed_bytes: number;
  cleaned_count: number;
  removed_orphans: number;
  cleaned_logs: number;
  pruned_dead: number;
}

export interface StorageStats {
  total_bytes: number;
  profile_count: number;
  cleanable_bytes: number;
  orphan_count: number;
  orphan_bytes: number;
  logs_bytes: number;
  expired_logs_bytes: number;
  auto_clean_enabled: boolean;
  last_auto_clean: StorageLastAutoClean | null;
  profiles: {
    dir_name: string;
    profile_id: number | null;
    total_bytes: number;
    cache_bytes: number;
    is_orphan?: boolean;
  }[];
}

export interface CleanResult {
  cleaned_count: number;
  freed_bytes: number;
  cache_freed_bytes?: number;
  orphan_freed_bytes?: number;
  logs_freed_bytes?: number;
  removed_orphans?: number;
  cleaned_logs?: number;
  skipped_running: number;
  pruned_dead: number;
}

export interface PruneDeadResult {
  pruned_count: number;
  pruned_profile_ids: number[];
}

export interface ForceClearResult {
  cleared_alive: number[];
  cleared_dead: number[];
  killed_pids: number[];
  total: number;
}

export const getStorageStats = () =>
  client.get<StorageStats>(`${BASE}/storage/stats`);

export const cleanAllCaches = () =>
  client.post<CleanResult>(`${BASE}/storage/clean`);

export const pruneDeadBrowsers = () =>
  client.post<PruneDeadResult>(`${BASE}/storage/prune-dead`);

export const forceClearAllBrowsers = () =>
  client.post<ForceClearResult>(`${BASE}/storage/force-clear`);

export type MemoryPressureLevel = 'normal' | 'elevated' | 'high' | 'critical';
export type BrowserInstanceState = 'busy' | 'waiting_manual' | 'idle';

export interface ContainerMemorySnapshot {
  available: boolean;
  source: string;
  used_bytes?: number;
  raw_used_bytes?: number;
  inactive_file_bytes?: number;
  limit_bytes?: number;
  available_bytes?: number;
  used_mb: number;
  raw_used_mb: number;
  limit_mb: number;
  available_mb: number;
  usage_percent: number;
  pressure_level: MemoryPressureLevel | string;
}

export interface BrowserPoolInstance {
  profile_id: number;
  account_id: number | null;
  state: BrowserInstanceState | string;
  pid: number | null;
  rss_bytes: number;
  rss_mb: number;
  idle_seconds: number;
  task_count: number;
  manual_reason: string;
}

export interface BrowserPoolSummary {
  running_count: number;
  launching_count: number;
  max_concurrent: number;
  busy_count: number;
  waiting_manual_count: number;
  idle_count: number;
  instances: BrowserPoolInstance[];
  memory: ContainerMemorySnapshot;
}

export interface ReclaimIdleResult {
  reclaimed_profile_ids: number[];
  reclaimed_count: number;
  reasons: Record<string, string>;
  pruned_dead: number[];
  trimmed_tabs: number;
}

export const getBrowserPoolSummary = () =>
  client.get<BrowserPoolSummary>(`${BASE}/pool`);

export const reclaimIdleBrowsers = () =>
  client.post<ReclaimIdleResult>(`${BASE}/pool/reclaim-idle`);

export interface BrowserTabState {
  tab_id: string;
  url: string;
  title: string;
  flow: string;
  flow_label: string;
  stage: string;
  stage_label: string;
  needs_manual: boolean;
}

export interface BrowserGuideFormField {
  key: string;
  label: string;
  type: string;
  input_type?: string | null;
  required: boolean;
  placeholder?: string;
  autocomplete?: string | null;
  max_length?: number | null;
  inputmode?: string | null;
  sensitive?: boolean;
  options?: {
    value: string;
    label: string;
  }[];
}

export interface BrowserGuideForm {
  required: boolean;
  step_key: string;
  step_label: string;
  title: string;
  description: string;
  fields: BrowserGuideFormField[];
  submit_label: string;
  missing_fields?: string[];
}

export interface BrowserPageState {
  running: boolean;
  profile_id: number | null;
  account_id: number | null;
  tab_count: number;
  active_url: string;
  active_title: string;
  flow: string;
  flow_label: string;
  stage: string;
  stage_label: string;
  needs_manual: boolean;
  can_auto_resume: boolean;
  recommended_action: string | null;
  recommended_label: string;
  summary: string;
  last_action: string;
  browser_state?: BrowserInstanceState | 'stopped' | string;
  manual_reason?: string;
  guide_form?: BrowserGuideForm | null;
  tabs: BrowserTabState[];
}

export interface GuideFormSubmitPayload {
  step_key: string;
  values: Record<string, string>;
  submit: boolean;
}

export interface GuideFormSubmitResult {
  ok: boolean;
  filled?: boolean;
  submitted: boolean;
  step_key?: string;
  message?: string;
}

export const getBrowserPageState = (id: number) =>
  client.get<BrowserPageState>(`${BASE}/${id}/page-state`);

export const getAccountBrowserPageState = (accountId: number) =>
  client.get<BrowserPageState>(`${BASE}/by-account/${accountId}/page-state`);

export const submitGuideForm = (
  profileId: number,
  payload: GuideFormSubmitPayload,
) =>
  client.post<GuideFormSubmitResult>(
    `${BASE}/${profileId}/form-submit`,
    payload,
  );
