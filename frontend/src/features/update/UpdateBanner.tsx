import { useCallback, useEffect, useRef, useState } from 'react';
import { App as AntApp, Button, Tooltip, theme } from 'antd';
import {
  CloudDownloadOutlined,
  CloseOutlined,
  LoadingOutlined,
} from '@ant-design/icons';
import {
  getUpdateOperation,
  getUpdateStatus,
  startUpdate,
  type UpdateOperation,
  type UpdateStatus,
} from '@/api/update';
import {
  formatUpdateCheckTime,
  getUpdateLockPhase,
  isUpdateOperationActive,
  isUpdateOperationFailed,
  shouldShowUpdate,
  shortRevision,
  UPDATE_DISMISS_STORAGE_KEY,
  UPDATE_POLL_INTERVAL_MS,
} from './updateNotice';
import { getErrorMessage } from '@/utils/http';
import UpdateLockOverlay from './UpdateLockOverlay';
import './UpdateBanner.css';

function readDismissedRevision(): string {
  try {
    return window.localStorage.getItem(UPDATE_DISMISS_STORAGE_KEY) ?? '';
  } catch {
    return '';
  }
}

const UpdateBanner: React.FC = () => {
  const { token } = theme.useToken();
  const { message } = AntApp.useApp();
  const [status, setStatus] = useState<UpdateStatus | null>(null);
  const [operation, setOperation] = useState<UpdateOperation | null>(null);
  const [startingUpdate, setStartingUpdate] = useState(false);
  const [dismissedSha, setDismissedSha] = useState(readDismissedRevision);
  const aliveRef = useRef(true);
  const lastRefreshAtRef = useRef(0);
  const startingUpdateRef = useRef(false);

  const refresh = useCallback(async (force: boolean) => {
    const now = Date.now();
    if (!force && now - lastRefreshAtRef.current < 30_000) {
      return;
    }
    lastRefreshAtRef.current = now;
    try {
      const response = await getUpdateStatus();
      if (aliveRef.current) {
        setStatus(response.data);
      }
    } catch {
      // 更新检查失败不能干扰账号、浏览器等主功能。
    }
  }, []);

  useEffect(() => {
    aliveRef.current = true;
    const initialTimer = window.setTimeout(() => {
      void refresh(true);
    }, 0);

    const resumeOperation = async () => {
      try {
        const response = await getUpdateOperation();
        if (aliveRef.current && isUpdateOperationActive(response.data)) {
          setOperation(response.data);
        }
      } catch {
        // 页面刷新恰好遇到容器重启时，操作进度稍后仍可继续恢复。
      }
    };
    void resumeOperation();

    const timer = window.setInterval(() => {
      if (!document.hidden) {
        void refresh(true);
      }
    }, UPDATE_POLL_INTERVAL_MS);
    const refreshWhenVisible = () => {
      if (!document.hidden) {
        void refresh(false);
      }
    };

    window.addEventListener('focus', refreshWhenVisible);
    document.addEventListener('visibilitychange', refreshWhenVisible);
    return () => {
      aliveRef.current = false;
      window.clearTimeout(initialTimer);
      window.clearInterval(timer);
      window.removeEventListener('focus', refreshWhenVisible);
      document.removeEventListener('visibilitychange', refreshWhenVisible);
    };
  }, [refresh]);

  const operationRequestId = operation?.request_id ?? '';

  useEffect(() => {
    if (!operationRequestId) {
      return;
    }

    let stopped = false;
    let pollTimer: number | undefined;
    let reloadTimer: number | undefined;

    const poll = async () => {
      try {
        const response = await getUpdateOperation(operationRequestId);
        if (stopped) {
          return;
        }
        const next = response.data;
        if (next.status !== 'idle') {
          setOperation(next);
        }
        if (next.status === 'completed') {
          reloadTimer = window.setTimeout(() => {
            window.location.reload();
          }, 800);
          return;
        }
        if (next.status === 'failed') {
          return;
        }
      } catch {
        // 重建期间后端会短暂不可达，继续轮询以等待新容器恢复。
      }
      if (!stopped) {
        pollTimer = window.setTimeout(() => {
          void poll();
        }, 1200);
      }
    };

    pollTimer = window.setTimeout(() => {
      void poll();
    }, 500);
    return () => {
      stopped = true;
      if (pollTimer !== undefined) {
        window.clearTimeout(pollTimer);
      }
      if (reloadTimer !== undefined) {
        window.clearTimeout(reloadTimer);
      }
    };
  }, [operationRequestId]);

  const operationActive = isUpdateOperationActive(operation);
  const operationFailed = isUpdateOperationFailed(operation);
  const lockPhase = getUpdateLockPhase(operation);
  const pageLocked = lockPhase !== null;
  if (
    !pageLocked
    && !operationFailed
    && !shouldShowUpdate(status, dismissedSha)
  ) {
    return null;
  }

  const handleStartUpdate = async () => {
    if (startingUpdateRef.current || pageLocked) {
      return;
    }
    startingUpdateRef.current = true;
    setStartingUpdate(true);
    try {
      const response = await startUpdate();
      setOperation(response.data);
      if (isUpdateOperationActive(response.data)) {
        message.info('已提交强制更新，正在停止当前任务');
      }
    } catch (error: unknown) {
      try {
        const current = await getUpdateOperation();
        if (isUpdateOperationActive(current.data)) {
          setOperation(current.data);
          message.info('更新请求已提交，页面已锁定');
          return;
        }
      } catch {
        // 无法读取状态时按启动失败处理，避免误锁页面。
      }
      message.error(getErrorMessage(error, '启动更新失败'));
      void refresh(true);
    } finally {
      startingUpdateRef.current = false;
      setStartingUpdate(false);
    }
  };

  const handleDismiss = () => {
    if (pageLocked) {
      return;
    }
    const latestSha = status?.latest_sha || operation?.target_sha || '';
    try {
      window.localStorage.setItem(UPDATE_DISMISS_STORAGE_KEY, latestSha);
    } catch {
      // 本地存储不可用时仍允许本次隐藏。
    }
    setDismissedSha(latestSha);
    if (operationFailed) {
      setOperation(null);
    }
  };

  const deployedSha = status?.deployed_sha || operation?.deployed_sha || '';
  const latestSha = status?.latest_sha || operation?.target_sha || '';
  const branch = status?.branch || 'main';
  const checkedAt = formatUpdateCheckTime(status?.checked_at || '');
  const failedMessage = operation?.message || '请稍后重试';
  const description = operationFailed
    ? `更新失败：${failedMessage}`
    : operationActive
      ? (operation?.status === 'queued'
          ? '强制更新请求已提交，正在等待宿主机停止当前任务…'
          : '正在停止当前任务并重建服务，请保持此页面打开；完成后会自动刷新。')
      : '强制更新会立即停止当前任务、同步 GitHub 最新源码并重建容器，保留数据库、账号和浏览器数据。';

  return (
    <>
      <section
        className={`update-banner${operationFailed ? ' update-banner--failed' : ''}`}
        role="status"
        aria-live="polite"
        style={{
          background: operationFailed ? token.colorErrorBg : token.colorInfoBg,
          borderColor: operationFailed ? token.colorErrorBorder : token.colorInfoBorder,
        }}
      >
        {operationActive ? (
          <LoadingOutlined
            spin
            className="update-banner__icon update-banner__icon--spinning"
            style={{ color: token.colorInfo }}
            aria-hidden="true"
          />
        ) : (
          <CloudDownloadOutlined
            className="update-banner__icon"
            style={{ color: operationFailed ? token.colorError : token.colorInfo }}
            aria-hidden="true"
          />
        )}
        <div className="update-banner__body">
          <div className="update-banner__title">
            <strong>{operationActive ? '正在更新 AccOps' : operationFailed ? 'AccOps 更新失败' : '发现 AccOps 新版本'}</strong>
            <span className="update-banner__revisions">
              当前部署 <code>{shortRevision(deployedSha)}</code>
              <span aria-hidden="true"> → </span>
              GitHub {branch} <code>{shortRevision(latestSha)}</code>
            </span>
          </div>
          <div
            className="update-banner__description"
            style={{ color: operationFailed ? token.colorErrorText : token.colorTextSecondary }}
          >
            {description}
          </div>
          {checkedAt && !operationActive && !operationFailed && (
            <div className="update-banner__command" style={{ color: token.colorTextTertiary }}>
              最近检查 {checkedAt}
            </div>
          )}
        </div>
        <div className="update-banner__actions">
          <Button
            className="update-banner__start"
            aria-busy={startingUpdate || operationActive}
            type="primary"
            size="small"
            danger={operationFailed}
            loading={startingUpdate || operationActive}
            disabled={startingUpdate || pageLocked}
            icon={!operationActive ? <CloudDownloadOutlined /> : undefined}
            onClick={() => void handleStartUpdate()}
          >
            {startingUpdate
              ? '正在提交…'
              : operationActive
                ? '正在更新…'
                : operationFailed
                  ? '重试强制更新'
                  : '强制更新'}
          </Button>
          <Tooltip
            title={operationActive
              ? '更新进行中，完成后页面会自动刷新'
              : '同一版本不再提示；GitHub 出现新提交后会再次显示'}
          >
            <Button
              type="text"
              size="small"
              icon={<CloseOutlined />}
              onClick={handleDismiss}
              disabled={startingUpdate || pageLocked}
            >
              本次忽略
            </Button>
          </Tooltip>
        </div>
      </section>
      {lockPhase && operation && (
        <UpdateLockOverlay
          status={lockPhase}
          branch={branch}
          deployedSha={deployedSha}
          targetSha={latestSha}
        />
      )}
    </>
  );
};

export default UpdateBanner;
