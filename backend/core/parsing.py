"""通用入参解析工具"""
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def with_google_hl(url: str, lang: str = "en") -> str:
    """为 Google 页面 URL 统一附加或覆写 hl 语言参数（默认英文）。"""
    raw = (url or "").strip()
    if not raw or not lang:
        return raw
    parsed = urlsplit(raw)
    params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k.lower() != "hl"]
    params.append(("hl", lang))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(params), parsed.fragment))


def normalize_email(email: str) -> str:
    """规范化邮箱用于匹配比较（对 Gmail/Googlemail 忽略本地部分点号并统一小写）。"""
    cleaned = (email or "").strip().lower()
    if "@" not in cleaned:
        return cleaned
    local, domain = cleaned.split("@", 1)
    if domain in ("gmail.com", "googlemail.com"):
        local = local.replace(".", "")
        domain = "gmail.com"
    return f"{local}@{domain}"


def parse_int_list(raw: str) -> list[int]:
    """解析逗号分隔的整数列表，跳过空值与非法值。

    例: "1,2,foo,,3" -> [1, 2, 3]
    """
    if not raw:
        return []
    result: list[int] = []
    for piece in raw.split(","):
        piece = piece.strip()
        if not piece:
            continue
        try:
            result.append(int(piece))
        except ValueError:
            continue
    return result
