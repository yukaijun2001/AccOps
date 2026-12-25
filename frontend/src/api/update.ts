/** 版本更新检测 API */
import client, { API_PREFIX } from './client';

export interface UpdateStatus {
  status: 'ok' | 'unknown';
  branch: string;
  deployed_sha: string;
  latest_sha: string;
  update_available: boolean;
  checked_at: string;
  last_attempt_at: string;
}

export const getUpdateStatus = () =>
  client.get<UpdateStatus>(`${API_PREFIX}/update/status`);
