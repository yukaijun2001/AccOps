import {
  useLayoutEffect,
  useRef,
  type DragEvent,
  type RefObject,
} from 'react';
import { createPortal } from 'react-dom';
import { CheckCircleFilled, LoadingOutlined } from '@ant-design/icons';
import { shortRevision, type UpdateLockPhase } from './updateNotice';
import './UpdateLockOverlay.css';

export interface UpdateLockOverlayContentProps {
  status: UpdateLockPhase;
  branch: string;
  deployedSha: string;
  targetSha: string;
  overlayRef?: RefObject<HTMLDivElement | null>;
}

const COPY: Record<
  UpdateLockPhase,
  { title: string; description: string; phase: string; hint: string }
> = {
  queued: {
    title: '正在更新 AccOps',
    description: '强制更新请求已提交，页面已锁定并等待宿主机停止当前任务。',
    phase: '等待执行',
    hint: '为防止误操作，更新完成前无法使用页面其他功能。',
  },
  running: {
    title: '正在更新 AccOps',
    description: '页面已锁定，正在停止当前任务、同步 GitHub 最新源码并重建服务。',
    phase: '正在重建',
    hint: '请保持页面打开，更新完成后会自动刷新。',
  },
  completed: {
    title: '更新完成',
    description: '新版本已经部署完成，正在刷新页面以加载最新版本。',
    phase: '已完成',
    hint: '页面即将自动刷新，请稍候。',
  },
};

export function UpdateLockOverlayContent({
  status,
  branch,
  deployedSha,
  targetSha,
  overlayRef,
}: UpdateLockOverlayContentProps) {
  const copy = COPY[status];
  const completed = status === 'completed';
  const preventDrag = (event: DragEvent<HTMLDivElement>) => {
    event.preventDefault();
  };

  return (
    <div
      ref={overlayRef}
      className={`update-lock-overlay${completed ? ' update-lock-overlay--completed' : ''}`}
      role="dialog"
      aria-modal="true"
      aria-labelledby="update-lock-title"
      aria-describedby="update-lock-description"
      tabIndex={-1}
      onContextMenu={(event) => event.preventDefault()}
      onDragEnter={preventDrag}
      onDragOver={preventDrag}
      onDrop={preventDrag}
    >
      <section className="update-lock-card">
        <div className="update-lock-icon" aria-hidden="true">
          {completed
            ? <CheckCircleFilled />
            : <LoadingOutlined spin />}
        </div>
        <div className="update-lock-heading">
          <h2 id="update-lock-title">{copy.title}</h2>
          <span className="update-lock-phase">{copy.phase}</span>
        </div>
        <p id="update-lock-description" className="update-lock-description">
          {copy.description}
        </p>
        <div className="update-lock-versions">
          <span>当前部署</span>
          <code>{shortRevision(deployedSha) || '未知'}</code>
          <span aria-hidden="true">→</span>
          <span>目标版本</span>
          <code>{shortRevision(targetSha) || '同步中'}</code>
        </div>
        <div
          className="update-lock-progress"
          role="progressbar"
          aria-label="更新进度"
          aria-valuetext={copy.phase}
        >
          <span className="update-lock-progress__bar" />
        </div>
        <div className="update-lock-note">
          <span className="update-lock-note__dot" aria-hidden="true" />
          <span>{copy.hint}</span>
        </div>
        <div className="update-lock-meta">GitHub {branch}</div>
      </section>
    </div>
  );
}

export default function UpdateLockOverlay(props: UpdateLockOverlayContentProps) {
  const overlayRef = useRef<HTMLDivElement>(null);

  useLayoutEffect(() => {
    const root = document.getElementById('root');
    const previousFocus = document.activeElement instanceof HTMLElement
      ? document.activeElement
      : null;
    const previousOverflow = document.body.style.overflow;

    if (root) {
      root.setAttribute('inert', '');
      root.setAttribute('aria-busy', 'true');
    }
    document.body.style.overflow = 'hidden';
    overlayRef.current?.focus({ preventScroll: true });

    const stopKeyboardShortcut = (event: globalThis.KeyboardEvent) => {
      if (event.key === 'Tab') {
        event.preventDefault();
      }
      event.stopImmediatePropagation();
    };
    const keepFocusInOverlay = (event: globalThis.FocusEvent) => {
      if (
        overlayRef.current
        && event.target instanceof Node
        && !overlayRef.current.contains(event.target)
      ) {
        overlayRef.current?.focus({ preventScroll: true });
      }
    };

    window.addEventListener('keydown', stopKeyboardShortcut, true);
    window.addEventListener('keyup', stopKeyboardShortcut, true);
    window.addEventListener('keypress', stopKeyboardShortcut, true);
    document.addEventListener('focusin', keepFocusInOverlay, true);

    return () => {
      window.removeEventListener('keydown', stopKeyboardShortcut, true);
      window.removeEventListener('keyup', stopKeyboardShortcut, true);
      window.removeEventListener('keypress', stopKeyboardShortcut, true);
      document.removeEventListener('focusin', keepFocusInOverlay, true);
      if (root) {
        root.removeAttribute('inert');
        root.removeAttribute('aria-busy');
      }
      document.body.style.overflow = previousOverflow;
      if (previousFocus?.isConnected) {
        previousFocus.focus({ preventScroll: true });
      }
    };
  }, []);

  return createPortal(
    <UpdateLockOverlayContent {...props} overlayRef={overlayRef} />,
    document.body,
  );
}
