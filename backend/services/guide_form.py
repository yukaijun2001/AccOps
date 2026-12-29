"""自动流程卡住时的结构化补填表单。

该模块只在自动化进入 ``waiting_manual`` 或页面明显停顿时通过 CDP
读取当前 DOM，并把仍为空的可见输入控件转换为供前端展示的字段元数据。
它不会回传页面中已有的值；用户提交的值只写入当前页面，不入库、不记日志。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

logger = logging.getLogger(__name__)

GUIDE_FORM_STALL_SECONDS = 6.0
GUIDE_FORM_MAX_FIELDS = 20
GUIDE_FORM_MAX_VALUE_LENGTH = 4096

_stage_cache_lock = threading.Lock()
_stage_cache: dict[tuple[int | None, str], tuple[str, float]] = {}
_profile_locks_guard = threading.Lock()
_profile_locks: dict[int, threading.RLock] = {}


class GuideFormError(RuntimeError):
    """可直接映射为 API 错误的安全异常，不携带用户输入值。"""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        status_code: int = 400,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def guide_form_lock(profile_id: int) -> threading.RLock:
    """同一 profile 的表单提交与人工键鼠输入共用串行锁。"""
    pid = int(profile_id)
    with _profile_locks_guard:
        lock = _profile_locks.get(pid)
        if lock is None:
            lock = threading.RLock()
            _profile_locks[pid] = lock
        return lock


def clear_guide_form_runtime(profile_id: int | None = None) -> None:
    """清理短时驻留的停顿检测状态（浏览器停止/重建时调用）。"""
    with _stage_cache_lock:
        if profile_id is None:
            _stage_cache.clear()
        else:
            stale = [key for key in _stage_cache if key[0] == int(profile_id)]
            for key in stale:
                _stage_cache.pop(key, None)


def _is_form_stuck(
    profile_id: int | None,
    target_id: str,
    step_key: str,
    browser_state: str,
) -> bool:
    cache_profile = int(profile_id) if profile_id is not None else None
    if browser_state != "" and browser_state != "idle":
        # waiting_manual 不需要停顿计时；busy/其他状态必须从零开始，
        # 防止重新回到 idle 时继承旧页面的稳定时长。
        clear_guide_form_runtime(cache_profile)
        return browser_state == "waiting_manual"
    now = time.monotonic()
    cache_key = (cache_profile, target_id)
    with _stage_cache_lock:
        # 每个 profile 只保留当前目标的计时；离开旧目标后再次返回也必须
        # 从零开始，不能直接命中离开前留下的时间戳。
        stale_targets = [
            key
            for key in _stage_cache
            if key[0] == cache_profile and key != cache_key
        ]
        for key in stale_targets:
            _stage_cache.pop(key, None)
        previous = _stage_cache.get(cache_key)
        if previous is None or previous[0] != step_key:
            _stage_cache[cache_key] = (step_key, now)
            return False
        stable_for = now - previous[1]
    return stable_for >= GUIDE_FORM_STALL_SECONDS


_FORM_DOM_RUNTIME_JS = r"""
const MAX_FIELDS = 20;
const clean = (value) => String(value || "").replace(/\s+/g, " ").trim();
const norm = (value) => clean(value).toLocaleLowerCase();

const hashText = (value) => {
  const text = String(value || "");
  let h1 = 0xdeadbeef;
  let h2 = 0x41c6ce57;
  for (let index = 0; index < text.length; index += 1) {
    const code = text.charCodeAt(index);
    h1 = Math.imul(h1 ^ code, 2654435761);
    h2 = Math.imul(h2 ^ code, 1597334677);
  }
  return `${(h1 >>> 0).toString(16).padStart(8, "0")}${(h2 >>> 0).toString(16).padStart(8, "0")}`;
};

const deepElements = (selector, root = document) => {
  const found = [];
  const visit = (scope) => {
    if (!scope || typeof scope.querySelectorAll !== "function") return;
    for (const node of scope.querySelectorAll("*")) {
      if (node.shadowRoot) visit(node.shadowRoot);
    }
    for (const frame of scope.querySelectorAll("iframe")) {
      try {
        if (frame.contentDocument) visit(frame.contentDocument);
      } catch (_) {
        // 跨域 iframe 不可读取，交给对应的独立 CDP target。
      }
    }
    for (const node of scope.querySelectorAll(selector)) found.push(node);
  };
  visit(root);
  return [...new Set(found)];
};

const closestDeep = (node, selector) => {
  let current = node;
  while (current) {
    if (typeof current.matches === "function" && current.matches(selector)) return current;
    if (current.parentElement) {
      current = current.parentElement;
      continue;
    }
    const root = current.getRootNode && current.getRootNode();
    if (root && root.host) {
      current = root.host;
      continue;
    }
    try {
      current = root && root.defaultView && root.defaultView.frameElement ? root.defaultView.frameElement : null;
    } catch (_) {
      current = null;
    }
  }
  return null;
};

const isVisible = (el) => {
  if (!el || typeof el.getBoundingClientRect !== "function") return false;
  const style = getComputedStyle(el);
  if (style.display === "none" || style.visibility === "hidden" || Number(style.opacity) === 0) return false;
  const rect = el.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) return false;
  const root = el.getRootNode && el.getRootNode();
  if (root && root.defaultView && root.defaultView.frameElement) {
    return isVisible(root.defaultView.frameElement);
  }
  return true;
};

const textOfIds = (ids, doc) => clean(String(ids || "").split(/\s+/).map((id) => {
  const node = (doc || document).getElementById(id);
  return node ? node.textContent : "";
}).join(" "));

const labelFor = (el) => {
  const parts = [];
  const aria = clean(el.getAttribute("aria-label"));
  if (aria) parts.push(aria);
  const labelledBy = textOfIds(el.getAttribute("aria-labelledby"), el.ownerDocument);
  if (labelledBy) parts.push(labelledBy);
  if (el.labels) {
    for (const label of el.labels) parts.push(clean(label.textContent));
  }
  const wrapping = closestDeep(el, "label");
  if (wrapping) parts.push(clean(wrapping.textContent));
  const placeholder = clean(el.getAttribute("placeholder"));
  if (placeholder) parts.push(placeholder);
  const title = clean(el.getAttribute("title"));
  if (title) parts.push(title);
  return clean([...new Set(parts.filter(Boolean))].join(" / ")).slice(0, 180);
};

const isCaptchaField = (el) => {
  const marker = norm([
    el.getAttribute("name"),
    el.id,
    el.getAttribute("autocomplete"),
    el.getAttribute("data-sitekey"),
  ].join(" "));
  return /(?:recaptcha|hcaptcha|turnstile|captcha-response|g-recaptcha)/.test(marker)
    || !!closestDeep(el, '[data-sitekey], iframe[src*="recaptcha"], iframe[src*="hcaptcha"]');
};

const isExcludedField = (el) => {
  const tag = el.tagName.toLowerCase();
  const type = norm(el.getAttribute("type"));
  if (tag === "input" && ["hidden", "button", "submit", "reset", "image", "file", "radio", "checkbox", "search"].includes(type)) return true;
  if (el.disabled || el.readOnly) return true;
  if (el.getAttribute("role") === "searchbox" || norm(el.getAttribute("name")) === "q") return true;
  if (closestDeep(el, '[role="search"], form[role="search"]')) return true;
  if (isCaptchaField(el)) return true;
  return false;
};

const hasValue = (el) => {
  const tag = el.tagName.toLowerCase();
  if (tag === "select") {
    if (!el.options || el.selectedIndex < 0) return false;
    const selected = el.options[el.selectedIndex];
    if (!selected.value || selected.disabled) return false;
    return !/^(?:select|choose|请选择|選択|선택)/i.test(clean(selected.textContent));
  }
  if (el.getAttribute("contenteditable") === "true") return !!clean(el.innerText);
  return !!clean(el.value);
};

const optionalLabel = /(?:\boptional\b|not required|可选|非必填|任意|任意入力|선택\s*사항|opcional|facultativo|facultatif|optionnel|freiwillig|optioneel|необязательно)/i;
const submitWords = /(?:next|continue|submit|verify|confirm|save|done|finish|下一步|继续|提交|验证|确认|保存|完成|siguiente|continuar|enviar|suivant|continuer|envoyer|confirmer|weiter|bestätigen|absenden|volgende|bevestigen|próximo|confirmar|далее|продолжить|подтвердить|отправить|次へ|続行|確認|계속|다음|제출|확인)/i;
const submitExcluded = /(?:cancel|back|close|skip|not now|取消|返回|关闭|跳过|暂不|atrás|cancelar|cerrar|précédent|annuler|retour|fermer|zurück|abbrechen|schließen|terug|annuleren|sluiten|назад|отмена|закрыть|戻る|閉じる|취소|닫기|뒤로)/i;
const buttonText = (el) => clean(el.innerText || el.value || el.getAttribute("aria-label"));

const buildFieldMeta = (el, index) => {
  const tag = el.tagName.toLowerCase();
  const type = tag === "input" ? (norm(el.getAttribute("type")) || "text") : tag;
  const label = labelFor(el).slice(0, 180);
  const ariaRequired = el.getAttribute("aria-required");
  const requiredExplicit = el.required === true || ariaRequired === "true";
  const requiredDeclared = el.required === true || el.hasAttribute("required") || ariaRequired !== null;
  const optionalHint = optionalLabel.test(label) || ariaRequired === "false";
  const optionMap = new Map();
  if (tag === "select") {
    for (const option of [...el.options]) {
      const value = clean(option.value);
      if (option.disabled || !value || optionMap.has(value)) continue;
      optionMap.set(value, {
        value: String(option.value).slice(0, 200),
        label: clean(option.textContent).slice(0, 160),
      });
      if (optionMap.size >= 80) break;
    }
  }
  const options = [...optionMap.values()];
  const meta = {
    key: `f${index + 1}`,
    tag,
    type,
    autocomplete: clean(el.getAttribute("autocomplete")).slice(0, 80),
    inputmode: clean(el.getAttribute("inputmode")).slice(0, 32),
    name: clean(el.getAttribute("name") || el.id).slice(0, 100),
    label,
    placeholder: clean(el.getAttribute("placeholder")).slice(0, 120),
    required: requiredExplicit,
    required_explicit: requiredExplicit,
    required_declared: requiredDeclared,
    optional_hint: optionalHint,
    max_length: Number(el.getAttribute("maxlength")) || 0,
    has_value: hasValue(el),
    options,
  };
  const matchSource = [
    meta.key,
    meta.tag,
    meta.type,
    meta.autocomplete,
    meta.inputmode,
    meta.name,
    meta.label,
    meta.placeholder,
    meta.required_explicit,
    meta.required_declared,
    meta.optional_hint,
    meta.max_length,
    meta.options,
  ];
  return { ...meta, match_signature: hashText(JSON.stringify(matchSource)) };
};

const elementInSurface = (el, surface) => {
  if (!surface) return true;
  return el === surface || surface.contains(el) || closestDeep(el, 'form, dialog, [role="dialog"]') === surface;
};

const resolveButtonSelection = (surface) => {
  const candidates = deepElements('button, input[type="submit"]')
    .filter((el) => isVisible(el) && elementInSurface(el, surface));
  const actionable = candidates.filter((el) => !submitExcluded.test(buttonText(el)));
  const selected = actionable.find((el) => submitWords.test(buttonText(el)))
    || actionable.find((el) => norm(el.getAttribute("type")) === "submit")
    || (actionable.length === 1 ? actionable[0] : null);
  const index = selected ? actionable.indexOf(selected) : -1;
  const label = selected ? buttonText(selected).slice(0, 80) : "";
  const signature = selected
    ? hashText(JSON.stringify([
        index,
        actionable.length,
        label,
        selected.tagName.toLowerCase(),
        norm(selected.getAttribute("type")),
      ]))
    : "";
  return { selected, actionable, index, label, signature };
};

const formSignature = (form, index) => form
  ? hashText(JSON.stringify([
      index,
      clean(form.id).slice(0, 120),
      clean(form.getAttribute("name")).slice(0, 120),
      clean(form.getAttribute("action")).slice(0, 240),
    ]))
  : "";

const hasVisibleCaptcha = () => !!deepElements('iframe[src*="recaptcha"], iframe[src*="hcaptcha"], [data-sitekey], .g-recaptcha')
  .find((el) => isVisible(el) && !closestDeep(el, '.grecaptcha-badge, [class*="grecaptcha-badge"]'));

const documentId = () => String(Math.floor(Number(performance.timeOrigin || 0))).slice(0, 32);

const resolveFormContext = () => {
  const fieldElements = deepElements('input, textarea, select, [contenteditable="true"]')
    .filter((el) => isVisible(el) && !isExcludedField(el));
  const missingElements = fieldElements.filter((el) => !hasValue(el)).slice(0, MAX_FIELDS);
  if (!missingElements.length) {
    return {
      fields: [],
      surface: null,
      surfaceForm: null,
      buttons: { selected: null, actionable: [], index: -1, label: "", signature: "" },
      formIndex: -1,
      formSignature: "",
      heading: clean(document.title).slice(0, 180),
      pageText: "",
    };
  }

  const rootCandidates = deepElements('form, dialog, [role="dialog"]')
    .filter((root) => isVisible(root) && missingElements.some((el) => elementInSurface(el, root)));
  const countScore = (root) => {
    const inside = missingElements.filter((el) => elementInSurface(el, root));
    const requiredCount = inside.filter((el) => el.required === true || el.getAttribute("aria-required") === "true").length;
    const modalBonus = root.matches?.('[role="dialog"], dialog') ? 4 : 0;
    return inside.length * 2 + requiredCount + modalBonus;
  };
  let surface = null;
  for (const root of rootCandidates) {
    if (!surface || countScore(root) > countScore(surface)) surface = root;
  }
  const fields = missingElements.filter((el) => elementInSurface(el, surface)).slice(0, MAX_FIELDS);
  const surfaceForm = fields.map((el) => closestDeep(el, "form")).find(Boolean)
    || (surface && surface.matches?.("form") ? surface : null);
  const allForms = deepElements("form");
  const formIndex = surfaceForm ? allForms.indexOf(surfaceForm) : -1;
  const buttons = resolveButtonSelection(surface);
  const headingNode = surface && (surface.querySelector?.('h1,h2,h3,[role="heading"],[aria-label]') || surface);
  const heading = clean(
    (headingNode && (headingNode.getAttribute?.("aria-label") || headingNode.querySelector?.('h1,h2,h3,[role="heading"]')?.textContent || headingNode.textContent))
    || document.title
    || ""
  ).slice(0, 180);
  const pageText = clean((surface || document.body).innerText || document.body.innerText || "").slice(0, 6000);
  return {
    fields,
    surface,
    surfaceForm,
    buttons,
    formIndex,
    formSignature: formSignature(surfaceForm, formIndex),
    heading,
    pageText,
  };
};
"""

_INSPECT_DOM_JS = (
    "(() => {\n"
    + _FORM_DOM_RUNTIME_JS
    + r"""
  const context = resolveFormContext();
  const captchaVisible = hasVisibleCaptcha();
  return {
    has_captcha: captchaVisible,
    fields: context.fields.map((el, index) => buildFieldMeta(el, index)),
    heading: context.heading,
    page_text: context.pageText,
    submit_label: context.buttons.label,
    submit_signature: context.buttons.signature,
    submit_index: context.buttons.index,
    submit_candidate_count: context.buttons.actionable.length,
    form_index: context.formIndex,
    form_signature: context.formSignature,
    document_id: documentId(),
  };
})()
"""
)


_SUBMIT_FORM_JS = (
    "(async (payload) => {\n"
    + _FORM_DOM_RUNTIME_JS
    + r"""
  const context = resolveFormContext();
  const initialSurface = context.surface;
  const initialForm = context.surfaceForm;
  const initialButton = context.buttons.selected;
  const currentFields = context.fields.map((el, index) => buildFieldMeta(el, index));
  const currentKeys = currentFields.map((field) => field.key);
  const currentSignatures = currentFields.map((field) => field.match_signature);
  if (
    JSON.stringify(currentKeys) !== JSON.stringify(payload.field_keys)
    || JSON.stringify(currentSignatures) !== JSON.stringify(payload.field_signatures)
    || context.buttons.signature !== payload.submit_signature
    || context.formSignature !== payload.form_signature
  ) {
    return { ok: false, code: "stale_step" };
  }
  for (const key of payload.field_keys) {
    const supplied = Object.prototype.hasOwnProperty.call(payload.values, key);
    const required = !!payload.required[key];
    if (!supplied && required) return { ok: false, code: "missing_required", field: key };
  }

  const byKey = new Map(context.fields.map((el, index) => [`f${index + 1}`, el]));
  const setNativeValue = (el, value) => {
    const tag = el.tagName.toLowerCase();
    if (tag === "select") {
      const wanted = norm(value);
      const option = [...el.options].find((item) => {
        return norm(item.value) === wanted || norm(item.textContent) === wanted;
      });
      if (!option) return false;
      el.value = option.value;
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
      return true;
    }
    if (el.getAttribute("contenteditable") === "true") {
      el.focus();
      el.innerText = String(value);
      el.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText" }));
      return true;
    }
    const proto = tag === "textarea" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
    if (!setter) return false;
    el.focus();
    setter.call(el, String(value));
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    el.dispatchEvent(new Event("blur", { bubbles: true }));
    return true;
  };

  for (const key of Object.keys(payload.values)) {
    const el = byKey.get(key);
    if (!el) continue;
    if (!setNativeValue(el, payload.values[key])) {
      return { ok: false, code: "invalid_value", field: key };
    }
  }
  // 给由 input/change/blur 排队的微任务与零延时重渲染一个结算机会，
  // 之后只允许使用刚才捕获的原始节点，绝不回退到全页搜索。
  await new Promise((resolve) => setTimeout(resolve, 0));
  const initialAlive = () => {
    for (const element of [initialSurface, initialForm, initialButton]) {
      if (element && !element.isConnected) return false;
    }
    for (const element of [initialSurface, initialButton]) {
      if (element && !isVisible(element)) return false;
    }
    return true;
  };
  if (!initialAlive()) return { ok: false, code: "stale_step" };
  if (!payload.submit) return { ok: true, submitted: false };

  if (initialButton) {
    let button = initialButton;
    for (let attempt = 0; attempt < 20 && button.disabled; attempt += 1) {
      if (!initialAlive()) return { ok: false, code: "stale_step" };
      await new Promise((resolve) => setTimeout(resolve, 75));
      if (!initialAlive()) return { ok: false, code: "stale_step" };
      button = initialButton;
    }
    if (button.disabled) return { ok: false, code: "submit_unavailable" };
    setTimeout(() => {
      if (initialAlive()) initialButton.click();
    }, 0);
    return { ok: true, submitted: true };
  }

  // 只有初始确实没有按钮时，才允许在仍存活的原 surface 内等待延迟按钮。
  // 无 surface 时不得退化为跨页面搜索，以免点到新页面上的无关按钮。
  if (!initialSurface) {
    const form = initialForm;
    if (form && typeof form.requestSubmit === "function") {
      setTimeout(() => {
        if (initialAlive()) form.requestSubmit();
      }, 0);
      return { ok: true, submitted: true };
    }
    return { ok: false, code: "submit_unavailable" };
  }

  let lateButton = null;
  for (let attempt = 0; attempt < 20 && !lateButton; attempt += 1) {
    if (!initialAlive()) return { ok: false, code: "stale_step" };
    lateButton = resolveButtonSelection(initialSurface).selected;
    if (!lateButton && attempt < 19) {
      await new Promise((resolve) => setTimeout(resolve, 75));
    }
  }
  if (lateButton) {
    for (let attempt = 0; attempt < 20 && lateButton.disabled; attempt += 1) {
      if (!initialAlive() || !lateButton.isConnected || !isVisible(lateButton)) {
        return { ok: false, code: "stale_step" };
      }
      await new Promise((resolve) => setTimeout(resolve, 75));
    }
    if (!initialAlive() || !lateButton.isConnected || !isVisible(lateButton)) {
      return { ok: false, code: "stale_step" };
    }
    if (!lateButton.disabled) {
      setTimeout(() => {
        if (
          initialAlive()
          && lateButton.isConnected
          && isVisible(lateButton)
        ) {
          lateButton.click();
        }
      }, 0);
      return { ok: true, submitted: true };
    }
  }

  const form = initialForm;
  if (form && typeof form.requestSubmit === "function") {
    setTimeout(() => {
      if (initialAlive()) form.requestSubmit();
    }, 0);
    return { ok: true, submitted: true };
  }
  return { ok: false, code: "submit_unavailable" };
})(__PAYLOAD__)
"""
)


@dataclass(frozen=True)
class _Target:
    target_id: str
    url: str
    websocket_url: str


def _fetch_targets(port: int) -> list[_Target]:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{int(port)}/json/list",
            timeout=0.8,
        ) as response:
            entries = json.loads(response.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        logger.debug("[guide-form] 读取 CDP 目标列表失败: %s", exc)
        return []
    if not isinstance(entries, list):
        return []
    targets: list[_Target] = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("type") != "page":
            continue
        url = str(entry.get("url") or "").strip()
        ws_url = str(entry.get("webSocketDebuggerUrl") or "").strip()
        target_id = str(entry.get("id") or "").strip()
        if not target_id or not ws_url.startswith(("ws://127.0.0.1:", "wss://127.0.0.1:")):
            continue
        if url.startswith(("devtools://", "chrome-extension://")):
            continue
        targets.append(_Target(target_id=target_id, url=url, websocket_url=ws_url))
    return targets


def _select_target(
    port: int,
    *,
    target_id: str = "",
    last_action: str = "",
) -> _Target | None:
    targets = _fetch_targets(port)
    if not targets:
        return None
    if target_id:
        for target in targets:
            if target.target_id == target_id:
                return target
    # 延迟导入避免 page_inspector -> guide_form -> page_inspector 的顶层循环。
    from services.page_inspector import PageTabSnapshot, select_primary_tab

    by_id = {target.target_id: target for target in targets}
    primary = select_primary_tab(
        [
            PageTabSnapshot(
                tab_id=target.target_id,
                url=target.url,
                title="",
                is_active=(index == 0),
            )
            for index, target in enumerate(targets)
        ],
        last_action=last_action,
    )
    return by_id.get(primary.tab_id) if primary else None


def _evaluate_expression(
    websocket_url: str,
    expression: str,
    *,
    await_promise: bool = False,
    timeout: float = 4.0,
) -> Any:
    with connect(
        websocket_url,
        max_size=8 * 1024 * 1024,
        open_timeout=timeout,
        close_timeout=0.5,
    ) as websocket:
        websocket.send(
            json.dumps(
                {
                    "id": 1,
                    "method": "Runtime.evaluate",
                    "params": {
                        "expression": expression,
                        "returnByValue": True,
                        "awaitPromise": await_promise,
                    },
                },
                separators=(",", ":"),
            )
        )
        while True:
            message = json.loads(websocket.recv(timeout=timeout))
            if message.get("id") != 1:
                continue
            if message.get("error"):
                raise RuntimeError("CDP Runtime.evaluate 失败")
            result = message.get("result") or {}
            if result.get("exceptionDetails"):
                raise RuntimeError("页面表单识别表达式执行失败")
            remote = result.get("result") or {}
            return remote.get("value")


def _normalized_text(value: Any) -> str:
    return " ".join(str(value or "").casefold().split())


def _field_kind(field: dict[str, Any]) -> str:
    field_type = _normalized_text(field.get("type"))
    autocomplete = _normalized_text(field.get("autocomplete"))
    name = _normalized_text(field.get("name"))
    label = _normalized_text(
        f"{field.get('label', '')} {field.get('placeholder', '')}"
    )
    hint = f"{name} {autocomplete} {label}"
    max_length = int(field.get("max_length") or 0)

    if field_type == "password" or "password" in autocomplete or any(
        word in hint
        for word in (
            "password",
            "密码",
            "密碼",
            "パスワード",
            "비밀번호",
            "contrasena",
            "mot de passe",
            "passwort",
            "kennwort",
            "wachtwoord",
            "senha",
            "пароль",
        )
    ):
        return "password"
    if "tel" in autocomplete or field_type == "tel" or any(
        word in hint
        for word in (
            "phone",
            "mobile",
            "手机",
            "手機",
            "電話",
            "电话",
            "電話番号",
            "휴대폰",
            "전화",
            "teléfono",
            "telefono",
            "téléphone",
            "telephone",
            "telefon",
            "telefoon",
            "телефон",
        )
    ):
        return "phone"
    if field_type == "email" or "email" in autocomplete or any(
        word in hint
        for word in (
            "e-mail",
            "email",
            "邮箱",
            "郵箱",
            "メール",
            "이메일",
            "correo",
            "courriel",
            "epost",
            "e-post",
            "почта",
            "эл. почта",
        )
    ):
        recovery_words = (
            "recovery",
            "backup",
            "辅助",
            "恢复邮箱",
            "復舊",
            "恢复",
            "予備",
            "복구",
            "recuperación",
            "récupération",
            "wiederherstellung",
            "herstel",
            "восстанов",
        )
        return "recovery_email" if any(word in hint for word in recovery_words) else "email"
    if any(
        word in hint
        for word in (
            "birthday",
            "birth date",
            "date of birth",
            "birthday day",
            "birthday month",
            "birthday year",
            "出生日期",
            "生日",
            "生年月日",
            "생년월일",
            "fecha de nacimiento",
            "date de naissance",
            "geburtsdatum",
            "geboortedatum",
            "дата рождения",
        )
    ):
        return "birthday"
    otp_words = (
        "one-time-code",
        "totp",
        "otp",
        "verification code",
        "security code",
        "验证码",
        "驗證碼",
        "認証コード",
        "確認コード",
        "인증 코드",
        "código de verificación",
        "código de seguridad",
        "code de vérification",
        "code de sécurité",
        "bestätigungscode",
        "sicherheitscode",
        "verificatiecode",
        "bevestigingscode",
        "код подтверждения",
        "код безопасности",
    )
    if (
        "one-time-code" in autocomplete
        or any(word in hint for word in otp_words)
        or (
            field.get("inputmode") == "numeric"
            and 4 <= max_length <= 8
            and field.get("tag") == "input"
        )
    ):
        return "otp"
    if any(
        word in hint
        for word in (
            "address",
            "postal",
            "zip code",
            "postcode",
            "state/province",
            "province",
            "city",
            "country/region",
            "地址",
            "邮政编码",
            "州/省",
            "城市",
            "国/地区",
            "住所",
            "郵便番号",
            "都道府県",
            "市区町村",
            "주소",
            "우편번호",
            "dirección",
            "direccion",
            "código postal",
            "codigo postal",
            "adresse",
            "adres",
            "anschrift",
            "région",
            "región",
            "regio",
            "ville",
            "stadt",
            "stad",
            "город",
            "область",
            "индекс",
            "адрес",
            "почтовый индекс",
        )
    ):
        return "address"
    if any(
        word in hint
        for word in (
            "full name",
            "first name",
            "last name",
            "given name",
            "family name",
            "姓名",
            "名",
            "姓",
            "名前",
            "이름",
            "성명",
            "nombre",
            "apellido",
            "nom",
            "prénom",
            "prenom",
            "vorname",
            "nachname",
            "naam",
            "voornaam",
            "achternaam",
            "имя",
            "фамилия",
        )
    ):
        return "name"
    return "text"


_NON_AUTH_CLASSIFIED_KINDS = {
    "card_number",
    "card_security_code",
    "card_expiry",
    "cardholder_name",
    "ssn",
    "passport",
    "national_id",
    "tax_id",
    "bank_account",
}

# 有效期控件常为月份/年份选择框，不适合按密码框遮蔽；保留 card_expiry
# 的语义分类与步骤标签，但不纳入需要遮蔽的敏感字段集合。
_NON_AUTH_SENSITIVE_KINDS = _NON_AUTH_CLASSIFIED_KINDS - {"card_expiry"}


def _classified_field_kind(field: dict[str, Any], semantic_kind: str) -> str:
    """识别支付、证件与税务字段语义。

    ``card_expiry`` 仅用于字段类型与步骤标签；是否遮蔽由
    ``_NON_AUTH_SENSITIVE_KINDS`` 单独决定。先判断支付/证件语义，
    避免 ``Card security code`` 被 OTP 的 ``security code`` 关键词
    抢先识别；认证类型仍由 ``_field_kind`` 保留为 password / otp。
    """
    autocomplete = _normalized_text(field.get("autocomplete"))
    name = _normalized_text(field.get("name"))
    label = _normalized_text(f"{field.get('label', '')} {field.get('placeholder', '')}")
    hint = f"{name} {autocomplete} {label}"

    def matches(pattern: str) -> bool:
        return re.search(pattern, hint, flags=re.IGNORECASE) is not None

    card_context = matches(
        r"(?:^|[^a-z])(?:card|credit[ _-]+card|debit[ _-]+card|payment[ _-]+card)(?:[^a-z]|$)"
    ) or any(word in hint for word in ("卡", "카드", "tarjeta", "carte", "karte", "карт"))
    security_code_term = matches(
        r"(?:security|verification)[ _-]*code"
    ) or any(
        word in hint
        for word in (
            "安全码",
            "セキュリティコード",
            "보안 코드",
            "código de seguridad",
            "code de sécurité",
            "kartenprüfnummer",
        )
    )
    if (
        "cc-csc" in autocomplete
        or matches(r"(?:^|[^a-z0-9])(?:cvc|cvv|csc)(?:[^a-z0-9]|$)")
        or (card_context and security_code_term)
        or any(
            word in hint
            for word in (
                "安全码",
                "卡片安全码",
                "信用卡安全码",
                "卡背面",
                "カードセキュリティコード",
                "카드 보안 코드",
                "código de seguridad de la tarjeta",
                "code de sécurité de la carte",
                "kartenprüfnummer",
            )
        )
    ):
        return "card_security_code"
    if (
        "cc-number" in autocomplete
        or (
            card_context
            and matches(r"(?:^|[^a-z])(?:number|no|num)(?:[^a-z]|$)")
        )
        or any(
            word in hint
            for word in (
                "卡号",
                "信用卡号",
                "银行卡号",
                "カード番号",
                "카드 번호",
                "número de tarjeta",
                "numero de tarjeta",
                "numéro de carte",
                "kartennummer",
                "номер карты",
            )
        )
    ):
        return "card_number"
    if "cc-exp" in autocomplete or (
        card_context and matches(r"(?:expiry|expiration|(?:^|[^a-z])exp(?:[^a-z]|$))")
    ):
        return "card_expiry"
    if (
        "cc-name" in autocomplete
        or matches(r"(?:cardholder|card holder|name on card)")
        or (
            card_context
            and matches(r"(?:^|[^a-z])(?:name|holder)(?:[^a-z]|$)")
        )
    ):
        return "cardholder_name"
    if (
        matches(r"(?:^|[^a-z0-9])(?:ssn|social security)(?:[^a-z0-9]|$)")
        or any(word in hint for word in ("社会安全号码", "社会保障番号", "社会保険番号"))
    ):
        return "ssn"
    if (
        matches(r"(?:^|[^a-z0-9])passport(?:[^a-z0-9]|$)")
        or any(word in hint for word in ("护照", "護照", "パスポート", "여권", "pasaporte", "passeport", "паспорт"))
    ):
        return "passport"
    tax_identifier_term = (
        matches(r"(?:tax|taxpayer)[ _-]*(?:id|identification|number|no|code)")
        or matches(r"(?:^|[^a-z0-9])(?:tin|itin|ein)(?:[^a-z0-9]|$)")
        or any(
            word in hint
            for word in (
                "税号",
                "纳税人识别号",
                "税務番号",
                "納税者番号",
                "세금 번호",
                "납세자 번호",
                "identificación fiscal",
                "numéro fiscal",
                "steuer-id",
                "steuernummer",
                "fiscaal nummer",
                "налоговый номер",
                "инн",
            )
        )
    )
    if not tax_identifier_term and (
        matches(r"(?:national|identity|identification|personal)[ _-]*(?:id|identity|identification|card|number)")
        or matches(r"(?<!taxpayer )(?<!tax )id (?:card|number)")
        or matches(r"(?:identity card)")
        or any(
            word in hint
            for word in (
                "身份证",
                "身分證",
                "居民身份证",
                "国民身份证",
                "個人番号",
                "マイナンバー",
                "주민등록번호",
                "신분증",
                "documento nacional",
                "carte nationale",
                "carte d'identité",
                "identiteitskaart",
                "личное удостоверение",
            )
        )
    ):
        return "national_id"
    if tax_identifier_term:
        return "tax_id"
    if (
        matches(r"(?:bank|account)[ _-]*(?:account|number|no)")
        or matches(r"(?:^|[^a-z0-9])(?:iban|bic|swift)(?:[^a-z0-9]|$)")
        or any(
            word in hint
            for word in (
                "银行账号",
                "銀行口座",
                "口座番号",
                "계좌번호",
                "cuenta bancaria",
                "compte bancaire",
                "bankverbindung",
                "банковский счет",
            )
        )
    ):
        return "bank_account"
    if semantic_kind in ("password", "otp"):
        return semantic_kind
    return ""


_STEP_LABELS = {
    "otp": "2FA 验证码",
    "password": "密码",
    "phone": "手机号",
    "birthday": "出生日期",
    "address": "地址",
    "name": "姓名",
    "recovery_email": "辅助邮箱",
    "email": "邮箱",
    "card_number": "银行卡号",
    "card_security_code": "银行卡安全码",
    "card_expiry": "银行卡有效期",
    "cardholder_name": "持卡人姓名",
    "ssn": "社会安全号码",
    "passport": "护照号码",
    "national_id": "身份证件号码",
    "tax_id": "税务号码",
    "bank_account": "银行账户",
    "text": "补充信息",
}

_OPTIONAL_FIELD_WORDS = (
    "optional",
    "not required",
    "可选",
    "非必填",
    "任意",
    "任意入力",
    "선택 사항",
    "opcional",
    "facultativo",
    "facultatif",
    "optionnel",
    "freiwillig",
    "optioneel",
    "необязательно",
)


def analyze_form_snapshot(
    snapshot: dict[str, Any],
    *,
    page_url: str,
    browser_state: str = "waiting_manual",
    profile_id: int | None = None,
    target_id: str = "",
) -> dict[str, Any] | None:
    """把 CDP 读取结果整理成前端可展示、且不包含值的表单描述。"""
    if not isinstance(snapshot, dict) or snapshot.get("has_captcha"):
        clear_guide_form_runtime(profile_id)
        return None
    raw_fields = snapshot.get("fields")
    if not isinstance(raw_fields, list):
        clear_guide_form_runtime(profile_id)
        return None
    prepared_fields: list[dict[str, Any]] = []
    for raw in raw_fields[:GUIDE_FORM_MAX_FIELDS]:
        if not isinstance(raw, dict) or raw.get("has_value"):
            continue
        key = str(raw.get("key") or "").strip()
        if not key or any(item["key"] == key for item in prepared_fields):
            continue
        label = str(raw.get("label") or raw.get("placeholder") or "").strip()[:180]
        base_kind = _field_kind(raw)
        heading = str(snapshot.get("heading") or "").strip()
        contextual_field = {**raw, "label": f"{label} {heading}"}
        classified_kind = _classified_field_kind(raw, "")
        if not classified_kind and heading and base_kind in ("text", "otp"):
            classified_kind = _classified_field_kind(contextual_field, "")
        if classified_kind in _NON_AUTH_SENSITIVE_KINDS:
            kind = "text"
        elif classified_kind == "card_expiry":
            kind = "card_expiry"
        else:
            kind = base_kind
        if (
            not classified_kind
            and kind == "text"
            and heading
        ):
            # 生日月/日、国家/地区等控件常常只有 "Month" / "Country"
            # 这类短标签；缺少语义时借用当前步骤标题补足，不扫描整页正文，
            # 避免把帮助文本里偶然出现的关键词当成字段类型。
            contextual = _field_kind(contextual_field)
            if contextual != "text":
                kind = contextual
        if kind in ("password", "otp") and not classified_kind:
            classified_kind = kind
        sensitive_kind = (
            classified_kind
            if classified_kind in _NON_AUTH_SENSITIVE_KINDS
            or classified_kind in ("password", "otp")
            else ""
        )
        combined = _normalized_text(
            f"{label} {raw.get('placeholder', '')} {raw.get('autocomplete', '')}"
        )
        optional = bool(raw.get("optional_hint")) or any(
            word in combined for word in _OPTIONAL_FIELD_WORDS
        )
        has_required_metadata = (
            "required_explicit" in raw or "required_declared" in raw
        )
        required_explicit = (
            bool(raw.get("required_explicit"))
            if has_required_metadata
            else bool(raw.get("required"))
        )
        required_declared = (
            bool(raw.get("required_declared"))
            if has_required_metadata
            else required_explicit
        )
        options: list[dict[str, str]] = []
        for option in raw.get("options") or []:
            if not isinstance(option, dict):
                continue
            option_value = str(option.get("value") or "").strip()
            if not option_value or any(item["value"] == option_value for item in options):
                continue
            options.append(
                {
                    "value": option_value[:200],
                    "label": str(option.get("label") or option_value)[:160],
                }
            )
            if len(options) >= 80:
                break
        prepared_fields.append(
            {
                "key": key,
                "label": label or _STEP_LABELS.get(kind, "请输入信息"),
                "type": kind,
                "input_type": str(raw.get("type") or "text")[:32],
                "required": False,
                "required_explicit": required_explicit,
                "required_declared": required_declared,
                "optional_hint": optional,
                "placeholder": str(raw.get("placeholder") or "")[:120],
                "autocomplete": str(raw.get("autocomplete") or "")[:80],
                "inputmode": str(raw.get("inputmode") or "")[:32],
                "max_length": max(0, min(4096, int(raw.get("max_length") or 0))),
                "options": options,
                "sensitive": bool(sensitive_kind),
                "sensitive_kind": sensitive_kind,
                "match_signature": str(raw.get("match_signature") or "")[:64],
            }
        )
    if not prepared_fields:
        clear_guide_form_runtime(profile_id)
        return None

    # 原生 required / aria-required 优先。只有整组字段都没有任何原生
    # 必填声明时才保守回退为必填，并始终尊重明确的 optional 文案。
    group_has_native_semantics = any(
        item["required_declared"] for item in prepared_fields
    )
    fields: list[dict[str, Any]] = []
    for item in prepared_fields:
        explicit_required = item.pop("required_explicit")
        item.pop("required_declared")
        optional_hint = item.pop("optional_hint")
        item["required"] = bool(
            explicit_required
            or (not group_has_native_semantics and not optional_hint)
        )
        fields.append(item)

    kinds = [field["type"] for field in fields]
    priority = (
        "otp",
        "password",
        "phone",
        "birthday",
        "address",
        "recovery_email",
        "email",
        "name",
    )
    classified_priority = (
        "card_security_code",
        "card_number",
        "card_expiry",
        "cardholder_name",
        "ssn",
        "passport",
        "national_id",
        "tax_id",
        "bank_account",
    )
    step_id = next((kind for kind in priority if kind in kinds), "")
    if not step_id:
        classified_present = {
            field.get("sensitive_kind") or field["type"]
            for field in fields
            if (
                field.get("sensitive_kind") in _NON_AUTH_SENSITIVE_KINDS
                or field["type"] in _NON_AUTH_CLASSIFIED_KINDS
            )
        }
        step_id = next(
            (kind for kind in classified_priority if kind in classified_present),
            "text",
        )
    step_label = _STEP_LABELS[step_id]
    heading = str(snapshot.get("heading") or "").strip()[:180]
    sanitized_url = _sanitize_url(page_url)
    signature_parts = [
        sanitized_url,
        heading,
        str(snapshot.get("submit_label") or ""),
        *[
            f"{field['key']}:{field['type']}:{field['label']}:{int(field['required'])}:"
            f"{field.get('sensitive_kind', '')}:{field.get('match_signature', '')}"
            for field in fields
        ],
    ]
    step_key = hashlib.sha256(
        json.dumps(signature_parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:24]
    missing_fields = [field["key"] for field in fields if field["required"]]
    document_id = str(snapshot.get("document_id") or "")[:48]
    cache_target = target_id or sanitized_url
    if document_id:
        # 同一 URL reload / SPA 重新创建文档后也视为新的停留观察，
        # 不能沿用旧文档累计的六秒。
        cache_target = f"{cache_target}:{document_id}"
    required = _is_form_stuck(
        profile_id,
        cache_target,
        step_key,
        browser_state,
    )
    field_names = "、".join(field["label"] for field in fields[:3])
    description = (
        f"自动流程停留在「{step_label}」页面，需要补充：{field_names}"
        if len(fields) <= 3
        else f"自动流程停留在「{step_label}」页面，需要补充 {len(fields)} 项信息"
    )
    return {
        "required": required,
        "step_key": step_key,
        "step_id": step_id,
        "step_label": step_label,
        "title": f"补充{step_label}信息",
        "description": description,
        "fields": fields,
        "missing_fields": missing_fields,
        "submit_label": str(snapshot.get("submit_label") or "填写并继续")[:80],
        "has_submit_button": bool(
            snapshot.get("submit_signature") or snapshot.get("submit_label")
        ),
        "dom_match": {
            "field_signatures": [
                field.get("match_signature", "") for field in fields
            ],
            "submit_signature": str(snapshot.get("submit_signature") or "")[:64],
            "submit_index": max(-1, min(1000, int(snapshot.get("submit_index") or -1))),
            "submit_candidate_count": max(
                0,
                min(1000, int(snapshot.get("submit_candidate_count") or 0)),
            ),
            "form_index": max(-1, min(1000, int(snapshot.get("form_index") or -1))),
            "form_signature": str(snapshot.get("form_signature") or "")[:64],
        },
        "source": "dom",
    }


def _sanitize_url(url: str) -> str:
    try:
        parts = urlsplit(url or "")
        if parts.scheme and parts.hostname:
            return f"{parts.scheme}://{parts.hostname}{parts.path}"
    except Exception:
        pass
    return (url or "").split("?", 1)[0][:240]


def inspect_guide_form(
    port: int | None,
    *,
    profile_id: int | None = None,
    target_id: str = "",
    last_action: str = "",
    browser_state: str = "waiting_manual",
) -> dict[str, Any] | None:
    """只读检测当前页面是否需要人工补填结构化字段。"""
    if not port or port <= 0 or browser_state not in ("waiting_manual", "idle", ""):
        clear_guide_form_runtime(profile_id)
        return None
    target = _select_target(port, target_id=target_id, last_action=last_action)
    if target is None:
        clear_guide_form_runtime(profile_id)
        return None
    try:
        snapshot = _evaluate_expression(target.websocket_url, _INSPECT_DOM_JS)
    except (WebSocketException, OSError, RuntimeError, TimeoutError) as exc:
        logger.debug("[guide-form] DOM 只读检测失败: %s", type(exc).__name__)
        clear_guide_form_runtime(profile_id)
        return None
    form = analyze_form_snapshot(
        snapshot if isinstance(snapshot, dict) else {},
        page_url=target.url,
        browser_state=browser_state,
        profile_id=profile_id,
        target_id=target.target_id,
    )
    # 空闲页面仅用于观察停顿；未达到阈值前不把字段元数据送到前端，
    # 更不会展示表单。waiting_manual 则立即返回。
    return form if form is not None and form.get("required") else None


def _validate_submission(
    form: dict[str, Any],
    step_key: str,
    values: dict[str, str],
) -> None:
    if form.get("step_key") != step_key:
        raise GuideFormError(
            "页面已经变化，请刷新后重新填写",
            code="stale_step",
            status_code=409,
        )
    fields = {field["key"]: field for field in form.get("fields", [])}
    if not values:
        raise GuideFormError("请至少填写一个字段", code="empty_values")
    if len(values) > GUIDE_FORM_MAX_FIELDS:
        raise GuideFormError("提交字段过多", code="too_many_fields")
    for key, value in values.items():
        if key not in fields:
            raise GuideFormError("提交字段与当前页面不匹配", code="unknown_field")
        if not isinstance(value, str) or len(value) > GUIDE_FORM_MAX_VALUE_LENGTH:
            raise GuideFormError("字段内容过长或格式无效", code="invalid_value")
    missing = [
        key
        for key, field in fields.items()
        if field.get("required") and not str(values.get(key, "")).strip()
    ]
    if missing:
        raise GuideFormError("仍有必填字段未填写", code="missing_required")


def submit_guide_form(
    port: int | None,
    *,
    profile_id: int,
    target_id: str = "",
    last_action: str = "",
    browser_state: str = "waiting_manual",
    step_key: str,
    values: dict[str, str],
    submit: bool = True,
) -> dict[str, Any]:
    """把字段写入当前页并触发同一页面的继续/提交动作。"""
    if not port or port <= 0:
        raise GuideFormError("浏览器当前未运行", code="browser_not_running", status_code=409)
    if browser_state not in ("waiting_manual", "idle", ""):
        clear_guide_form_runtime(profile_id)
        raise GuideFormError("当前没有卡住的人工补填步骤", code="form_not_active", status_code=409)
    if not isinstance(values, dict):
        raise GuideFormError("表单内容格式无效", code="invalid_value")
    safe_values: dict[str, str] = {}
    for key, value in values.items():
        if not isinstance(key, str) or len(key) > 32:
            raise GuideFormError("提交字段与当前页面不匹配", code="unknown_field")
        if not isinstance(value, str) or len(value) > GUIDE_FORM_MAX_VALUE_LENGTH:
            raise GuideFormError("字段内容过长或格式无效", code="invalid_value")
        safe_values[key] = value

    with guide_form_lock(profile_id):
        target = _select_target(port, target_id=target_id, last_action=last_action)
        if target is None:
            raise GuideFormError("未找到需要补填的页面", code="target_not_found", status_code=409)
        try:
            before = _evaluate_expression(target.websocket_url, _INSPECT_DOM_JS)
        except (WebSocketException, OSError, RuntimeError, TimeoutError) as exc:
            raise GuideFormError(
                "读取当前页面失败，请稍后重试",
                code="cdp_unavailable",
                status_code=503,
            ) from exc
        form = analyze_form_snapshot(
            before if isinstance(before, dict) else {},
            page_url=target.url,
            browser_state="waiting_manual",
            profile_id=profile_id,
            target_id=target.target_id,
        )
        if form is None:
            raise GuideFormError("当前页面没有可补填字段", code="form_not_found", status_code=409)
        _validate_submission(form, step_key, safe_values)
        dom_match = form.get("dom_match") or {}
        payload = {
            "field_keys": [field["key"] for field in form["fields"]],
            "field_signatures": [
                field.get("match_signature", "") for field in form["fields"]
            ],
            "required": {field["key"]: bool(field["required"]) for field in form["fields"]},
            "values": safe_values,
            "submit": bool(submit),
            "submit_button": bool(form["has_submit_button"]),
            "submit_label": form["submit_label"],
            "submit_signature": dom_match.get("submit_signature", ""),
            "submit_index": int(dom_match.get("submit_index", -1)),
            "submit_candidate_count": int(
                dom_match.get("submit_candidate_count", 0)
            ),
            "form_index": int(dom_match.get("form_index", -1)),
            "form_signature": dom_match.get("form_signature", ""),
        }
        expression = _SUBMIT_FORM_JS.replace(
            "__PAYLOAD__",
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        )
        try:
            result = _evaluate_expression(
                target.websocket_url,
                expression,
                await_promise=True,
            )
        except (WebSocketException, OSError, RuntimeError, TimeoutError) as exc:
            raise GuideFormError(
                "填写页面失败，请稍后重试",
                code="cdp_unavailable",
                status_code=503,
            ) from exc
        if not isinstance(result, dict) or not result.get("ok"):
            code = result.get("code") if isinstance(result, dict) else "fill_failed"
            status_code = 409 if code == "stale_step" else 400
            messages = {
                "stale_step": "页面已经变化，请刷新后重新填写",
                "missing_required": "仍有必填字段未填写",
                "invalid_value": "某个字段的可选值不在当前页面列表中",
                "submit_unavailable": "当前页面没有可用的继续按钮",
            }
            raise GuideFormError(
                messages.get(str(code), "填写页面失败"),
                code=str(code or "fill_failed"),
                status_code=status_code,
            )
        # 成功提交后不保留任何用户输入值或停顿签名。
        clear_guide_form_runtime(profile_id)
        return {
            "ok": True,
            "filled": True,
            "submitted": bool(result.get("submitted")),
            "step_key": step_key,
        }


def reset_guide_form_runtime_for_tests() -> None:
    with _stage_cache_lock:
        _stage_cache.clear()
    with _profile_locks_guard:
        _profile_locks.clear()
