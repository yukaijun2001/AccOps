"""线程级可中断取消原语（零内部业务依赖，避免循环导入）。"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager

logger = logging.getLogger(__name__)


class CancelledError(Exception):
    """Raised when an automation operation is cancelled by the user."""


class CancellationToken:
    """Thread-safe cancellation token for aborting automation operations."""

    def __init__(self):
        self._cancelled = threading.Event()
        self._lock = threading.Lock()
        self._callbacks: list[Callable[[], None]] = []

    def cancel(self):
        with self._lock:
            self._cancelled.set()
            callbacks = list(self._callbacks)
            self._callbacks.clear()
        for callback in callbacks:
            try:
                callback()
            except Exception as exc:
                logger.debug("[cancel] callback error: %s", exc)

    def add_callback(self, callback: Callable[[], None]) -> Callable[[], None]:
        """注册取消回调（线程安全、幂等）；若令牌已取消则立即触发回调。"""
        trigger_now = False
        with self._lock:
            if self._cancelled.is_set():
                trigger_now = True
            elif callback not in self._callbacks:
                self._callbacks.append(callback)

        if trigger_now:
            try:
                callback()
            except Exception as exc:
                logger.debug("[cancel] immediate callback error: %s", exc)
            return lambda: None

        return lambda: self.remove_callback(callback)

    def remove_callback(self, callback: Callable[[], None]) -> None:
        with self._lock:
            try:
                self._callbacks.remove(callback)
            except ValueError:
                pass

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled.is_set()

    def check(self):
        """Raise CancelledError if cancelled."""
        if self._cancelled.is_set():
            raise CancelledError("操作已被用户取消")

    def sleep(self, seconds: float) -> None:
        """可被取消信号毫秒级唤醒的休眠。"""
        self.check()
        duration = float(seconds)
        if duration <= 0:
            return
        if self._cancelled.wait(duration):
            raise CancelledError("操作已被用户取消")
        self.check()


_active_cancel_local = threading.local()


def get_active_cancel_token() -> CancellationToken | None:
    """获取当前工作线程绑定的活跃取消令牌。"""
    return getattr(_active_cancel_local, "token", None)


@contextmanager
def bind_cancel_token(token: CancellationToken | None):
    """在当前线程作用域内绑定取消令牌，支持嵌套恢复。"""
    previous = getattr(_active_cancel_local, "token", None)
    _active_cancel_local.token = token
    try:
        yield token
    finally:
        _active_cancel_local.token = previous


def check_active_cancel(cancel_token: CancellationToken | None = None) -> None:
    """检查显式传入或当前线程绑定的取消令牌，已取消时抛出 CancelledError。"""
    token = cancel_token if cancel_token is not None else get_active_cancel_token()
    if token is not None:
        token.check()


def sleep_active_cancel(seconds: float, cancel_token: CancellationToken | None = None) -> None:
    """使用显式或当前线程绑定的取消令牌进行可即时中断的休眠。"""
    duration = float(seconds)
    token = cancel_token if cancel_token is not None else get_active_cancel_token()
    if token is None:
        if duration > 0:
            time.sleep(duration)
        return
    if hasattr(token, "sleep"):
        token.sleep(duration)
        return
    # 兼容仅实现 check()/is_cancelled 的测试替身令牌
    token.check()
    if duration <= 0:
        return
    deadline = time.monotonic() + duration
    while True:
        token.check()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.1, remaining))


def interrupt_page_on_cancel(page) -> None:
    """在独立守护线程中非阻塞打断 DrissionPage 页面加载（避免阻塞事件循环或锁死 CDP）。"""
    if page is None:
        return

    def _stop() -> None:
        try:
            if hasattr(page, "_ready_state"):
                try:
                    page._ready_state = "complete"
                except Exception:
                    pass
            run_cdp = getattr(page, "_run_cdp", None)
            if callable(run_cdp):
                try:
                    run_cdp("Page.stopLoading", _timeout=0)
                except TypeError:
                    run_cdp("Page.stopLoading")
                return
            stop_loading = getattr(page, "stop_loading", None)
            if callable(stop_loading):
                stop_loading()
        except Exception as exc:
            logger.debug("[cancel] interrupt page failed: %s", exc)

    threading.Thread(target=_stop, name="accops-cancel-page", daemon=True).start()


def register_page_cancel_hook(page, cancel_token: CancellationToken | None = None) -> Callable[[], None]:
    """将 DrissionPage 页面中断回调绑定到取消令牌，返回注销函数。"""
    token = cancel_token if cancel_token is not None else get_active_cancel_token()
    if page is None or token is None or not hasattr(token, "add_callback"):
        return lambda: None
    return token.add_callback(lambda: interrupt_page_on_cancel(page))


def register_httpx_client_cancel(
    client,
    cancel_token: CancellationToken | None = None,
) -> Callable[[], None]:
    """将 httpx.Client 关闭动作绑定到取消令牌，取消时立刻关闭底层连接打断阻塞请求。"""
    token = cancel_token if cancel_token is not None else get_active_cancel_token()
    if client is None or token is None or not hasattr(token, "add_callback"):
        return lambda: None

    def _close_async() -> None:
        def _close() -> None:
            try:
                client.close()
            except Exception as exc:
                logger.debug("[cancel] close httpx client failed: %s", exc)

        threading.Thread(target=_close, name="accops-cancel-http", daemon=True).start()

    return token.add_callback(_close_async)
