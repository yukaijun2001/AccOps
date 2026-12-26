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

export type UpdateOperationStatus = 'idle' | 'queued' | 'running' | 'completed' | 'failed';

export interface UpdateOperation {
  active: boolean;
  status: UpdateOperationStatus;
  phase: string;
  request_id: string;
  target_sha: string;
  deployed_sha: string;
  message: string;
  updated_at: string;
}

export const getUpdateStatus = () =>
  client.get<UpdateStatus>(`${API_PREFIX}/update/status`);

export const getUpdateOperation = (requestId = '') =>
  client.get<UpdateOperation>(`${API_PREFIX}/update/operation`, {
    params: requestId ? { request_id: requestId } : undefined,
  });

export const startUpdate = () =>
  client.post<UpdateOperation>(`${API_PREFIX}/update/apply`);
