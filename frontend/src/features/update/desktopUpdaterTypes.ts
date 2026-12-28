export type DesktopUpdateStatus =
  | 'disabled'
  | 'idle'
  | 'checking'
  | 'not-available'
  | 'available'
  | 'downloading'
  | 'downloaded'
  | 'error';

export interface DesktopUpdateState {
  status: DesktopUpdateStatus;
  currentVersion: string;
  availableVersion: string;
  percent: number;
  message: string;
  canInstall: boolean;
  isPackaged: boolean;
  releaseUrl: string;
}
