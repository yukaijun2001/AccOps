"""Google One 会员设置与家庭共享纯 HTTP RPC 封装 (httpx)。

协议来源：https://one.google.com/settings?expand=family&hl=en
  - query_family_sharing():  batchexecute RPC `GnhH7e` 查询管理员身份与 Share Google One with family 开关状态
  - set_family_sharing():    batchexecute RPC `F4mztc` 开启/关闭 Share Google One with family，随后再调 `GnhH7e` 确认生效
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from core.constants import (
    FAMILY_DEFAULT_REQID,
    FAMILY_HTTP_TIMEOUT,
    FAMILY_USER_AGENT,
    GOOGLE_ONE_BASE_URL,
    GOOGLE_ONE_BATCHEXECUTE_URL,
    GOOGLE_ONE_SETTINGS_URL,
    RPC_G1_QUERY_SETTINGS,
    RPC_G1_SET_FAMILY_SHARING,
    WIZ_TOKEN_G1_THYKHD,
)
from core.parsing import with_google_hl
from services.cancellation import (
    check_active_cancel,
    register_httpx_client_cancel,
    sleep_active_cancel,
)
from services.family_api import (
    RPCError,
    TokenError,
    _raise_for_google_access_error,
    extract_tokens,
    parse_response,
    parse_rpc_error,
)

logger = logging.getLogger(__name__)

_THYKHD_RE = re.compile(rf'"{WIZ_TOKEN_G1_THYKHD}":"([^"]+)"')
_DOM_SWITCH_RE = re.compile(
    r'jsname="RwD44b".{0,900}?role="switch"[^>]*?aria-checked="(true|false)"',
    re.S | re.I,
)
_DOM_SWITCH_ALT_RE = re.compile(
    r'role="switch"[^>]*?(?:aria-label="Share Google One with family"|jslog="70969;[^"]*")[^>]*?aria-checked="(true|false)"',
    re.S | re.I,
)


def _decode_json_string_literal(raw: str) -> str:
    """还原 WIZ_global_data 中类似 \\u003d 的 JSON 转义字符。"""
    if not raw:
        return ""
    try:
        return str(json.loads(f'"{raw}"'))
    except Exception:
        return raw.replace("\\u003d", "=").replace("\\u0026", "&")


def extract_google_one_tokens(html: str) -> dict[str, str]:
    """提取 one.google.com/settings 页面上的 WIZ token 与 thykhd 审计令牌。"""
    tokens = extract_tokens(html)
    m = _THYKHD_RE.search(html or "")
    if m:
        tokens["thykhd"] = _decode_json_string_literal(m.group(1))
    return tokens


def parse_dom_family_sharing_state(html: str) -> bool | None:
    """从 SSR HTML 中读取 Share Google One with family 开关初始状态（仅作辅助信息）。"""
    if not html:
        return None
    m = _DOM_SWITCH_RE.search(html) or _DOM_SWITCH_ALT_RE.search(html)
    if not m:
        return None
    return m.group(1).lower() == "true"


def parse_gnhh7e_family_sharing(parsed: Any) -> dict[str, Any]:
    """解析 GnhH7e 返回的 Google One 设置结构。

    核心字段（对应 Google One SubscriptionsManagementUi `l7m` proto）：
      - parsed[1] -> Google One 家庭共享 section
      - family_section[0] -> is_family_manager；缺失时是 None，不能当成 False
      - family_section[4] -> [sharing_enabled, availability_code (int, 2 表示可开关)]

    GnhH7e 返回的是 Google One 订阅视角的数据。账号没有可共享订阅时，
    家庭共享 section 可能仍是列表，但管理员字段为 None；真实的 Google 家庭组
    是否存在以及当前账号是否管理员，应使用 FamilyAPI.query_members() 的 V2esPe
    结果核验，不能从 None 推导成“不是管理员”。
    """
    result: dict[str, Any] = {
        "is_family_manager": None,
        "sharing_enabled": False,
        "sharing_available": False,
        "availability_code": None,
        "has_family_section": False,
    }
    if not isinstance(parsed, list) or len(parsed) < 2:
        return result

    family_section = parsed[1]
    if not isinstance(family_section, list):
        return result

    if len(family_section) > 0:
        manager_state = family_section[0]
        if isinstance(manager_state, bool):
            result["is_family_manager"] = manager_state
            result["has_family_section"] = True

    if len(family_section) > 4 and isinstance(family_section[4], list):
        sharing_entry = family_section[4]
        if len(sharing_entry) > 0 and isinstance(sharing_entry[0], bool):
            result["sharing_enabled"] = sharing_entry[0]
        if len(sharing_entry) > 1 and isinstance(sharing_entry[1], int):
            result["availability_code"] = sharing_entry[1]
            result["sharing_available"] = sharing_entry[1] == 2

    return result


class GoogleOneAPI:
    """Google One 设置页纯 HTTP API（复用账号 Cookies）。"""

    def __init__(self, cookies: dict[str, str]):
        check_active_cancel()
        self.client = httpx.Client(
            cookies=cookies,
            headers={
                "User-Agent": FAMILY_USER_AGENT,
                "Accept-Language": "en-US,en;q=0.9",
            },
            follow_redirects=True,
            timeout=FAMILY_HTTP_TIMEOUT,
        )
        self._unregister_cancel = register_httpx_client_cancel(self.client)
        self._tokens: dict[str, str] = {}
        self._dom_sharing_enabled: bool | None = None
        try:
            self.refresh_tokens()
        except BaseException:
            self.close()
            raise

    def refresh_tokens(self) -> None:
        """访问 https://one.google.com/settings?expand=family&hl=en 提取 WIZ tokens 与 thykhd。"""
        check_active_cancel()
        url = with_google_hl(f"{GOOGLE_ONE_SETTINGS_URL}?expand=family")
        try:
            resp = self.client.get(url)
        except Exception:
            check_active_cancel()
            raise
        resp.raise_for_status()
        _raise_for_google_access_error(resp)
        self._tokens = extract_google_one_tokens(resp.text)
        self._dom_sharing_enabled = parse_dom_family_sharing_state(resp.text)
        if "at" not in self._tokens or "f.sid" not in self._tokens or "bl" not in self._tokens:
            raise TokenError("无法从 one.google.com/settings 提取认证令牌，请重新登录账号")
        logger.debug(
            "[google-one] tokens refreshed (has_thykhd=%s, dom_sharing=%s)",
            bool(self._tokens.get("thykhd")),
            self._dom_sharing_enabled,
        )

    def _rpc(self, rpc_id: str, payload: str, *, seq: str = "generic") -> dict[str, Any]:
        params = {
            "rpcids": rpc_id,
            "source-path": "/settings",
            "f.sid": self._tokens["f.sid"],
            "bl": self._tokens["bl"],
            "hl": "en",
            "_reqid": FAMILY_DEFAULT_REQID,
            "rt": "c",
        }
        url = f"{GOOGLE_ONE_BATCHEXECUTE_URL}?{urlencode(params)}"
        body = urlencode({
            "f.req": json.dumps([[[rpc_id, payload, None, seq]]]),
            "at": self._tokens["at"],
        })

        check_active_cancel()
        try:
            resp = self.client.post(
                url,
                content=body,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                    "X-Same-Domain": "1",
                    "Origin": GOOGLE_ONE_BASE_URL,
                    "Referer": f"{GOOGLE_ONE_SETTINGS_URL}?expand=family&hl=en",
                },
            )
        except Exception:
            check_active_cancel()
            raise
        _raise_for_google_access_error(resp)
        if resp.status_code != 200:
            raise RPCError(rpc_id, resp.status_code, resp.text[:200])

        parsed = parse_response(resp.text, rpc_id)
        rpc_error = parse_rpc_error(resp.text, rpc_id)
        logger.info(
            "[google-one:%s] HTTP %d, raw_len=%d, rpc_error=%s",
            rpc_id,
            resp.status_code,
            len(resp.text),
            rpc_error.get("code") if rpc_error else None,
        )
        return {
            "status_code": resp.status_code,
            "raw": resp.text,
            "parsed": parsed,
            "rpc_error": rpc_error,
        }

    def query_family_sharing(self) -> dict[str, Any]:
        """通过 GnhH7e 查询当前账号的 Google One 家庭共享设置。"""
        res = self._rpc(RPC_G1_QUERY_SETTINGS, "[]")
        if res["rpc_error"]:
            code = res["rpc_error"].get("code")
            raise RPCError(RPC_G1_QUERY_SETTINGS, res["status_code"], f"rpc_error={code}")
        info = parse_gnhh7e_family_sharing(res["parsed"])
        info["dom_sharing_enabled"] = self._dom_sharing_enabled
        return info

    def set_family_sharing(self, enabled: bool = True) -> dict[str, Any]:
        """通过 F4mztc 开启/关闭 Share Google One with family，并复查 GnhH7e 确认生效。"""
        thykhd = self._tokens.get("thykhd", "")
        if not thykhd:
            raise TokenError("未从 Google One 设置页获取到安全令牌 (thykhd)")

        payload = json.dumps(
            [bool(enabled), [[None, 1]], [None, [thykhd], 1]],
            separators=(",", ":"),
        )
        res = self._rpc(RPC_G1_SET_FAMILY_SHARING, payload)
        if res["rpc_error"]:
            code = res["rpc_error"].get("code")
            raise RPCError(RPC_G1_SET_FAMILY_SHARING, res["status_code"], f"rpc_error={code}")

        # Google One 的设置变更存在短暂最终一致性延迟，立即查 GnhH7e
        # 可能仍返回旧值。只轮询读取状态，不重复提交 F4mztc。
        deadline = time.monotonic() + 10.0
        while True:
            check_active_cancel()
            verified = self.query_family_sharing()
            verified["success"] = verified["sharing_enabled"] is bool(enabled)
            if verified["success"] or time.monotonic() >= deadline:
                return verified
            sleep_active_cancel(0.8)

    def close(self) -> None:
        unreg = getattr(self, "_unregister_cancel", None)
        if callable(unreg):
            self._unregister_cancel = None
            unreg()
        self.client.close()

    def __enter__(self) -> GoogleOneAPI:
        return self

    def __exit__(self, *args) -> None:
        self.close()


__all__ = [
    "GoogleOneAPI",
    "RPCError",
    "TokenError",
    "extract_google_one_tokens",
    "parse_dom_family_sharing_state",
    "parse_gnhh7e_family_sharing",
]
