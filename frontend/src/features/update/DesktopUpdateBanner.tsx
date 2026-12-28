import { useEffect, useState } from 'react';
import { Button, Progress, Tooltip, theme } from 'antd';
import {
  CloudDownloadOutlined,
  LoadingOutlined,
  ReloadOutlined,
} from '@ant-design/icons';
import type { DesktopUpdateState } from './desktopUpdaterTypes';
import './UpdateBanner.css';

const VISIBLE_STATUSES = new Set(['available', 'downloading', 'downloaded', 'error']);
type DesktopUpdaterApi = NonNullable<Window['accopsDesktop']>['updater'];

function DesktopUpdateBanner() {
  const { token } = theme.useToken();
  const [state, setState] = useState<DesktopUpdateState | null>(null);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState('');
  // contextBridge 暴露的对象跨渲染可能重新生成代理引用；固定首次引用，避免订阅被反复重建。
  const [api] = useState<DesktopUpdaterApi | undefined>(
    () => (typeof window !== 'undefined' ? window.accopsDesktop?.updater : undefined),
  );

  useEffect(() => {
    if (!api) return undefined;
    let active = true;
    let receivedStateEvent = false;
    const unsubscribe = api.onState((next) => {
      receivedStateEvent = true;
      if (active) setState(next);
    });
    void api.getState()
      .then((next) => {
        // 订阅先于快照读取；若期间已有新事件，避免旧快照把新状态覆盖回去。
        if (active && !receivedStateEvent) setState(next);
      })
      .catch(() => undefined);
    return () => {
      active = false;
      unsubscribe();
    };
  }, [api]);

  if (!api || !state || !VISIBLE_STATUSES.has(state.status)) {
    return null;
  }

  const failed = state.status === 'error';
  const running = busy || state.status === 'downloading';
  const title = failed
    ? 'AccOps 更新失败'
    : state.status === 'downloaded'
      ? '更新已下载'
      : state.status === 'downloading'
        ? '正在下载更新'
        : '发现 AccOps 新版本';

  const act = async (operation: () => Promise<unknown>) => {
    setBusy(true);
    setActionError('');
    try {
      await operation();
    } catch (error: unknown) {
      setActionError(error instanceof Error ? error.message : '更新操作失败，请稍后重试。');
    } finally {
      setBusy(false);
    }
  };

  return (
    <section
      className={`update-banner${failed ? ' update-banner--failed' : ''}`}
      role="status"
      aria-live="polite"
      style={{
        background: failed ? token.colorErrorBg : token.colorInfoBg,
        borderColor: failed ? token.colorErrorBorder : token.colorInfoBorder,
      }}
    >
      {running ? (
        <LoadingOutlined
          spin
          className="update-banner__icon update-banner__icon--spinning"
          style={{ color: token.colorInfo }}
          aria-hidden="true"
        />
      ) : (
        <CloudDownloadOutlined
          className="update-banner__icon"
          style={{ color: failed ? token.colorError : token.colorInfo }}
          aria-hidden="true"
        />
      )}
      <div className="update-banner__body">
        <div className="update-banner__title">
          <strong>{title}</strong>
          <span className="update-banner__revisions">
            当前 <code>{state.currentVersion}</code>
            {state.availableVersion && (
              <>
                <span aria-hidden="true"> → </span>
                <code>{state.availableVersion}</code>
              </>
            )}
          </span>
        </div>
        <div
          className="update-banner__description"
          style={{ color: failed ? token.colorErrorText : token.colorTextSecondary }}
        >
          {actionError || state.message}
        </div>
        {state.status === 'downloading' && (
          <Progress
            percent={state.percent}
            size="small"
            showInfo
            aria-label="更新下载进度"
          />
        )}
      </div>
      <div className="update-banner__actions">
        {state.status === 'available' && (
          <Button
            type="primary"
            size="small"
            loading={running}
            icon={<CloudDownloadOutlined />}
            onClick={() => void act(() => api.download())}
          >
            下载更新
          </Button>
        )}
        {state.status === 'downloaded' && (
          <Button
            type="primary"
            size="small"
            loading={busy}
            icon={<ReloadOutlined />}
            onClick={() => void act(() => api.install())}
          >
            重启并安装
          </Button>
        )}
        {failed && (
          <Tooltip title="重新检查 GitHub Release">
            <Button
              size="small"
              loading={busy}
              icon={<ReloadOutlined />}
              onClick={() => void act(() => api.check())}
            >
              重试
            </Button>
          </Tooltip>
        )}
        {(failed || state.status === 'available') && state.releaseUrl && (
          <Button
            type="link"
            size="small"
            onClick={() => void act(() => api.openRelease())}
          >
            手动下载
          </Button>
        )}
      </div>
    </section>
  );
}

export default DesktopUpdateBanner;
