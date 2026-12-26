import { useEffect, useId, useRef, useState, type KeyboardEvent } from 'react';
import { Button, Modal } from 'antd';
import { ArrowRightOutlined, CheckOutlined, SearchOutlined } from '@ant-design/icons';
import { useLocation, useNavigate } from 'react-router-dom';
import { findPages } from '@/layouts/pages';
import './PageSwitcher.css';

function isEditing(target: EventTarget | null) {
  if (!(target instanceof HTMLElement)) return false;
  if (target instanceof HTMLInputElement) return !['radio', 'checkbox', 'button', 'submit'].includes(target.type);
  return target.isContentEditable || Boolean(target.closest('textarea, select, [role="textbox"], [role="combobox"]'));
}

export default function PageSwitcher() {
  const { pathname } = useLocation();
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [index, setIndex] = useState(0);
  const input = useRef<HTMLInputElement>(null);
  const listId = useId();
  const results = findPages(query);
  const active = results[index];
  const shortcut = /Mac|iPhone|iPad/.test(navigator.platform) ? '⌘ K' : 'Ctrl K';

  function show() {
    setQuery('');
    setIndex(0);
    setOpen(true);
  }

  useEffect(() => {
    function onShortcut(event: globalThis.KeyboardEvent) {
      if (event.defaultPrevented || event.isComposing || event.altKey || event.shiftKey
        || !(event.ctrlKey || event.metaKey) || event.key.toLowerCase() !== 'k') return;
      if (open) {
        event.preventDefault();
        input.current?.select();
        return;
      }
      // 表单、向导和模态窗口保持自己的键盘行为。
      if (isEditing(event.target) || Array.from(document.querySelectorAll(
        '[role="dialog"], [role="alertdialog"], .ant-tour, .ant-drawer-open',
      )).some((el) => el.getClientRects().length)) return;
      event.preventDefault();
      show();
    }
    window.addEventListener('keydown', onShortcut);
    return () => window.removeEventListener('keydown', onShortcut);
  }, [open]);

  function select(path: string) {
    setOpen(false);
    if (path !== pathname) navigate(path);
  }

  function handleKey(event: KeyboardEvent<HTMLInputElement>) {
    if (event.nativeEvent.isComposing || event.keyCode === 229) {
      event.stopPropagation();
      return;
    }
    if (!active) return;
    if (event.key === 'Enter') {
      event.preventDefault();
      select(active.path);
    } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      const next = (index + (event.key === 'ArrowDown' ? 1 : -1) + results.length) % results.length;
      setIndex(next);
      document.getElementById(listId + '-' + next)?.scrollIntoView({ block: 'nearest' });
    }
  }

  return (
    <>
      <Button type="text" className="switcher-trigger" aria-label="搜索页面"
        aria-haspopup="dialog" aria-expanded={open} aria-keyshortcuts="Control+k Meta+k"
        title={'搜索页面 (' + shortcut + ')'} onClick={show} icon={<SearchOutlined />}>
        <span className="switcher-hint">搜索页面</span><kbd>{shortcut}</kbd>
      </Button>
      <Modal open={open} className="page-switcher" width={500} footer={null} destroyOnHidden
        title={<span className="sr-only">快速切换页面</span>}
        afterOpenChange={(shown) => { if (shown) input.current?.focus(); }}
        onCancel={() => setOpen(false)}>
        <div className="switcher-field">
          <SearchOutlined aria-hidden="true" />
          <input autoFocus ref={input} value={query} placeholder="搜索页面、拼音或关键词"
            role="combobox" aria-label="搜索页面、拼音或关键词" aria-autocomplete="list"
            aria-expanded="true" aria-controls={listId} autoComplete="off" spellCheck={false}
            aria-activedescendant={active ? listId + '-' + index : undefined}
            onChange={(e) => {
              setQuery(e.target.value);
              setIndex(0);
              document.getElementById(listId)?.scrollTo(0, 0);
            }} onKeyDown={handleKey} />
        </div>
        <ul className="switcher-options" role="listbox" id={listId} aria-label="页面">
          {results.map(({ path, icon: Icon, title }, i) => (
            <li role="option" key={path} id={listId + '-' + i} aria-selected={i === index}
              aria-current={path === pathname ? 'page' : undefined}
              onPointerMove={(e) => { if (e.pointerType === 'mouse') setIndex(i); }}
              onMouseDown={(e) => e.preventDefault()} onClick={() => select(path)}>
              <Icon aria-hidden="true" /> {title}
              {path === pathname && <span className="switcher-current"><CheckOutlined /> 当前页</span>}
              {i === index && <ArrowRightOutlined aria-hidden="true" className="switcher-arrow" />}
            </li>
          ))}
        </ul>
        {!active && <p role="status" className="switcher-empty">未找到页面，试试其他关键词</p>}
        <div className="switcher-keys" aria-hidden="true">
          <kbd>↑</kbd><kbd>↓</kbd> 选择 <kbd>Enter</kbd> 前往 <kbd>Esc</kbd> 关闭
        </div>
      </Modal>
    </>
  );
}
