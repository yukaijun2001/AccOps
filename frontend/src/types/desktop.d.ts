export {};

declare global {
  interface Window {
    accopsDesktop?: {
      updater: {
        getState: () => Promise<import('@/features/update/desktopUpdaterTypes').DesktopUpdateState>;
        check: () => Promise<import('@/features/update/desktopUpdaterTypes').DesktopUpdateState>;
        download: () => Promise<import('@/features/update/desktopUpdaterTypes').DesktopUpdateState>;
        install: () => Promise<import('@/features/update/desktopUpdaterTypes').DesktopUpdateState>;
        openRelease: () => Promise<void>;
        onState: (
          callback: (state: import('@/features/update/desktopUpdaterTypes').DesktopUpdateState) => void,
        ) => () => void;
      };
      desktopInput?: {
        setRemoteInputCapture: (active: boolean) => Promise<{ active: boolean }>;
      };
    };
  }
}
