"""Google Family Group batchexecute RPC 封装 (纯 httpx)

架构: 浏览器登录 → 提取 Cookies → httpx 纯 HTTP 操作

纯 HTTP 操作 (无需浏览器):
  - query_status()      查询家庭组状态     DmVhMc
  - query_members()     查询成员列表       V2esPe
  - create_family()     创建家庭组         nKULBd → Wffnob → c5gch
  - send_invite()       发送邀请           B3vhdd → xN05r
  - accept_invite()     接受邀请           SZ903d

需要 rapt token 的操作 (浏览器做密码重验证, RPC 本身仍是纯 HTTP):
  - remove_member()     移除成员           Csu7b
  - leave_family()      退出家庭组         Csu7b + "me"
  - delete_family()     删除家庭组         hQih3e
"""

import json
import logging
import re
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from core.constants import (
    FAMILY_BASE_URL as BASE_URL,
)
from core.constants import (
    FAMILY_BATCHEXECUTE_URL as BATCHEXECUTE_URL,
)
from core.constants import (
    FAMILY_DEFAULT_REQID,
    FAMILY_HTTP_TIMEOUT,
    FAMILY_USER_AGENT,
    RPC_ACCEPT_INVITE,
    RPC_CANCEL_INVITE,
    RPC_CREATE_STEP1,
    RPC_CREATE_STEP2,
    RPC_CREATE_STEP3,
    RPC_DELETE_FAMILY,
    RPC_INVITE_INIT,
    RPC_INVITE_SEND,
    RPC_QUERY_MEMBERS,
    RPC_QUERY_STATUS,
    RPC_REMOVE_MEMBER,
    WIZ_TOKEN_AT,
    WIZ_TOKEN_BL,
    WIZ_TOKEN_FSID,
)
from core.constants import (
    FAMILY_ROLE_ADMIN as ROLE_ADMIN,
)
from core.parsing import normalize_email, with_google_hl
from services.cancellation import (
    CancelledError,
    check_active_cancel,
    register_httpx_client_cancel,
    sleep_active_cancel,
)

logger = logging.getLogger(__name__)


class TokenError(Exception):
    """页面 token 提取失败"""


class RPCError(Exception):
    """batchexecute RPC 调用失败"""

    def __init__(self, rpc_id: str, status_code: int, detail: str = ""):
        self.rpc_id = rpc_id
        self.status_code = status_code
        super().__init__(f"[{rpc_id}] HTTP {status_code}" + (f": {detail}" if detail else ""))


class NoInvitationError(Exception):
    """没有待接受的邀请"""


class FamilyJoinError(Exception):
    """Google 家庭组加入页面返回错误"""


class FamilyRegionMismatchError(FamilyJoinError):
    """主号与子号不在同一个国家/地区"""


def _is_google_auth_redirect(response: httpx.Response) -> bool:
    """判断 Google 是否把请求重定向到了登录/会话失效页面。

    httpx.Client 开启了 follow_redirects，因此需要同时检查最终 URL 与重定向链，
    避免把跳到 accounts.google.com 或 support.google.com 帮助页的 200 响应当成正常页面。
    """
    urls = [str(getattr(response, "url", "")).lower()]
    for hist in getattr(response, "history", None) or ():
        urls.append(str(getattr(hist, "url", "")).lower())
    return any(
        (
            "accounts.google.com" in url
            or "sessionexpired" in url
            or "/signin" in url
            or "servicelogin" in url
        )
        for url in urls
    )


def _is_family_join_error(response: httpx.Response) -> bool:
    """判断 Google 是否把加入邀请跳转到了错误页。"""
    url = str(getattr(response, "url", "")).lower()
    return "/family/join/error" in url


def _is_family_region_mismatch(response: httpx.Response) -> bool:
    """判断加入错误是否由主号、子号所在国家/地区不一致导致。"""
    if not _is_family_join_error(response):
        return False

    text = re.sub(r"\s+", " ", str(getattr(response, "text", "")).casefold())
    return any(
        marker in text
        for marker in (
            "not in the same country",
            "same country as the person who invited you",
            "different country",
            "不同国家",
            "同一国家",
            "同じ国",
            "異なる国",
            "같은 국가",
            "다른 국가",
            "cùng quốc gia",
            "quốc gia khác",
        )
    )


def _raise_for_google_access_error(response: httpx.Response) -> None:
    """把 Google 重定向页面转换为可区分的业务异常。"""
    if _is_google_auth_redirect(response):
        raise TokenError("Google 登录状态已失效，请先重新登录该账号")
    if _is_family_region_mismatch(response):
        raise FamilyRegionMismatchError(
            "Google 拒绝加入家庭组：主号和子号不在同一个国家/地区"
        )
    if _is_family_join_error(response):
        raise FamilyJoinError("Google 拒绝加入家庭组，请在浏览器中查看具体原因")


# ── 工具函数 ──────────────────────────────────────────────

def parse_response(text: str, rpc_id: str) -> Any:
    """解析 batchexecute 响应, 提取 RPC 返回的 JSON 数据"""
    clean = text[4:] if text.startswith(")]}'") else text
    for line in clean.split("\n"):
        line = line.strip()
        if not line or line.isdigit():
            continue
        if rpc_id not in line:
            continue
        try:
            outer = json.loads(line)
            for item in outer:
                if isinstance(item, list) and len(item) > 2 and item[1] == rpc_id:
                    inner = item[2]
                    return json.loads(inner) if isinstance(inner, str) else inner
        except (json.JSONDecodeError, IndexError, TypeError):
            continue
    return None


def _collect_error_strings(value: Any, limit: int = 6) -> list[str]:
    """递归提取 batchexecute 错误结构中的可读文本/原因码片段。"""
    found: list[str] = []

    def _walk(node: Any) -> None:
        if len(found) >= limit:
            return
        if isinstance(node, str):
            text = node.strip()
            if text and not text.startswith("type.googleapis.com/"):
                found.append(text[:120])
        elif isinstance(node, list):
            for elem in node:
                _walk(elem)
        elif isinstance(node, dict):
            for elem in node.values():
                _walk(elem)

    _walk(value)
    return found


def parse_rpc_error(text: str, rpc_id: str) -> dict[str, Any] | None:
    """解析 batchexecute 响应中的 RPC 错误帧（wrb.fr 错误数组或 er 帧）。"""
    clean = text[4:] if text.startswith(")]}'") else text
    er_fallback: dict[str, Any] | None = None
    for line in clean.split("\n"):
        line = line.strip()
        if not line or line.isdigit():
            continue
        try:
            outer = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(outer, list):
            continue
        for item in outer:
            if not isinstance(item, list) or not item:
                continue
            if item[0] == "wrb.fr" and len(item) > 5 and item[1] == rpc_id:
                err_block = item[5]
                if isinstance(err_block, list) and err_block:
                    code = err_block[0] if isinstance(err_block[0], int) else None
                    return {
                        "kind": "wrb.fr",
                        "code": code,
                        "details": _collect_error_strings(err_block[1:]),
                        "raw": err_block,
                    }
            elif item[0] == "er" and er_fallback is None:
                code = item[5] if len(item) > 5 and isinstance(item[5], int) else None
                er_fallback = {
                    "kind": "er",
                    "code": code,
                    "details": _collect_error_strings(item[6:] if len(item) > 6 else []),
                    "raw": item,
                }
    return er_fallback


def _describe_rpc_error(rpc_error: dict[str, Any] | None, *, operation: str = "invite") -> str:
    """把 Google batchexecute RPC 错误转为可读的中文失败原因。"""
    if not rpc_error:
        return "Google RPC 调用失败"

    kind = rpc_error.get("kind")
    code = rpc_error.get("code")
    details = [str(d) for d in (rpc_error.get("details") or []) if d]
    detail_suffix = f" ({'; '.join(details[:2])})" if details else ""

    if kind == "er":
        if code in (401, 403):
            return f"Google 认证或 XSRF 校验失败 (er/{code})，请重新登录账号后再试"
        if code == 400:
            return f"Google 返回请求参数或会话错误 (er/400){detail_suffix}"
        return f"Google RPC 错误 (er/{code}){detail_suffix}"

    if code == 3:
        return f"目标邮箱格式无效或参数被 Google 拒绝 (gRPC 3){detail_suffix}"
    if code == 5:
        if operation == "invite":
            return f"当前账号尚未在 Google 创建家庭组或家庭组不存在 (gRPC 5){detail_suffix}"
        return f"Google 家庭组资源不存在 (gRPC 5){detail_suffix}"
    if code == 6:
        return f"该邮箱已被邀请或已在家庭组中 (gRPC 6){detail_suffix}"
    if code == 7:
        return f"当前账号无权执行该家庭组操作或登录态受限 (gRPC 7){detail_suffix}"
    if code == 8:
        return f"家庭组名额已满或达到 Google 邀请配额限制 (gRPC 8){detail_suffix}"
    if code == 9:
        if operation == "create":
            return (
                "当前账号不满足 Google 创建家庭组条件"
                f"（可能已有家庭组、处于 12 个月冷却期或账号/地区受限，gRPC 9）{detail_suffix}"
            )
        return (
            "Google 拒绝发送邀请（对方可能已在其他家庭组、处于 12 个月换组冷却期、"
            f"国家/地区或账号资格受限，gRPC 9）{detail_suffix}"
        )
    if code == 16:
        return "Google 登录状态已失效，请先重新登录该账号"
    return f"Google RPC 返回错误码 {code}{detail_suffix}"


def _extract_invitation_id(parsed: Any) -> str | None:
    """从 xN05r 解析结果中提取 invitation_id。"""
    if isinstance(parsed, list) and len(parsed) > 1:
        try:
            val = parsed[1][0][0]
            if val is not None and str(val).strip():
                return str(val).strip()
        except (IndexError, TypeError):
            return None
    return None


def _extract_create_family_token(parsed: Any, raw: str = "") -> str | None:
    """从 Wffnob 响应中提取创建家庭组确认 token（兼容 AP/AH 等任意前缀）。

    实测 Wffnob 返回结构为 [null, "", "", "<token>"]，token 前缀不固定（如 AP... / AH0NOv...）。
    优先从已解析 JSON 中提取，必要时再回退到 raw 正则匹配。
    """
    token_re = re.compile(r"^[A-Za-z0-9+/=_-]{20,}$")

    def _is_token_candidate(val: Any) -> bool:
        if not isinstance(val, str):
            return False
        text = val.strip()
        if not text or text.startswith(("http://", "https://", "//")):
            return False
        return bool(token_re.match(text))

    if isinstance(parsed, list):
        if len(parsed) > 3 and _is_token_candidate(parsed[3]):
            return parsed[3].strip()
        pending: list[Any] = list(parsed)
        while pending:
            node = pending.pop(0)
            if _is_token_candidate(node):
                return node.strip()
            if isinstance(node, list):
                pending.extend(node)

    if raw:
        normalized = raw.replace('\\"', '"').replace("\\\\", "\\")
        m = re.search(r'"(A[A-Za-z0-9+/=_-]{20,})"', normalized)
        if m:
            return m.group(1)
        m = re.search(r"AP[A-Za-z0-9+/=_-]{20,}", normalized)
        if m:
            return m.group(0)
    return None


def extract_tokens(html: str) -> dict[str, str]:
    """从页面 HTML 的 WIZ_global_data 中提取认证 token"""
    tokens: dict[str, str] = {}
    for key, pattern in {
        "at": rf'"{WIZ_TOKEN_AT}":"([^"]+)"',
        "f.sid": rf'"{WIZ_TOKEN_FSID}":"([^"]+)"',
        "bl": rf'"{WIZ_TOKEN_BL}":"([^"]+)"',
    }.items():
        m = re.search(pattern, html)
        if m:
            tokens[key] = m.group(1)
    return tokens


# ── 核心 API 类 ───────────────────────────────────────────


class FamilyAPI:
    """Google Family Group 纯 HTTP API

    Usage:
        with FamilyAPI(cookies) as api:
            status = api.query_status()
            members = api.query_members()
            api.create_family()
            api.send_invite("someone@gmail.com")
    """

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
        try:
            self.refresh_tokens()
        except BaseException:
            self.close()
            raise

    # ── 内部方法 ──

    def refresh_tokens(self, source_path: str = "/family/details") -> None:
        """访问页面并提取 WIZ_global_data token (at, f.sid, bl)"""
        check_active_cancel()
        try:
            resp = self.client.get(with_google_hl(f"{BASE_URL}{source_path}"))
        except Exception:
            check_active_cancel()
            raise
        resp.raise_for_status()
        _raise_for_google_access_error(resp)
        self._tokens = extract_tokens(resp.text)
        if "at" not in self._tokens:
            raise TokenError(f"无法从 {source_path} 提取 XSRF token")
        logger.debug("tokens refreshed from %s", source_path)

    def _rpc(
        self,
        rpc_id: str,
        payload: str,
        source_path: str = "/family/details",
        rapt: str | None = None,
        seq: str = "generic",
    ) -> dict[str, Any]:
        """发送 batchexecute RPC 请求"""
        params: dict[str, str] = {
            "rpcids": rpc_id,
            "source-path": source_path,
            "f.sid": self._tokens["f.sid"],
            "bl": self._tokens["bl"],
            "hl": "en",
            "soc-app": "1",
            "soc-platform": "1",
            "soc-device": "1",
            "_reqid": FAMILY_DEFAULT_REQID,
            "rt": "c",
        }
        if rapt:
            params["rapt"] = rapt

        url = f"{BATCHEXECUTE_URL}?{urlencode(params)}"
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
                    "Origin": BASE_URL,
                    "Referer": f"{BASE_URL}{source_path}",
                },
            )
        except Exception:
            check_active_cancel()
            raise

        _raise_for_google_access_error(resp)
        parsed = parse_response(resp.text, rpc_id)
        rpc_error = parse_rpc_error(resp.text, rpc_id)
        logger.info(
            "[%s] HTTP %d, raw_len=%d, rpc_error=%s",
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

    # ── 纯 HTTP 操作 ──

    def query_status(self) -> dict:
        """查询家庭组状态 (DmVhMc)"""
        data = self._rpc(RPC_QUERY_STATUS, "[]")["parsed"]
        if data is None:
            return {"has_family": False, "remaining_slots": None}
        return {
            "has_family": bool(data[0]),
            "remaining_slots": data[3] if data[0] else None,
        }

    def query_subscription(self) -> dict:
        """查询账号订阅状态 (免费/Ultra)

        访问 https://myaccount.google.com/subscriptions 页面并解析 HTML。
        页面为服务端渲染, 无 batchexecute RPC。

        返回: {'status': 'free'|'ultra', 'title': '订阅名称'}
        """
        try:
            check_active_cancel()
            resp = self.client.get(with_google_hl(f"{BASE_URL}/subscriptions"))
            resp.raise_for_status()
        except CancelledError:
            raise
        except Exception as e:
            check_active_cancel()
            logger.warning(f"[subscription] 获取订阅页面失败: {e}")
            return {"status": "free", "title": ""}

        html = resp.text
        status = "free"
        title = ""
        renew_date = ""

        # Ultra 特征: 页面含 "AI Ultra"
        if "AI Ultra" in html:
            status = "ultra"
            # 提取具体计划名, 如 "Google AI Ultra (30 TB)"
            m = re.search(r'class="SeZS9d"[^>]*>([^<]*AI Ultra[^<]*)<', html)
            title = m.group(1).strip() if m else "Google One AI Ultra"
            # 提取续期日期, 如 "Renews on Mar 23, 2026" → "2026年3月23日"
            m = re.search(r'Renews on ([A-Za-z]+ \d{1,2}, \d{4})', html)
            if m:
                from datetime import datetime as _dt
                try:
                    d = _dt.strptime(m.group(1), "%b %d, %Y")
                    renew_date = f"{d.year}年{d.month}月{d.day}日"
                except ValueError:
                    renew_date = m.group(1)

        return {"status": status, "title": title, "renew_date": renew_date}

    def query_members(self) -> dict:
        """查询成员列表 (V2esPe)

        pending 判断逻辑 (基于实测):
          - m[1] 只区分管理员(1) vs 非管理员(3), 无法区分已接受/待接受
          - pending 真正标志: m[2]==True (布尔) 且 m[9] 包含邀请数据
          - 已接受成员: len(m)=19, 无 m[2], 无 m[9]
          - 待接受成员: len(m)=10, m[2]=True, m[9]=[invite_id, null, email, ...]
        """
        raw_result = self._rpc(RPC_QUERY_MEMBERS, "[]")
        data = raw_result["parsed"]
        no_family = {
            "has_family": False,
            "members": [],
            "member_count": 0,
            "current_user_id": data[2] if data else None,
            "is_admin": False,
            "family_group_id": None,
            "remaining_slots": 0,
        }
        if data is None:
            return no_family
        if not isinstance(data[0], list) or data[0][1] is None:
            return no_family

        members = []
        for m in data[0][1]:
            info = m[0]
            # pending 判断: m[2]==True 或 m[9] 存在邀请数据
            is_pending = (len(m) > 2 and m[2] is True) or (len(m) > 9 and m[9] is not None)
            role = m[1]
            if role == ROLE_ADMIN:
                role_name = "admin"
            elif is_pending:
                role_name = "pending"
            else:
                role_name = "member"
            # email 来源: 已接受成员在 info[5], pending 成员在 m[9][2]
            email = info[5] if len(info) > 5 and info[5] else None
            invitation_id = None
            if is_pending and len(m) > 9 and isinstance(m[9], list):
                if len(m[9]) > 0 and m[9][0] is not None:
                    invitation_id = str(m[9][0])
                if not email and len(m[9]) > 2:
                    email = m[9][2]
            members.append({
                "name": info[0],
                "user_id": info[1],
                "avatar_url": info[2] if len(info) > 2 else None,
                "email": email,
                "role": role,
                "role_name": role_name,
                "pending": is_pending,
                "invitation_id": invitation_id,
            })

        current_user_id = data[2] if len(data) > 2 else None
        is_admin = bool(current_user_id) and any(
            str(member.get("user_id") or "") == str(current_user_id)
            and member["role"] == ROLE_ADMIN
            and not member["pending"]
            for member in members
        )

        return {
            "has_family": True,
            "members": members,
            "member_count": sum(1 for m in members if not m["pending"]),
            "current_user_id": current_user_id,
            "is_admin": is_admin,
            "family_group_id": data[0][8] if len(data[0]) > 8 else None,
            "remaining_slots": data[3],
        }

    @staticmethod
    def _current_user_member(members_info: dict | None) -> dict | None:
        """返回当前账号在家庭组中的已接受成员记录。"""
        if not members_info or not members_info.get("has_family"):
            return None
        current_user_id = members_info.get("current_user_id")
        if not current_user_id:
            return None
        for member in members_info.get("members", []):
            if (
                str(member.get("user_id") or "") == str(current_user_id)
                and not member.get("pending")
            ):
                return member
        return None

    @staticmethod
    def _find_member_by_email(members_info: dict | None, email: str) -> dict | None:
        """按规范化邮箱（支持 Gmail 点号无关匹配）查找家庭组成员/待接受邀请。"""
        if not members_info or not members_info.get("has_family"):
            return None
        target = normalize_email(email)
        if not target:
            return None
        for member in members_info.get("members", []):
            if normalize_email(member.get("email") or "") == target:
                return member
        return None

    def _wait_for_pending_invite(
        self,
        email: str,
        timeout: float = 3.0,
        poll_interval: float = 0.5,
    ) -> dict | None:
        """轮询确认目标邮箱已出现在家庭组待接受邀请列表中。"""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            check_active_cancel()
            members_info = self.query_members()
            member = self._find_member_by_email(members_info, email)
            if member and member.get("pending"):
                return member
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            sleep_active_cancel(min(max(0.05, poll_interval), remaining))

    def _wait_for_current_membership(
        self,
        timeout: float = 4.0,
        poll_interval: float = 0.5,
    ) -> dict | None:
        """轮询确认当前账号已实际加入家庭组。

        SZ903d 成功时有时返回空结果或不返回 family_group_id。以
        query_members 的实际成员关系为准，避免把已成功加入误报为失败。
        """
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            check_active_cancel()
            members_info = self.query_members()
            if self._current_user_member(members_info):
                return members_info
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            sleep_active_cancel(min(max(0.05, poll_interval), remaining))

    def create_family(self) -> bool:
        """创建家庭组 (nKULBd → Wffnob → c5gch)"""
        path = "/family/createconfirmation"

        self._rpc(RPC_CREATE_STEP1, "[]", path, seq="1")

        r = self._rpc(RPC_CREATE_STEP2, '[[null,null,["v2",18,null,["googleaccount"]]]]', path)
        if r.get("rpc_error"):
            err = r["rpc_error"]
            if err.get("kind") == "wrb.fr" and err.get("code") == 16:
                raise TokenError("Google 登录状态已失效，请先重新登录该账号")
            raise RPCError(RPC_CREATE_STEP2, r["status_code"], _describe_rpc_error(err, operation="create"))

        token = _extract_create_family_token(r.get("parsed"), r.get("raw") or "")
        if not token:
            logger.warning(
                "[create_family] Wffnob 未提取到确认 token: parsed=%s raw=%s",
                r.get("parsed"),
                (r.get("raw") or "")[:400],
            )
            raise RPCError(
                RPC_CREATE_STEP2,
                r["status_code"],
                "无法提取创建家庭组确认 token（可能不满足建组条件或登录态失效）",
            )

        payload = json.dumps([[None, None, ["v2", 18, None, ["googleaccount"]]], [token]])
        r3 = self._rpc(RPC_CREATE_STEP3, payload, path)
        if r3.get("rpc_error"):
            err = r3["rpc_error"]
            if err.get("kind") == "wrb.fr" and err.get("code") == 16:
                raise TokenError("Google 登录状态已失效，请先重新登录该账号")
            raise RPCError(RPC_CREATE_STEP3, r3["status_code"], _describe_rpc_error(err, operation="create"))

        if self.query_status()["has_family"]:
            return True
        sleep_active_cancel(0.5)
        return self.query_status()["has_family"]

    def send_invite(
        self,
        email: str,
        *,
        members_info: dict | None = None,
        auto_create_family: bool = False,
    ) -> dict:
        """发送家庭组邀请 (前置状态检查 → B3vhdd → xN05r → 兜底状态确认)"""
        target_email = (email or "").strip()
        if not target_email:
            return {"success": False, "invitation_id": None, "error": "目标邮箱不能为空"}

        info = members_info if members_info is not None else self.query_members()
        family_created = False

        if not info.get("has_family"):
            if auto_create_family:
                if not self.create_family():
                    return {
                        "success": False,
                        "invitation_id": None,
                        "error_code": "no_family_group",
                        "error": "当前主号尚未在 Google 创建家庭组，自动创建失败，请先点击“建组”或检查账号资格",
                    }
                family_created = True
                info = self.query_members()
            else:
                return {
                    "success": False,
                    "invitation_id": None,
                    "error_code": "no_family_group",
                    "error": "当前主号尚未在 Google 创建家庭组，请先点击“建组”后再发送邀请",
                }

        if not info.get("is_admin"):
            return {
                "success": False,
                "invitation_id": None,
                "family_created": family_created,
                "error_code": "not_family_admin",
                "error": "当前账号不是 Google 家庭组管理员，无法发送邀请",
            }

        existing = self._find_member_by_email(info, target_email)
        if existing:
            if existing.get("pending"):
                return {
                    "success": True,
                    "invitation_id": existing.get("invitation_id"),
                    "already_pending": True,
                    "family_created": family_created,
                }
            if str(existing.get("user_id") or "") == str(info.get("current_user_id") or ""):
                return {
                    "success": False,
                    "invitation_id": None,
                    "family_created": family_created,
                    "error": "不能邀请家庭组管理员自身邮箱",
                }
            return {
                "success": False,
                "invitation_id": None,
                "family_created": family_created,
                "error": f"{target_email} 已是当前家庭组成员，无需重复邀请",
            }

        remaining_slots = info.get("remaining_slots")
        if isinstance(remaining_slots, int) and remaining_slots <= 0:
            return {
                "success": False,
                "invitation_id": None,
                "family_created": family_created,
                "error": "Google 家庭组名额已满（上限 6 人，含待接受邀请），请先移除成员或撤销待接受邀请",
            }

        path = "/family/invitemembers"
        if getattr(self, "client", None) is not None:
            self.refresh_tokens(path)

        r_init = self._rpc(RPC_INVITE_INIT, '[[null,null,["v2",18,null,["googleaccount"]]]]', path)
        if r_init.get("rpc_error"):
            err = r_init["rpc_error"]
            if err.get("kind") == "wrb.fr" and err.get("code") == 16:
                raise TokenError("Google 登录状态已失效，请先重新登录该账号")

        payload = json.dumps([
            [None, None, ["v2", 18, None, ["googleaccount"]]],
            [[None, [target_email], None, 3, None, None, None, None, None, 1, target_email]],
        ])
        r = self._rpc(RPC_INVITE_SEND, payload, path)

        if r["status_code"] != 200:
            return {
                "success": False,
                "invitation_id": None,
                "family_created": family_created,
                "error": f"HTTP {r['status_code']}",
            }

        invitation_id = _extract_invitation_id(r["parsed"])
        if invitation_id:
            return {
                "success": True,
                "invitation_id": invitation_id,
                "family_created": family_created,
            }

        if r.get("rpc_error"):
            err = r["rpc_error"]
            if err.get("kind") == "wrb.fr" and err.get("code") == 16:
                raise TokenError("Google 登录状态已失效，请先重新登录该账号")
            logger.warning(
                "[send_invite] xN05r RPC 错误: email=%s error=%s raw=%s",
                target_email,
                err,
                (r.get("raw") or "")[:400],
            )
            return {
                "success": False,
                "invitation_id": None,
                "family_created": family_created,
                "error": _describe_rpc_error(err, operation="invite"),
            }

        pending_member = self._wait_for_pending_invite(target_email)
        if pending_member:
            return {
                "success": True,
                "invitation_id": pending_member.get("invitation_id"),
                "confirmed_via_members": True,
                "family_created": family_created,
            }

        if r_init.get("rpc_error"):
            return {
                "success": False,
                "invitation_id": None,
                "family_created": family_created,
                "error": _describe_rpc_error(r_init["rpc_error"], operation="invite"),
            }

        logger.warning(
            "[send_invite] HTTP 200 但未生成邀请: email=%s parsed=%s raw=%s",
            target_email,
            r.get("parsed"),
            (r.get("raw") or "")[:400],
        )
        return {
            "success": False,
            "invitation_id": None,
            "family_created": family_created,
            "error": (
                "Google 未生成邀请（对方可能已在其他家庭组、处于 12 个月换组冷却期、"
                "账号受限或达到邀请配额；可打开远程桌面查看 myaccount.google.com/family/invitemembers）"
            ),
        }

    def accept_invite(self) -> dict:
        """接受待处理的家庭组邀请 (SZ903d)"""
        check_active_cancel()
        try:
            resp = self.client.get(with_google_hl(f"{BASE_URL}/family/pendinginvitations"))
        except Exception:
            check_active_cancel()
            raise
        _raise_for_google_access_error(resp)
        html = resp.text

        # Google 会用 HTML 实体编码 URL (&#47; = /), 先解码再匹配
        import html as html_mod
        decoded = html_mod.unescape(html)

        token = None
        m = re.search(r"families\.google\.com/join/promo/t/([A-Za-z0-9_-]+)", decoded)
        if m:
            token = m.group(1)
        if not token:
            m = re.search(r"/family/join/t/([A-Za-z0-9_-]+)", decoded)
            if m:
                token = m.group(1)

        if not token:
            members_info = self._wait_for_current_membership(timeout=1.0)
            if members_info:
                return {
                    "success": True,
                    "family_group_id": members_info.get("family_group_id"),
                    "already_joined": True,
                }
            raise NoInvitationError("pendinginvitations 页面未找到邀请链接")

        join_path = f"/family/join/t/{token}"
        self.refresh_tokens(join_path)

        payload = json.dumps([
            [None, None, ["v2", 18, None, ["googleaccount"]]],
            None, None, None,
            token,
        ])
        r = self._rpc(RPC_ACCEPT_INVITE, payload, join_path)

        logger.debug(f"[accept_invite] SZ903d parsed={r['parsed']}")

        family_group_id = None
        if r["parsed"] and isinstance(r["parsed"], list) and len(r["parsed"]) > 1:
            try:
                family_group_id = r["parsed"][1][0][0]
            except (IndexError, TypeError):
                pass

        if r["status_code"] != 200:
            return {
                "success": False,
                "family_group_id": family_group_id,
                "error": f"接受邀请失败 (HTTP {r['status_code']})",
            }

        if family_group_id:
            return {"success": True, "family_group_id": family_group_id}

        # SZ903d 成功时可能不返回 family_group_id，继续用实际成员关系确认。
        members_info = self._wait_for_current_membership()
        if members_info:
            return {
                "success": True,
                "family_group_id": members_info.get("family_group_id"),
            }

        return {
            "success": False,
            "family_group_id": None,
            "error": "加入家庭组操作未确认生效，请稍后点击同步刷新家庭组状态",
        }

    # ── 需要 rapt token 的操作 ──

    def cancel_invite(self, invitation_id: str) -> bool:
        """撤销待接受的邀请 (fijTGe) — 管理员操作, 不需要 rapt

        Args:
            invitation_id: 邀请 ID (从 send_invite 返回或 query_members 的 pending 成员数据中获取)
        """
        path = f"/family/member/i/{invitation_id}"
        self.refresh_tokens(path)

        payload = json.dumps([
            [None, None, ["v2", 18, None, ["googleaccount"]]],
            invitation_id,
        ])
        r = self._rpc(RPC_CANCEL_INVITE, payload, path)
        ok = r["status_code"] == 200
        logger.info(f"[cancel_invite] invitation_id={invitation_id}, HTTP={r['status_code']}, parsed={r['parsed']}")
        return ok

    def remove_member(self, member_user_id: str, rapt: str) -> bool:
        """移除家庭组成员 (Csu7b) — 管理员操作"""
        payload = json.dumps([
            [None, None, ["v2", 18, None, ["googleaccount"]]],
            member_user_id,
        ])
        r = self._rpc(RPC_REMOVE_MEMBER, payload, f"/family/remove/g/{member_user_id}", rapt=rapt)
        return r["status_code"] == 200

    def leave_family(self, rapt: str) -> bool:
        """退出家庭组 (Csu7b + "me") — 普通成员操作"""
        payload = json.dumps([
            [None, None, ["v2", 18, None, ["googleaccount"]]],
            "me",
        ])
        r = self._rpc(RPC_REMOVE_MEMBER, payload, "/family/leave", rapt=rapt)
        return r["status_code"] == 200

    def delete_family(self, rapt: str) -> bool:
        """删除家庭组 (hQih3e) — 管理员操作"""
        r = self._rpc(RPC_DELETE_FAMILY, "[]", "/family/delete", rapt=rapt)
        return r["status_code"] == 200

    # ── 生命周期 ──

    def close(self) -> None:
        unreg = getattr(self, "_unregister_cancel", None)
        if callable(unreg):
            self._unregister_cancel = None
            unreg()
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
