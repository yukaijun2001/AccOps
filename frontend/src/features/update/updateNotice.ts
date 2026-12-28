import type { UpdateOperation, UpdateStatus } from '@/api/update';

export const UPDATE_POLL_INTERVAL_MS = 5 * 60 * 1000;
export const UPDATE_DISMISS_STORAGE_KEY = 'accops:update-dismissed-sha';

export function shortRevision(sha: string | null | undefined): string {
  return sha ? sha.slice(0, 7) : '';
}

export function shouldShowUpdate(
  status: UpdateStatus | null | undefined,
  dismissedSha: string,
): boolean {
  return Boolean(
    status
      && status.status === 'ok'
      && status.update_available
      && status.latest_sha
      && status.latest_sha !== dismissedSha,
  );
}

export function isUpdateOperationActive(
  operation: UpdateOperation | null | undefined,
): boolean {
  return operation?.status === 'queued' || operation?.status === 'running';
}

export function isUpdateOperationFailed(
  operation: UpdateOperation | null | undefined,
): boolean {
  return operation?.status === 'failed';
}

export type UpdateLockPhase = 'queued' | 'running' | 'completed';

export function getUpdateLockPhase(
  operation: UpdateOperation | null | undefined,
): UpdateLockPhase | null {
  const status = operation?.status;
  if (status === 'queued' || status === 'running' || status === 'completed') {
    return status;
  }
  return null;
}

export function formatUpdateCheckTime(value: string): string {
  if (!value) {
    return '';
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return '';
  }
  return date.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
}
