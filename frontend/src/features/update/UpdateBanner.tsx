import { useCallback, useEffect, useRef, useState } from 'react';
import { App as AntApp, Button, Tooltip, theme } from 'antd';
import {
  CloudDownloadOutlined,
  CloseOutlined,
  CopyOutlined,
} from '@ant-design/icons';
import { getUpdateStatus, type UpdateStatus } from '@/api/update';
import {
  formatUpdateCheckTime,
  shouldShowUpdate,
  shortRevision,
  UPDATE_DISMISS_STORAGE_KEY,
  UPDATE_POLL_INTERVAL_MS,
  UPDATE_SAFE_COMMAND,
} from './updateNotice';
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
  const [dismissedSha, setDismissedSha] = useState(readDismissedRevision);
  const aliveRef = useRef(true);
  const lastRefreshAtRef = useRef(0);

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

  if (!shouldShowUpdate(status, dismissedSha) || !status) {
    return null;
  }

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(UPDATE_SAFE_COMMAND);
      message.success('已复制安全更新命令');
    } catch {
      message.error(`复制失败，请手动输入：${UPDATE_SAFE_COMMAND}`);
    }
  };

  const handleDismiss = () => {
    try {
      window.localStorage.setItem(UPDATE_DISMISS_STORAGE_KEY, status.latest_sha);
    } catch {
      // 本地存储不可用时仍允许本次隐藏。
    }
    setDismissedSha(status.latest_sha);
  };

  const checkedAt = formatUpdateCheckTime(status.checked_at);

  return (
    <section
      className="update-banner"
      role="status"
      aria-live="polite"
      style={{
        background: token.colorInfoBg,
        borderColor: token.colorInfoBorder,
      }}
    >
      <CloudDownloadOutlined
        className="update-banner__icon"
        style={{ color: token.colorInfo }}
        aria-hidden="true"
      />
      <div className="update-banner__body">
        <div className="update-banner__title">
          <strong>发现 AccOps 新版本</strong>
          <span className="update-banner__revisions">
            当前部署 <code>{shortRevision(status.deployed_sha)}</code>
            <span aria-hidden="true"> → </span>
            GitHub {status.branch} <code>{shortRevision(status.latest_sha)}</code>
          </span>
        </div>
        <div
          className="update-banner__description"
          style={{ color: token.colorTextSecondary }}
        >
          不会自动更新。在项目目录运行安全更新命令，人工确认后只重建容器，保留数据库、账号和浏览器数据。
        </div>
        <div className="update-banner__command">
          <span>安全更新命令</span>
          <code
            className="update-banner__code"
            style={{
              color: token.colorText,
              background: token.colorFillTertiary,
              borderColor: token.colorBorderSecondary,
            }}
          >
            {UPDATE_SAFE_COMMAND}
          </code>
          {checkedAt && (
            <span style={{ color: token.colorTextTertiary }}>
              最近检查 {checkedAt}
            </span>
          )}
        </div>
      </div>
      <div className="update-banner__actions">
        <Button
          type="primary"
          size="small"
          icon={<CopyOutlined />}
          onClick={() => void handleCopy()}
        >
          复制更新命令
        </Button>
        <Tooltip title="同一版本不再提示；GitHub 出现新提交后会再次显示">
          <Button
            type="text"
            size="small"
            icon={<CloseOutlined />}
            onClick={handleDismiss}
          >
            本次忽略
          </Button>
        </Tooltip>
      </div>
    </section>
  );
};

export default UpdateBanner;
