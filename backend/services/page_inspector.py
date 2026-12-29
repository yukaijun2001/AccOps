"""实时识别运行中浏览器当前页面与所处业务流程（零副作用只读）。

职责：
1. 优先通过 Chromium 本地 CDP HTTP (`/json/list`) 毫秒级读取当前所有存活标签页，
   不与自动化线程争抢 DrissionPage WebSocket，即使旧主 Tab 已关闭断连仍可准确识别。
2. 综合当前 URL、query 中的 `continue=` 回调目标、多标签页上下文及最近触发动作
   (`last_action`)，实时判定所处业务流程（改美区 / 修改密码 / 登录 / OAuth / 家庭组等）
   与具体页面阶段（人机验证 / 密码验证 / 2FA / 重验证 / 设置页 / 已登录等）。
3. 输出前端可直接展示的中文状态摘要、是否仍需人工验证，以及推荐的自动续跑动作。
"""
from __future__ import annotations

import json
import logging
import urllib.request
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from services.account_abandoned import is_google_account_abandoned
from services.guide_form import clear_guide_form_runtime, inspect_guide_form

logger = logging.getLogger(__name__)

FLOW_LABELS: dict[str, str] = {
    "payments_country": "改美区流程",
    "payments_close_profile": "关闭支付资料流程",
    "password_change": "修改密码流程",
    "totp_rebind": "换绑 2FA 流程",
    "device_signout": "登出其他设备流程",
    "oauth": "OAuth 授权流程",
    "family": "家庭组流程",
    "google_one": "Google One 流程",
    "login": "Google 登录流程",
    "logged_in": "已登录就绪",
    "idle": "空白页",
    "unknown": "其他页面",
}

STAGE_LABELS: dict[str, str] = {
    "abandoned": "废弃号（Google 拒绝验证身份）",
    "recaptcha": "人机验证 (reCAPTCHA)",
    "manual_verify": "人工验证关卡",
    "password": "密码验证页",
    "totp": "2FA 验证码页",
    "challenge_select": "验证方式选择页",
    "account_chooser": "账号选择页",
    "email": "邮箱输入页",
    "interstitial": "登录后引导页",
    "payments_reauth": "Payments 重验证",
    "payments_close_profile": "关闭旧支付资料",
    "payments_add_card": "添加美区账单/卡",
    "payments_settings": "Payments 设置页",
    "ads_cancel": "Google Ads 撤销页",
    "password_form": "修改密码表单页",
    "authenticator": "Authenticator 设置页",
    "device_list": "Google 设备列表页",
    "device_detail": "其他设备详情页",
    "security_hub": "安全设置页",
    "oauth_consent": "OAuth 授权页",
    "ready": "账号主页已就绪",
    "blank": "空白页",
    "other": "页面浏览中",
}

_FLOW_TO_RECOMMENDED_ACTION: dict[str, str] = {
    "payments_country": "payments-country",
    "payments_close_profile": "payments-close-profile",
    "password_change": "password-change",
    "totp_rebind": "rebind-2fa",
    "device_signout": "signout-others",
    "oauth": "oauth",
    "login": "login",
}

_ACTION_TO_FLOW: dict[str, str] = {
    "payments-country": "payments_country",
    "payments_country": "payments_country",
    "payments-close-profile": "payments_close_profile",
    "payments_close_profile": "payments_close_profile",
    "change-password": "password_change",
    "password-change": "password_change",
    "password_change": "password_change",
    "oauth": "oauth",
    "rebind-2fa": "totp_rebind",
    "rebind_2fa": "totp_rebind",
    "rebind2fa": "totp_rebind",
    "totp_rebind": "totp_rebind",
    "signout-others": "device_signout",
    "signout_others": "device_signout",
    "signoutothers": "device_signout",
    "device_signout": "device_signout",
    "family-share-one": "google_one",
    "login": "login",
}

_ACTION_RESUME_LABELS: dict[str, str] = {
    "payments-country": "我已完成验证，继续改美区",
    "payments-close-profile": "我已完成验证，继续关闭支付资料",
    "password-change": "我已完成验证，继续改密",
    "rebind-2fa": "我已完成验证，继续换绑 2FA",
    "signout-others": "我已完成验证，继续登出其他设备",
    "oauth": "我已完成验证，继续 OAuth",
    "login": "我已完成验证，继续登录",
}

# 多标签页同时存在时的阶段优先级（数值越大越应作为当前焦点状态展示）
_STAGE_PRIORITY: dict[str, int] = {
    "abandoned": 110,
    "recaptcha": 100,
    "manual_verify": 95,
    "password": 90,
    "totp": 88,
    "challenge_select": 85,
    "account_chooser": 80,
    "email": 78,
    "payments_close_profile": 74,
    "payments_add_card": 72,
    "ads_cancel": 70,
    "payments_reauth": 68,
    "password_form": 66,
    "authenticator": 58,
    "security_hub": 56,
    "oauth_consent": 64,
    "payments_settings": 60,
    "interstitial": 55,
    "ready": 30,
    "other": 20,
    "blank": 5,
}

_MANUAL_VERIFY_CHALLENGE_MARKERS = (
    "/challenge/dp",
    "/challenge/az",
    "/challenge/ipp",
    "/challenge/iap",
    "/challenge/ipe",
    "/challenge/sms",
    "/challenge/kpe",
    "/challenge/kpp",
    "/challenge/bc",
    "/challenge/sq",
    "/challenge/ootp",
    "/challenge/sk",
    "/challenge/webauthn",
    "/challenge/pk",
    "/signin/recovery",
)

_INTERSTITIAL_MARKERS = (
    "/interstitials/",
    "/signinoptions/passkeys",
    "/passkeys",
    "/speedbump/",
    "/gds.google.com",
)


@dataclass(frozen=True)
class PageTabSnapshot:
    """单个浏览器标签页的只读快照。"""

    tab_id: str
    url: str
    title: str = ""
    is_active: bool = False


@dataclass(frozen=True)
class TabClassification:
    """单个标签页的流程与阶段分类结果。"""

    tab_id: str
    url: str
    title: str
    flow: str
    stage: str
    needs_manual: bool
    can_auto_resume: bool
    continue_flow: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "tab_id": self.tab_id,
            "url": self.url,
            "title": self.title,
            "flow": self.flow,
            "flow_label": FLOW_LABELS.get(self.flow, self.flow),
            "stage": self.stage,
            "stage_label": STAGE_LABELS.get(self.stage, self.stage),
            "needs_manual": self.needs_manual,
        }


@dataclass(frozen=True)
class BrowserPageState:
    """运行中浏览器的实时页面与流程识别结果。"""

    running: bool
    profile_id: int | None
    account_id: int | None
    tab_count: int
    active_url: str
    active_title: str
    flow: str
    flow_label: str
    stage: str
    stage_label: str
    needs_manual: bool
    can_auto_resume: bool
    recommended_action: str | None
    recommended_label: str
    summary: str
    last_action: str = ""
    tabs: list[dict[str, Any]] = field(default_factory=list)
    active_tab_id: str = ""
    guide_form: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "profile_id": self.profile_id,
            "account_id": self.account_id,
            "tab_count": self.tab_count,
            "active_url": self.active_url,
            "active_title": self.active_title,
            "flow": self.flow,
            "flow_label": self.flow_label,
            "stage": self.stage,
            "stage_label": self.stage_label,
            "needs_manual": self.needs_manual,
            "can_auto_resume": self.can_auto_resume,
            "recommended_action": self.recommended_action,
            "recommended_label": self.recommended_label,
            "summary": self.summary,
            "last_action": self.last_action,
            "tabs": self.tabs,
            "active_tab_id": self.active_tab_id,
            "guide_form": self.guide_form,
        }


def sanitize_url_for_display(url: str) -> str:
    """去除 query/fragment 中的敏感令牌（TL / rart / code 等），仅保留 scheme://host/path。"""
    raw = (url or "").strip()
    if not raw:
        return ""
    if raw.startswith(("about:", "chrome:", "chrome-error:", "data:")):
        return raw[:120]
    try:
        parts = urlsplit(raw)
        if parts.scheme and parts.netloc:
            return f"{parts.scheme}://{parts.netloc}{parts.path}"
    except Exception:
        pass
    return raw.split("?", 1)[0].split("#", 1)[0][:180]


def _parse_url_parts(raw_url: str) -> tuple[str, str, dict[str, list[str]]]:
    raw = (raw_url or "").strip()
    if not raw:
        return "", "", {}
    try:
        parts = urlsplit(raw)
        return parts.hostname.lower() if parts.hostname else "", (parts.path or "").lower(), parse_qs(parts.query)
    except Exception:
        return "", raw.lower(), {}


def _infer_flow_from_target_url(target_url: str) -> str:
    """根据目标/回调 URL 推断业务流程。"""
    if not target_url:
        return ""
    decoded = unquote(target_url).strip()
    host, path, _ = _parse_url_parts(decoded)
    if not host:
        return ""
    if host in ("payments.google.com", "pay.google.com") or host.endswith(".payments.google.com"):
        return "payments_country"
    if host == "ads.google.com" or host.endswith(".ads.google.com"):
        return "payments_country"
    if host == "one.google.com":
        return "google_one"
    if host == "families.google.com" or (host == "myaccount.google.com" and "/family" in path):
        return "family"
    if host == "myaccount.google.com" and (
        "/signinoptions/password" in path or "/password" in path
    ):
        return "password_change"
    if host == "myaccount.google.com" and "/device-activity" in path:
        return "device_signout"
    if host == "myaccount.google.com" and (
        "/signinoptions/authenticator" in path
        or "/signinoptions/two-step-verification" in path
        or "/signinoptions/totp" in path
        or "/two-step-verification" in path
    ):
        return "totp_rebind"
    if "/o/oauth2/" in path or "/signin/oauth" in path or "oauthchooseaccount" in path:
        return "oauth"
    return ""


def _extract_continue_flow(query: dict[str, list[str]]) -> str:
    for key in ("continue", "rtrp", "followup", "redirect_uri"):
        for val in query.get(key, ()):
            flow = _infer_flow_from_target_url(val)
            if flow:
                return flow
            # 嵌套 continue（例如 continue=https://accounts.google.com/...&continue=https://payments...）
            nested_decoded = unquote(val)
            _, _, nested_q = _parse_url_parts(nested_decoded)
            for nested_key in ("continue", "rtrp", "followup"):
                for nested_val in nested_q.get(nested_key, ()):
                    nested_flow = _infer_flow_from_target_url(nested_val)
                    if nested_flow:
                        return nested_flow
    return ""


def _is_blank_url(raw_url: str) -> bool:
    low = (raw_url or "").strip().lower()
    return (
        not low
        or low == "about:blank"
        or low.startswith("chrome://newtab")
        or low.startswith("chrome://welcome")
    )


def classify_tab_state(tab: PageTabSnapshot, *, last_action: str = "") -> TabClassification:
    """识别单个标签页的业务流程、具体阶段与是否需人工验证。"""
    raw_url = (tab.url or "").strip()
    clean_url = sanitize_url_for_display(raw_url)
    title = (tab.title or "").strip()
    fallback_flow = _ACTION_TO_FLOW.get((last_action or "").strip().lower(), "")
    payments_flow = (
        "payments_close_profile"
        if fallback_flow == "payments_close_profile"
        else "payments_country"
    )

    if _is_blank_url(raw_url):
        return TabClassification(
            tab_id=tab.tab_id,
            url=clean_url,
            title=title,
            flow="idle",
            stage="blank",
            needs_manual=False,
            can_auto_resume=bool(fallback_flow),
        )

    host, path, query = _parse_url_parts(raw_url)
    continue_flow = _extract_continue_flow(query)
    # 关闭支付资料与改美区共用 Payments 重验证/设置页；当最近动作明确是
    # 关闭支付资料时，continue 回调里的 payments 页面仍应归到关闭流程，
    # 否则远程桌面会错误推荐「继续改美区」。
    if payments_flow == "payments_close_profile" and continue_flow == "payments_country":
        continue_flow = payments_flow
    is_oauth_path = "/o/oauth2/" in path or "/signin/oauth" in path or "oauthchooseaccount" in path

    # 1. accounts.google.com（登录 / 重验证 / OAuth 入口）
    if host == "accounts.google.com":
        inferred_flow = continue_flow
        if not inferred_flow and is_oauth_path:
            inferred_flow = "oauth"
        if not inferred_flow and ("rart" in query or "/reauth" in path):
            if fallback_flow in ("payments_country", "payments_close_profile", "password_change", "oauth", "totp_rebind", "device_signout"):
                inferred_flow = fallback_flow
        if not inferred_flow:
            inferred_flow = (
                fallback_flow
                if fallback_flow in ("payments_country", "payments_close_profile", "password_change", "oauth", "totp_rebind", "device_signout")
                else "login"
            )

        # 截图中的 /v3/signin/rejected 不是可人工接管的挑战页，而是账号废弃页。
        if is_google_account_abandoned(raw_url):
            return TabClassification(
                tab_id=tab.tab_id,
                url=clean_url,
                title=title,
                flow=inferred_flow,
                stage="abandoned",
                needs_manual=False,
                can_auto_resume=False,
                continue_flow=continue_flow,
            )
        if "challenge/recaptcha" in path or "challenge/captcha" in path:
            return TabClassification(
                tab_id=tab.tab_id,
                url=clean_url,
                title=title,
                flow=inferred_flow,
                stage="recaptcha",
                needs_manual=True,
                can_auto_resume=False,
                continue_flow=continue_flow,
            )
        if "challenge/pwd" in path or "/signin/v2/sl/pwd" in path:
            return TabClassification(
                tab_id=tab.tab_id,
                url=clean_url,
                title=title,
                flow=inferred_flow,
                stage="password",
                needs_manual=False,
                can_auto_resume=True,
                continue_flow=continue_flow,
            )
        if "challenge/totp" in path or "challenge/verify" in path:
            return TabClassification(
                tab_id=tab.tab_id,
                url=clean_url,
                title=title,
                flow=inferred_flow,
                stage="totp",
                needs_manual=False,
                can_auto_resume=True,
                continue_flow=continue_flow,
            )
        if "challenge/selection" in path or "challenge/choose" in path:
            return TabClassification(
                tab_id=tab.tab_id,
                url=clean_url,
                title=title,
                flow=inferred_flow,
                stage="challenge_select",
                needs_manual=False,
                can_auto_resume=True,
                continue_flow=continue_flow,
            )
        if any(marker in path for marker in _MANUAL_VERIFY_CHALLENGE_MARKERS):
            return TabClassification(
                tab_id=tab.tab_id,
                url=clean_url,
                title=title,
                flow=inferred_flow,
                stage="manual_verify",
                needs_manual=True,
                can_auto_resume=False,
                continue_flow=continue_flow,
            )
        if "accountchooser" in path:
            return TabClassification(
                tab_id=tab.tab_id,
                url=clean_url,
                title=title,
                flow=inferred_flow,
                stage="account_chooser",
                needs_manual=False,
                can_auto_resume=True,
                continue_flow=continue_flow,
            )
        if is_oauth_path:
            return TabClassification(
                tab_id=tab.tab_id,
                url=clean_url,
                title=title,
                flow="oauth",
                stage="oauth_consent",
                needs_manual=False,
                can_auto_resume=True,
                continue_flow="oauth",
            )
        if any(marker in path for marker in ("/identifier", "/servicelogin", "/signin", "/reauth")):
            return TabClassification(
                tab_id=tab.tab_id,
                url=clean_url,
                title=title,
                flow=inferred_flow,
                stage="email",
                needs_manual=False,
                can_auto_resume=True,
                continue_flow=continue_flow,
            )
        if "speedbump/" in path or any(marker in path for marker in _INTERSTITIAL_MARKERS):
            return TabClassification(
                tab_id=tab.tab_id,
                url=clean_url,
                title=title,
                flow=inferred_flow,
                stage="interstitial",
                needs_manual=False,
                can_auto_resume=True,
                continue_flow=continue_flow,
            )
        return TabClassification(
            tab_id=tab.tab_id,
            url=clean_url,
            title=title,
            flow=inferred_flow,
            stage="other",
            needs_manual=False,
            can_auto_resume=True,
            continue_flow=continue_flow,
        )

    # 2. payments.google.com / pay.google.com（改美区 / 关闭支付资料）
    if host in ("payments.google.com", "pay.google.com") or host.endswith(".payments.google.com"):
        if "reauthprompt" in path or "/gp/w/rl" in path:
            stage = "payments_reauth"
        elif "wipeout" in path:
            stage = "payments_close_profile"
        elif "signup" in path or "paymentmethods" in path or "addinstrument" in path:
            stage = "payments_add_card"
        elif "settings" in path or "payments/home" in path or "/gp/w/" in path:
            stage = "payments_settings"
        else:
            stage = "payments_settings"
        return TabClassification(
            tab_id=tab.tab_id,
            url=clean_url,
            title=title,
            flow=payments_flow,
            stage=stage,
            needs_manual=False,
            can_auto_resume=True,
        )

    # 3. ads.google.com（改美区/关闭支付资料前置撤销广告订阅）
    if host == "ads.google.com" or host.endswith(".ads.google.com"):
        return TabClassification(
            tab_id=tab.tab_id,
            url=clean_url,
            title=title,
            flow=payments_flow,
            stage="ads_cancel",
            needs_manual=False,
            can_auto_resume=True,
        )

    # 4. myaccount.google.com（改密 / 家庭组 / 引导页 / 已登录主页）
    if host == "myaccount.google.com":
        if "/signinoptions/password" in path or "/password" in path:
            return TabClassification(
                tab_id=tab.tab_id,
                url=clean_url,
                title=title,
                flow="password_change",
                stage="password_form",
                needs_manual=False,
                can_auto_resume=True,
            )
        if "device-activity" in path:
            is_list = path.rstrip("/") == "/device-activity" or path.endswith("/device-activity")
            return TabClassification(
                tab_id=tab.tab_id,
                url=clean_url,
                title=title,
                flow="device_signout",
                stage="device_list" if is_list else "device_detail",
                needs_manual=False,
                can_auto_resume=True,
                continue_flow=continue_flow,
            )
        if (fallback_flow == "device_signout") and (path == "/security" or path.startswith("/security/")):
            return TabClassification(
                tab_id=tab.tab_id,
                url=clean_url,
                title=title,
                flow="device_signout",
                stage="security_hub",
                needs_manual=False,
                can_auto_resume=True,
                continue_flow=continue_flow,
            )
        if (
            "/signinoptions/authenticator" in path
            or "/signinoptions/two-step-verification" in path
            or "/signinoptions/totp" in path
            or "/two-step-verification" in path
        ):
            return TabClassification(
                tab_id=tab.tab_id,
                url=clean_url,
                title=title,
                flow="totp_rebind",
                stage="authenticator",
                needs_manual=False,
                can_auto_resume=True,
                continue_flow=continue_flow,
            )
        if (path == "/security" or path.startswith("/security/")) and fallback_flow == "totp_rebind":
            return TabClassification(
                tab_id=tab.tab_id,
                url=clean_url,
                title=title,
                flow="totp_rebind",
                stage="security_hub",
                needs_manual=False,
                can_auto_resume=True,
                continue_flow=continue_flow,
            )
        if "/family" in path:
            return TabClassification(
                tab_id=tab.tab_id,
                url=clean_url,
                title=title,
                flow="family",
                stage="ready",
                needs_manual=False,
                can_auto_resume=True,
            )
        if path == "/intro" or path.startswith("/intro/") or "/account/about" in path:
            return TabClassification(
                tab_id=tab.tab_id,
                url=clean_url,
                title=title,
                flow=fallback_flow or "login",
                stage="other",
                needs_manual=False,
                can_auto_resume=True,
            )
        if any(marker in path for marker in _INTERSTITIAL_MARKERS):
            return TabClassification(
                tab_id=tab.tab_id,
                url=clean_url,
                title=title,
                flow=fallback_flow or "login",
                stage="interstitial",
                needs_manual=False,
                can_auto_resume=True,
            )
        return TabClassification(
            tab_id=tab.tab_id,
            url=clean_url,
            title=title,
            flow="logged_in",
            stage="ready",
            needs_manual=False,
            can_auto_resume=True,
        )

    # 5. one.google.com / families.google.com
    if host == "one.google.com":
        return TabClassification(
            tab_id=tab.tab_id,
            url=clean_url,
            title=title,
            flow="google_one",
            stage="ready",
            needs_manual=False,
            can_auto_resume=True,
        )
    if host == "families.google.com":
        return TabClassification(
            tab_id=tab.tab_id,
            url=clean_url,
            title=title,
            flow="family",
            stage="ready",
            needs_manual=False,
            can_auto_resume=True,
        )
    if host == "gds.google.com":
        return TabClassification(
            tab_id=tab.tab_id,
            url=clean_url,
            title=title,
            flow=fallback_flow or "login",
            stage="interstitial",
            needs_manual=False,
            can_auto_resume=True,
        )

    return TabClassification(
        tab_id=tab.tab_id,
        url=clean_url,
        title=title,
        flow="unknown",
        stage="other",
        needs_manual=False,
        can_auto_resume=bool(fallback_flow),
    )


def select_primary_tab(
    tabs: list[PageTabSnapshot],
    *,
    last_action: str = "",
) -> PageTabSnapshot | None:
    """从多个存活标签页中选出最关键的交互焦点标签页（用于重绑断连主 Tab）。"""
    if not tabs:
        return None
    best_tab = tabs[0]
    best_score: tuple[int, int] = (-1, -1)
    for tab in tabs:
        classified = classify_tab_state(tab, last_action=last_action)
        score = (
            _STAGE_PRIORITY.get(classified.stage, 10),
            1 if classified.flow in ("payments_country", "payments_close_profile", "password_change", "oauth", "totp_rebind", "device_signout") else 0,
        )
        if score > best_score:
            best_score = score
            best_tab = tab
    return best_tab


def _build_summary(
    *,
    flow: str,
    stage: str,
    needs_manual: bool,
    recommended_label: str,
) -> str:
    flow_label = FLOW_LABELS.get(flow, flow)
    stage_label = STAGE_LABELS.get(stage, stage)

    if stage == "abandoned":
        return f"当前处于「{flow_label} · {stage_label}」，账号已标记为废弃号，当前任务已停止"
    if stage == "recaptcha":
        return f"当前处于「{flow_label} · {stage_label}」，请先在下方远程桌面完成人机验证"
    if stage == "manual_verify":
        return f"当前处于「{flow_label} · {stage_label}」，请先在下方桌面完成手机/短信确认"
    if stage == "password":
        return f"已识别当前处于「{flow_label} · {stage_label}」，点击「{recommended_label}」即可自动填密码继续"
    if stage == "totp":
        return f"已识别当前处于「{flow_label} · {stage_label}」，点击「{recommended_label}」即可自动填 2FA 验证码继续"
    if stage == "challenge_select":
        return f"已识别当前处于「{flow_label} · {stage_label}」，点击「{recommended_label}」即可自动切换 2FA 继续"
    if stage in ("payments_settings", "payments_reauth", "payments_close_profile", "payments_add_card", "ads_cancel"):
        return f"已识别当前处于「{flow_label} · {stage_label}」，点击「{recommended_label}」可继续执行"
    if stage == "password_form":
        return f"已识别当前处于「{flow_label} · {stage_label}」，点击「{recommended_label}」可继续改密"
    if stage == "ready":
        if recommended_label:
            return f"浏览器已处于已登录状态，点击「{recommended_label}」即可继续"
        return "浏览器已处于 Google 账号登录状态"
    if stage == "blank":
        return "当前为空白标签页，可点击右侧按钮开始或续跑任务"
    if not needs_manual and recommended_label:
        return f"当前处于「{flow_label} · {stage_label}」，点击「{recommended_label}」可继续"
    return f"当前处于「{flow_label} · {stage_label}」"


def classify_browser_tabs(
    tabs: list[PageTabSnapshot],
    *,
    profile_id: int | None = None,
    account_id: int | None = None,
    last_action: str = "",
    running: bool = True,
) -> BrowserPageState:
    """汇总多个浏览器标签页，产出全局当前页面与所处流程状态。"""
    if not running:
        return BrowserPageState(
            running=False,
            profile_id=profile_id,
            account_id=account_id,
            tab_count=0,
            active_url="",
            active_title="",
            flow="idle",
            flow_label="未启动",
            stage="blank",
            stage_label="浏览器未启动",
            needs_manual=False,
            can_auto_resume=False,
            recommended_action=None,
            recommended_label="",
            summary="浏览器当前未运行",
            last_action=last_action,
            tabs=[],
        )

    classified = [classify_tab_state(tab, last_action=last_action) for tab in tabs]
    if not classified:
        fallback_flow = _ACTION_TO_FLOW.get((last_action or "").strip().lower(), "idle")
        rec_action = _FLOW_TO_RECOMMENDED_ACTION.get(fallback_flow)
        rec_label = _ACTION_RESUME_LABELS.get(rec_action or "", "我已完成验证，继续登录")
        return BrowserPageState(
            running=True,
            profile_id=profile_id,
            account_id=account_id,
            tab_count=0,
            active_url="",
            active_title="",
            flow=fallback_flow,
            flow_label=FLOW_LABELS.get(fallback_flow, fallback_flow),
            stage="blank",
            stage_label=STAGE_LABELS["blank"],
            needs_manual=False,
            can_auto_resume=bool(rec_action),
            recommended_action=rec_action,
            recommended_label=rec_label if rec_action else "",
            summary="浏览器运行中，暂未检测到打开的页面标签",
            last_action=last_action,
            tabs=[],
        )

    # 选择最关键的交互标签页作为焦点状态（人机验证 > 密码/2FA 挑战 > 业务页 > 主页 > 空白页）
    primary = max(
        classified,
        key=lambda item: (
            _STAGE_PRIORITY.get(item.stage, 10),
            1 if item.flow in ("payments_country", "payments_close_profile", "password_change", "oauth", "totp_rebind", "device_signout") else 0,
        ),
    )

    # 跨 Tab 业务流程聚合：例如 Tab A 在 payments.google.com，Tab B 是未带 continue 的验证弹窗
    overall_flow = primary.flow
    if overall_flow in ("login", "unknown", "idle"):
        for item in classified:
            if item.flow in ("payments_country", "payments_close_profile", "password_change", "oauth", "totp_rebind", "device_signout"):
                overall_flow = item.flow
                break

    recommended_action = _FLOW_TO_RECOMMENDED_ACTION.get(overall_flow)
    if not recommended_action and overall_flow == "logged_in":
        fallback_flow = _ACTION_TO_FLOW.get((last_action or "").strip().lower(), "")
        if fallback_flow in ("payments_country", "payments_close_profile", "password_change", "oauth", "totp_rebind", "device_signout"):
            recommended_action = _FLOW_TO_RECOMMENDED_ACTION.get(fallback_flow)
        else:
            recommended_action = "login"
    elif not recommended_action:
        fallback_flow = _ACTION_TO_FLOW.get((last_action or "").strip().lower(), "")
        recommended_action = _FLOW_TO_RECOMMENDED_ACTION.get(fallback_flow) or "login"

    if primary.stage == "abandoned":
        recommended_action = None
        recommended_label = ""
    else:
        recommended_label = _ACTION_RESUME_LABELS.get(recommended_action or "", "我已完成验证，继续登录")
    summary = _build_summary(
        flow=overall_flow,
        stage=primary.stage,
        needs_manual=primary.needs_manual,
        recommended_label=recommended_label,
    )

    return BrowserPageState(
        running=True,
        profile_id=profile_id,
        account_id=account_id,
        tab_count=len(classified),
        active_url=primary.url,
        active_title=primary.title,
        flow=overall_flow,
        flow_label=FLOW_LABELS.get(overall_flow, overall_flow),
        stage=primary.stage,
        stage_label=STAGE_LABELS.get(primary.stage, primary.stage),
        needs_manual=primary.needs_manual,
        can_auto_resume=primary.can_auto_resume,
        recommended_action=recommended_action,
        recommended_label=recommended_label,
        summary=summary,
        last_action=last_action,
        tabs=[item.to_dict() for item in classified],
        active_tab_id=primary.tab_id,
    )


def fetch_cdp_tabs(port: int | None, *, timeout: float = 0.8) -> list[PageTabSnapshot] | None:
    """经 Chromium 本地 CDP `/json/list` 毫秒级只读获取全部页面标签，零锁竞争。"""
    if not port or port <= 0:
        return None
    url = f"http://127.0.0.1:{int(port)}/json/list"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        entries = json.loads(raw)
        if not isinstance(entries, list):
            return None
    except Exception as exc:
        logger.debug("[page_inspector] 读取 CDP /json/list 失败 (port=%s): %s", port, exc)
        return None

    tabs: list[PageTabSnapshot] = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        if entry.get("type") != "page":
            continue
        tab_url = str(entry.get("url") or "").strip()
        # 跳过 DevTools / 扩展后台页
        if tab_url.startswith(("devtools://", "chrome-extension://")):
            continue
        tabs.append(
            PageTabSnapshot(
                tab_id=str(entry.get("id") or f"cdp-{idx}"),
                url=tab_url,
                title=str(entry.get("title") or "").strip(),
                is_active=(idx == 0),
            )
        )
    return tabs


def _fallback_tabs_from_page(page) -> list[PageTabSnapshot]:
    """无 CDP 端口时（如单测 fake page），从 page 对象尽力提取标签快照。"""
    if page is None:
        return []
    tabs: list[PageTabSnapshot] = []
    seen_ids: set[str] = set()
    raw_tabs: list[Any] = []
    if hasattr(page, "get_tabs"):
        try:
            raw_tabs = list(page.get_tabs() or [])
        except Exception:
            raw_tabs = []
    if not raw_tabs:
        raw_tabs = [page]

    for idx, tab in enumerate(raw_tabs):
        try:
            tab_id = str(getattr(tab, "tab_id", "") or f"tab-{idx}")
            if tab_id in seen_ids:
                continue
            seen_ids.add(tab_id)
            tab_url = str(getattr(tab, "url", "") or "").strip()
            tab_title = str(getattr(tab, "title", "") or "").strip()
            tabs.append(
                PageTabSnapshot(
                    tab_id=tab_id,
                    url=tab_url,
                    title=tab_title,
                    is_active=(idx == 0),
                )
            )
        except Exception:
            continue
    return tabs


def inspect_browser_instance(
    *,
    profile_id: int | None,
    account_id: int | None,
    port: int | None,
    page: Any = None,
    last_action: str = "",
    running: bool = True,
    browser_state: str = "",
) -> BrowserPageState:
    """对单个浏览器实例执行实时页面与流程识别。"""
    if not running:
        if profile_id is not None:
            clear_guide_form_runtime(profile_id)
        return classify_browser_tabs(
            [],
            profile_id=profile_id,
            account_id=account_id,
            last_action=last_action,
            running=False,
        )
    tabs = fetch_cdp_tabs(port)
    if tabs is None:
        tabs = _fallback_tabs_from_page(page)
    state = classify_browser_tabs(
        tabs,
        profile_id=profile_id,
        account_id=account_id,
        last_action=last_action,
        running=True,
    )
    can_inspect_form = (
        port
        and browser_state in ("waiting_manual", "idle")
        and state.stage not in ("abandoned", "recaptcha", "manual_verify")
    )
    if can_inspect_form:
        state = replace(
            state,
            guide_form=inspect_guide_form(
                port,
                profile_id=profile_id,
                target_id=state.active_tab_id,
                last_action=last_action,
                browser_state=browser_state,
            ),
        )
    elif running and profile_id is not None:
        # 离开表单页面、进入 busy 或人工验证关卡时立即丢弃停顿签名，
        # 防止之后回到同一页面直接命中旧时间戳。
        clear_guide_form_runtime(profile_id)
    return state
