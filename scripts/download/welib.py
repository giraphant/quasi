"""WeLib book search and member fast-download adapter.

Uses the user's own logged-in WeLib session synced via CookieCloud (the same
pattern used for EZProxy in `cookiecloud.py`). Never attempts to solve or bypass
Cloudflare or `/verify_captcha` challenges — any gate fails closed with an
explicit machine-readable error code and human instruction.

Public API:
    get_welib_base_url() -> str
    load_welib_config(*, refresh: bool = False, verbose: bool = True)
    search_welib(query: str, fmt: str | list[str] = "pdf",
                 lang: str | None = None, limit: int = 5) -> dict
    get_welib_md5_summary(base_url: str, md5: str, cookie_config: dict)
    fetch_welib_detail_fast_paths(base_url: str, md5: str, cookie_config: dict)
    resolve_welib_fast_download_url(base_url: str, fast_path: str, md5: str,
                                    cookie_config: dict)
"""

from __future__ import annotations

import html
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import urllib.parse

import requests

try:
    import cookiecloud as _cookiecloud_mod
except ImportError:
    from . import cookiecloud as _cookiecloud_mod  # type: ignore

try:
    from curl_cffi import requests as _cffi_requests
    _HAS_CFFI = True
except ImportError:
    _cffi_requests = None
    _HAS_CFFI = False

try:
    from bs4 import BeautifulSoup
    _HAS_BS4 = True
except ImportError:
    _HAS_BS4 = False


DEFAULT_WELIB_BASE_URL = "https://welib.gl"
WELIB_SEARCH_MIN_INTERVAL = 5.0
WELIB_DOWNLOAD_MIN_INTERVAL = 2.0
_BREAKER_ERROR_CODES = frozenset({"welib_captcha_required", "welib_cloudflare_challenge"})
_SCAN_HINT_RE = re.compile(
    r"\b(google\s+books|digitized\s+by\s+google|internet\s+archive|hathitrust)\b",
    re.IGNORECASE,
)

HEADERS_BROWSER = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Connection": "keep-alive",
}

_MD5_PATH_RE = re.compile(r"(?:^|/)md5/([A-Fa-f0-9]{32})(?:$|/)")
_FAST_PATH_RE = re.compile(
    r"^/fast_download/([A-Fa-f0-9]{32})/(\d+)/(\d+)/?$"
)
_SIZE_SPAN_RE = re.compile(
    r"^\d+(?:[.,]\d+)?\s*(?:B|KB|MB|GB|TB)$", re.IGNORECASE
)
_YEAR_SPAN_RE = re.compile(r"^(?:1\d{3}|20\d{2})$")
_GATE_REDIRECT_CAPTCHA_PREFIXES = ("/verify_captcha",)
_GATE_REDIRECT_SESSION_PREFIXES = ("/login", "/account", "/donate")
_QUOTA_EXHAUSTED_MARKERS = (
    "no downloads left",
    "run out of fast downloads",
    "you’ve run out of fast downloads",
    "you've run out of fast downloads",
    "daily download limit",
)


class WeLibCaptchaRequired(Exception):
    """Raised when WeLib requires manual human verification (/verify_captcha or CF)."""

    def __init__(self, message: str, *, code: str = "welib_captcha_required"):
        self.code = code
        super().__init__(message)


class WeLibSessionExpired(Exception):
    """Raised when WeLib cookies are missing, unauthenticated, or non-member."""

    def __init__(self, message: str, *, code: str = "welib_session_expired"):
        self.code = code
        super().__init__(message)


class WeLibQuotaExhausted(Exception):
    """Raised when WeLib daily member fast-download quota is exhausted."""

    def __init__(self, message: str, *, code: str = "welib_quota_exhausted"):
        self.code = code
        super().__init__(message)


def _cookiecloud():
    return _cookiecloud_mod


def _quasi_data_dir() -> Path:
    """User-global plugin data dir (matches download.py and quasi-download shim)."""
    return Path(
        os.environ.get("CLAUDE_PLUGIN_DATA")
        or os.path.expanduser("~/.cache/quasi")
    )


def _welib_throttle_state_path() -> Path:
    return _quasi_data_dir() / "welib-throttle.state"


def _welib_breaker_state_path() -> Path:
    return _quasi_data_dir() / "welib-breaker.state"


def _env_nonneg_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if value < 0 or value != value or value == float("inf"):
        return default
    return value


def get_welib_throttle_interval(kind: str = "download") -> float:
    """Return configured minimum spacing in seconds for a WeLib request kind."""
    if kind == "search":
        return _env_nonneg_float("QUASI_WELIB_SEARCH_INTERVAL", WELIB_SEARCH_MIN_INTERVAL)
    return _env_nonneg_float("QUASI_WELIB_DOWNLOAD_INTERVAL", WELIB_DOWNLOAD_MIN_INTERVAL)


def welib_throttle(
    kind: str = "download",
    *,
    state_path=None,
    interval: float | None = None,
    now=None,
    sleep=None,
) -> float:
    """Block until >= interval elapsed since the last WeLib request globally.

    Uses the same exclusive flock pattern as download.py::_ezproxy_throttle().
    Returns seconds waited. No-op when interval <= 0 or fcntl is unavailable.
    """
    gap = get_welib_throttle_interval(kind) if interval is None else interval
    if gap <= 0:
        return 0.0
    try:
        import fcntl
    except ImportError:
        return 0.0
    now_fn = now or time.time
    sleep_fn = sleep or time.sleep
    sp = Path(state_path) if state_path else _welib_throttle_state_path()
    sp.parent.mkdir(parents=True, exist_ok=True)

    waited = 0.0
    with open(sp, "a+") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            f.seek(0)
            raw = f.read().strip()
            try:
                last = float(raw) if raw else 0.0
            except ValueError:
                last = 0.0
            wait = gap - (now_fn() - last)
            wait = min(gap, wait)
            if wait > 0:
                print(
                    f"  WeLib: global rate gate ({kind}), waiting {wait:.1f}s",
                    file=sys.stderr,
                )
                sleep_fn(wait)
                waited = wait
            f.seek(0)
            f.truncate()
            f.write(str(now_fn()))
            f.flush()
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    return waited


def _normalise_update_time(value) -> str | None:
    cc = _cookiecloud()
    fn = getattr(cc, "normalise_update_time", None)
    if fn is not None:
        return fn(value)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _format_snapshot_age(value, *, now: float | None = None) -> str:
    cc = _cookiecloud()
    fn = getattr(cc, "format_update_time_age", None)
    if fn is not None:
        return fn(value, now=now)
    return "时间未知"


def is_welib_update_time_newer(candidate, baseline) -> bool:
    """Return True iff CookieCloud `candidate` snapshot is strictly newer."""
    cc = _cookiecloud()
    fn = getattr(cc, "is_update_time_newer", None)
    if fn is not None:
        return bool(fn(candidate, baseline))
    return False


def _normalise_breaker_base_url(base_url: str | None) -> str:
    return normalise_welib_base_url(base_url or DEFAULT_WELIB_BASE_URL) or DEFAULT_WELIB_BASE_URL


def read_welib_breaker(base_url: str | None = None, *, state_path=None) -> dict | None:
    """Read active cross-process WeLib captcha breaker state, or None."""
    sp = Path(state_path) if state_path else _welib_breaker_state_path()
    try:
        data = json.loads(sp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    error = data.get("error")
    if error not in _BREAKER_ERROR_CODES:
        return None
    if base_url is not None:
        target = _normalise_breaker_base_url(base_url)
        recorded = _normalise_breaker_base_url(data.get("base_url"))
        if recorded != target:
            return None
    return data


def trip_welib_breaker(
    error_code: str,
    base_url: str | None,
    snapshot_update_time,
    *,
    state_path=None,
    now=None,
) -> dict | None:
    """Persist cross-process captcha breaker state (no cookies or credentials)."""
    if error_code not in _BREAKER_ERROR_CODES:
        return None
    sp = Path(state_path) if state_path else _welib_breaker_state_path()
    sp.parent.mkdir(parents=True, exist_ok=True)
    now_fn = now or time.time
    payload = {
        "error": error_code,
        "base_url": _normalise_breaker_base_url(base_url),
        "triggered_at": float(now_fn()),
        "snapshot_update_time": _normalise_update_time(snapshot_update_time),
    }
    fd, tmp_name = tempfile.mkstemp(prefix=".welib-breaker-", suffix=".tmp", dir=str(sp.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
            fh.flush()
        os.replace(tmp_name, sp)
    except OSError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
    return payload


def clear_welib_breaker(
    base_url: str | None = None,
    *,
    state_path=None,
    reason: str = "",
) -> bool:
    """Clear the persisted breaker file if present (and matching `base_url`)."""
    sp = Path(state_path) if state_path else _welib_breaker_state_path()
    if base_url is not None and read_welib_breaker(base_url, state_path=sp) is None:
        return False
    try:
        sp.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        return False
    if reason:
        print(f"  WeLib: cleared captcha breaker ({reason})", file=sys.stderr)
    return True


def _parse_safe_http_url(value):
    try:
        parsed = urllib.parse.urlparse(str(value or ""))
        port = parsed.port
    except (TypeError, ValueError):
        return None
    if not (
        parsed.scheme in {"http", "https"}
        and parsed.hostname
        and parsed.username is None
        and parsed.password is None
    ):
        return None
    return parsed, port


def normalise_welib_base_url(raw: str | None) -> str:
    """Normalise a WeLib origin URL, or return '' if invalid."""
    text = (raw or "").strip()
    if not text:
        return DEFAULT_WELIB_BASE_URL
    if "://" not in text:
        text = "https://" + text
    parsed_port = _parse_safe_http_url(text)
    if parsed_port is None:
        return ""
    parsed, port = parsed_port
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    default_port = 80 if scheme == "http" else 443
    netloc = host if (port is None or port == default_port) else f"{host}:{port}"
    return f"{scheme}://{netloc}"


def get_welib_base_url() -> str:
    """Resolve WeLib base URL from QUASI_WELIB_BASE_URL or default."""
    raw = os.environ.get("QUASI_WELIB_BASE_URL", "").strip()
    if not raw:
        return DEFAULT_WELIB_BASE_URL
    return normalise_welib_base_url(raw)


def welib_error_hint(
    error_code: str,
    base_url: str | None = None,
    *,
    update_time=None,
    include_snapshot: bool = False,
    now: float | None = None,
) -> str:
    origin = base_url or get_welib_base_url() or DEFAULT_WELIB_BASE_URL
    host = (urllib.parse.urlparse(origin).hostname or "welib.gl").lower()
    if error_code in _BREAKER_ERROR_CODES and (include_snapshot or update_time is not None):
        norm_ts = _normalise_update_time(update_time)
        if norm_ts:
            snapshot_note = f"当前 CookieCloud 快照更新于 {norm_ts}（{_format_snapshot_age(norm_ts, now=now)}）"
        else:
            snapshot_note = "当前 CookieCloud 快照更新时间未知"
        label = "人机验证（/verify_captcha）" if error_code == "welib_captcha_required" else "Cloudflare 人机质询"
        return (
            f"WeLib 触发了{label}，{snapshot_note}，未检测到更新的同步。"
            f"请在 Chrome 打开 {origin} 手动完成验证并点击 CookieCloud 手动同步后再试"
            "（已启用跨进程熔断，未重复请求 WeLib）。"
        )
    hints = {
        "welib_invalid_base_url": (
            "welib_base_url 配置无效，请运行 `quasi config set welib_base_url https://welib.gl`。"
        ),
        "welib_cookiecloud_unconfigured": (
            f"CookieCloud 未配置。请用 `quasi config set` 配置 cookiecloud_server / "
            f"cookiecloud_uuid / cookiecloud_password，并在 Chrome CookieCloud 插件同步 {host}。"
        ),
        "welib_cookies_missing": (
            f"CookieCloud 中未找到 {host} 的 cookie。请在 Chrome 打开 {origin} "
            f"登录会员并完成一次验证，在 CookieCloud 插件加入 {host} 后手动同步。"
        ),
        "welib_captcha_required": (
            f"WeLib 触发了人机验证（/verify_captcha）。请在 Chrome 打开 {origin} "
            f"手动完成验证并同步 CookieCloud 后重试。"
        ),
        "welib_session_expired": (
            f"WeLib 会员登录态已失效。请在 Chrome 打开 {origin}/account/ "
            f"重新登录会员并同步 CookieCloud 后重试。"
        ),
        "welib_cloudflare_challenge": (
            f"WeLib 返回了 Cloudflare 人机质询。请确认 welib_base_url（默认 {DEFAULT_WELIB_BASE_URL}），"
            f"或在 Chrome 手动完成验证并同步 CookieCloud。"
        ),
        "welib_quota_exhausted": (
            "WeLib 今日会员快速下载额度已用完，请等待额度重置后再试。"
        ),
    }
    return hints.get(error_code, "")


def load_welib_config(
    *, refresh: bool = False, verbose: bool = True
) -> tuple[dict | None, str | None]:
    """Resolve WeLib base URL + CookieCloud session cookies.

    Returns (config_dict, None) on success or (None, error_code) on failure.
    """
    base_url = get_welib_base_url()
    if not base_url:
        return None, "welib_invalid_base_url"

    cc = _cookiecloud()
    if not cc.is_cookiecloud_configured():
        return None, "welib_cookiecloud_unconfigured"

    if refresh:
        cc.invalidate_cache()

    host = (urllib.parse.urlparse(base_url).hostname or "").lower()
    getter = getattr(cc, "get_domain_cookies_with_meta", None) or cc.get_domain_cookies
    cookie_cfg = getter(host, verbose=verbose)
    if not cookie_cfg:
        return None, "welib_cookies_missing"

    return {
        "base_url": base_url,
        "host": host,
        "domain": cookie_cfg.get("domain", host),
        "cookies": cookie_cfg.get("cookies", {}),
        "cookie_records": cookie_cfg.get("cookie_records", []),
        "update_time": _normalise_update_time(cookie_cfg.get("update_time")),
    }, None


def welib_request(
    method: str,
    url: str,
    *,
    cookie_config: dict | None = None,
    timeout: int = 30,
    stream: bool = False,
    allow_redirects: bool = False,
    headers: dict | None = None,
    throttle_kind: str = "download",
):
    """Send one throttled HTTP request, attaching WeLib cookies only for matching hosts."""
    if throttle_kind:
        welib_throttle(kind=throttle_kind)
    req_headers = dict(headers or HEADERS_BROWSER)
    if cookie_config:
        cookie_hdr = _cookiecloud().build_cookie_header(cookie_config, url)
        if cookie_hdr:
            req_headers["Cookie"] = cookie_hdr
    if _HAS_CFFI:
        return _cffi_requests.request(
            method,
            url,
            headers=req_headers,
            timeout=timeout,
            allow_redirects=allow_redirects,
            impersonate="chrome",
            stream=stream,
        )
    return requests.request(
        method,
        url,
        headers=req_headers,
        timeout=timeout,
        allow_redirects=allow_redirects,
        stream=stream,
    )


def _header_value(headers, name: str) -> str:
    if not headers:
        return ""
    try:
        direct = headers.get(name)
        if direct is not None:
            return str(direct)
        target = name.lower()
        lowered = headers.get(target)
        if lowered is not None:
            return str(lowered)
        for key, value in headers.items():
            if str(key).lower() == target and value is not None:
                return str(value)
    except AttributeError:
        return ""
    return ""


def _path_has_prefix(path: str, prefixes: tuple[str, ...]) -> bool:
    norm = (path or "").lower()
    return any(norm == p or norm.startswith(p + "/") for p in prefixes)


def classify_welib_response(response, base_url: str) -> str | None:
    """Detect Cloudflare, /verify_captcha, or login/membership gates."""
    headers = getattr(response, "headers", {}) or {}
    status = getattr(response, "status_code", 0)

    if _header_value(headers, "cf-mitigated").strip().lower() == "challenge":
        return "welib_cloudflare_challenge"

    if status in {301, 302, 303, 307, 308}:
        location = _header_value(headers, "location").strip()
        if location:
            target = urllib.parse.urljoin(base_url + "/", location)
            parsed_target = urllib.parse.urlparse(target)
            base_host = (urllib.parse.urlparse(base_url).hostname or "").lower()
            target_host = (parsed_target.hostname or "").lower()
            if not target_host or target_host == base_host:
                path = parsed_target.path
                if _path_has_prefix(path, _GATE_REDIRECT_CAPTCHA_PREFIXES):
                    return "welib_captcha_required"
                if _path_has_prefix(path, _GATE_REDIRECT_SESSION_PREFIXES):
                    return "welib_session_expired"
        return None

    head = str(getattr(response, "text", "") or "")[:16384].lower()
    title_match = re.search(r"<title[^>]*>(.*?)</title>", head, re.DOTALL)
    title = title_match.group(1).strip() if title_match else ""

    if "just a moment" in title or "_cf_chl_opt" in head or "challenges.cloudflare.com" in head:
        return "welib_cloudflare_challenge"

    if (
        "verify you are human" in title
        or "verify you are human by completing the action below" in head
        or 'action="/verify_captcha' in head
        or "action='/verify_captcha" in head
    ):
        return "welib_captcha_required"

    if status in {401, 403} and "cloudflare" in _header_value(headers, "server").lower():
        return "welib_cloudflare_challenge"

    if (title.startswith("log in") or title.startswith("login")) and "welib" in title:
        return "welib_session_expired"

    return None


def _normalise_search_formats(fmt) -> list[str]:
    values = [fmt] if isinstance(fmt, str) else list(fmt or [])
    formats: list[str] = []
    for value in values:
        normalised = str(value or "").strip().lower()
        if normalised and normalised not in formats:
            formats.append(normalised)
    return formats or ["pdf"]


def _md5_from_href(href: str) -> str:
    path = urllib.parse.urlparse(str(href or "")).path.rstrip("/")
    match = _MD5_PATH_RE.search(path)
    return match.group(1).lower() if match else ""


def _parse_card_metadata_spans(spans: list[str]) -> tuple[str, str, str, str]:
    """Parse WeLib card metadata spans -> (format, language, year, size).

    Example spans:
        ["EPUB · PDF", "· English", "· 2021", "· 0.4 MB"]
        ["pdf", "· 2.5 MB"]
    The first format token before `·` is the native file format; any second
    token (e.g. `PDF` after `EPUB`) is WeLib's server-side convert option.
    """
    fmt = ""
    language = ""
    year = ""
    size = ""

    cleaned = [" ".join(str(s or "").split()) for s in spans]
    cleaned = [s for s in cleaned if s]
    if not cleaned:
        return fmt, language, year, size

    # First span holds native format (and optional `· CONVERT` badge).
    first = cleaned[0].lstrip("·•| ").strip()
    if first:
        primary = first.split("·", 1)[0].strip().lower()
        if primary and not _SIZE_SPAN_RE.fullmatch(primary) and not _YEAR_SPAN_RE.fullmatch(primary):
            fmt = primary

    for raw in cleaned[1:]:
        token = raw.lstrip("·•| ").rstrip("·•| ").strip()
        if not token:
            continue
        if not size and _SIZE_SPAN_RE.fullmatch(token):
            size = token
        elif not year and _YEAR_SPAN_RE.fullmatch(token):
            year = token
        elif not language:
            language = token

    return fmt, language, year, size


def _is_explicit_no_results(soup) -> bool:
    page_text = " ".join(soup.get_text(" ", strip=True).lower().split())
    return "no files found." in page_text or page_text.endswith("no files found")


def parse_welib_search_html(html_text: str) -> tuple[list[dict], bool]:
    """Parse WeLib `/search` card HTML into candidate dicts + no-results flag."""
    if not _HAS_BS4:
        return [], False
    soup = BeautifulSoup(str(html_text or ""), "html.parser")
    results: list[dict] = []
    seen: set[str] = set()

    for link in soup.find_all("a", href=True):
        md5 = _md5_from_href(link.get("href", ""))
        if not md5 or md5 in seen:
            continue
        card = link.find_parent(
            "div",
            class_=lambda cls: bool(cls) and (
                "flex-wrap" in (cls if isinstance(cls, list) else cls.split())
            ),
        )
        if not card:
            continue
        seen.add(md5)

        img = card.find("img")
        h2 = card.find("h2")
        title = (
            " ".join(h2.get_text(" ", strip=True).split())
            if h2
            else ""
        ) or (img.get("data-title", "").strip() if img else "") or (
            " ".join(link.get_text(" ", strip=True).split())
        )

        author = (img.get("data-author", "").strip() if img else "")
        if not author:
            author_link = card.find(
                "a",
                href=lambda href: bool(href) and str(href).startswith("/search?q="),
            )
            if author_link:
                author = " ".join(author_link.get_text(" ", strip=True).split())

        publisher = (img.get("data-publisher", "").strip() if img else "")
        meta_div = card.find(
            "div",
            class_=lambda cls: bool(cls) and (
                "overflow-x-auto" in (cls if isinstance(cls, list) else cls.split())
            ),
        )
        spans = (
            [span.get_text(" ", strip=True) for span in meta_div.find_all("span")]
            if meta_div
            else []
        )
        fmt, language, year, size = _parse_card_metadata_spans(spans)

        # Detect obvious scan/digitisation provenance only from publisher/meta
        # fields (never from the book title itself).
        scan_probe_parts = [publisher]
        if meta_div is not None:
            scan_probe_parts.append(meta_div.get_text(" ", strip=True))
        for tag in card.find_all(["p", "div"], recursive=True):
            if tag is meta_div or tag.find("h2") or tag.find_parent("h2"):
                continue
            classes = tag.get("class") or []
            cls_text = " ".join(classes) if isinstance(classes, list) else str(classes)
            if "truncate" in cls_text or "italic" in cls_text:
                scan_probe_parts.append(tag.get_text(" ", strip=True))
        scan_match = _SCAN_HINT_RE.search(" ".join(scan_probe_parts))

        item = {
            "md5": md5,
            "title": title or md5,
            "author": author,
            "publisher": publisher,
            "year": year,
            "language": language,
            "format": fmt,
            "size": size,
        }
        if scan_match:
            item["scan_hint"] = " ".join(scan_match.group(1).split())
        results.append(item)

    return results, _is_explicit_no_results(soup)


def _rank_welib_candidates(results: list[dict], *, prefer_epub: bool) -> list[dict]:
    """Stable sort: clean candidates before scan hints; EPUB before PDF when requested."""
    def _key(item: dict) -> tuple[int, int]:
        is_scan = 1 if item.get("scan_hint") else 0
        if not prefer_epub:
            return (is_scan, 0)
        fmt_val = str(item.get("format") or "").strip().lower()
        if fmt_val == "epub":
            fmt_rank = 0
        elif fmt_val == "pdf":
            fmt_rank = 1
        else:
            fmt_rank = 2
        return (is_scan, fmt_rank)

    return sorted(results, key=_key)


def _error_result(
    error_code: str,
    base_url: str | None = None,
    *,
    update_time=None,
    include_snapshot: bool = False,
) -> dict:
    payload = {
        "success": False,
        "source": "welib",
        "count": 0,
        "results": [],
        "error": error_code,
    }
    hint = welib_error_hint(
        error_code,
        base_url,
        update_time=update_time,
        include_snapshot=include_snapshot,
    )
    if hint:
        payload["hint"] = hint
    return payload


def search_welib(query: str, fmt="pdf", lang: str | None = None, limit: int = 5) -> dict:
    """Search WeLib by query/title/author using CookieCloud session cookies.

    Returns {success, source: "welib", count, results, error?, hint?}.
    On captcha/Cloudflare gates, persists a cross-process breaker keyed by the
    CookieCloud snapshot `update_time` and only retries when a strictly newer
    snapshot is available; otherwise fails fast without extra requests to WeLib.
    """
    if not _HAS_BS4:
        return _error_result("bs4_unavailable")

    base_url_hint = get_welib_base_url()
    if not base_url_hint:
        return _error_result("welib_invalid_base_url")

    breaker = read_welib_breaker(base_url_hint)
    config, cfg_error = load_welib_config(refresh=bool(breaker), verbose=True)
    if not config:
        return _error_result(cfg_error or "welib_cookies_missing", base_url_hint)

    base_url = config["base_url"]
    refreshed_once = bool(breaker)
    if breaker is None:
        breaker = read_welib_breaker(base_url)
        if breaker is not None and not is_welib_update_time_newer(
            config.get("update_time"), breaker.get("snapshot_update_time")
        ):
            refreshed, _refresh_err = load_welib_config(refresh=True, verbose=False)
            refreshed_once = True
            if refreshed:
                config = refreshed
                base_url = config["base_url"]

    if breaker is not None:
        if is_welib_update_time_newer(
            config.get("update_time"), breaker.get("snapshot_update_time")
        ):
            clear_welib_breaker(
                base_url,
                reason=(
                    f"update_time {breaker.get('snapshot_update_time') or 'unknown'} "
                    f"-> {config.get('update_time')}"
                ),
            )
        else:
            return _error_result(
                breaker.get("error") or "welib_captcha_required",
                base_url,
                update_time=config.get("update_time"),
                include_snapshot=True,
            )

    norm_formats = _normalise_search_formats(fmt)
    format_query = "".join(
        f"&ext={urllib.parse.quote_plus(file_format)}"
        for file_format in norm_formats
    )
    url = f"{base_url}/search?index=&page=1{format_query}&q={urllib.parse.quote_plus(query)}"
    if lang:
        url += f"&lang={urllib.parse.quote_plus(str(lang))}"

    response = None
    gate = None
    for attempt in range(2):
        try:
            response = welib_request(
                "GET",
                url,
                cookie_config=config,
                timeout=30,
                allow_redirects=False,
                throttle_kind="search",
            )
        except Exception as e:
            print(f"  WeLib search request failed: {e}", file=sys.stderr)
            return _error_result("source_unavailable", base_url)

        gate = classify_welib_response(response, base_url)
        if gate in _BREAKER_ERROR_CODES:
            snapshot_ts = config.get("update_time")
            trip_welib_breaker(gate, base_url, snapshot_ts)
            refreshed = None
            if attempt == 0 and not refreshed_once:
                refreshed_once = True
                refreshed, _refresh_err = load_welib_config(refresh=True, verbose=False)
                if refreshed and is_welib_update_time_newer(
                    refreshed.get("update_time"), snapshot_ts
                ):
                    clear_welib_breaker(
                        refreshed["base_url"],
                        reason=(
                            f"update_time {snapshot_ts or 'unknown'} "
                            f"-> {refreshed.get('update_time')}"
                        ),
                    )
                    print(
                        "  WeLib: newer CookieCloud snapshot detected, retrying search...",
                        file=sys.stderr,
                    )
                    config = refreshed
                    base_url = config["base_url"]
                    continue
            shown_ts = refreshed.get("update_time") if refreshed else snapshot_ts
            return _error_result(
                gate,
                base_url,
                update_time=shown_ts,
                include_snapshot=True,
            )
        if gate == "welib_session_expired" and attempt == 0 and not refreshed_once:
            refreshed_once = True
            refreshed, refresh_err = load_welib_config(refresh=True, verbose=False)
            if refreshed:
                print("  WeLib: refreshed cookies via CookieCloud, retrying search...", file=sys.stderr)
                config = refreshed
                base_url = config["base_url"]
                continue
            return _error_result(refresh_err or gate, base_url)
        break

    if gate:
        return _error_result(gate, base_url)

    if response is None or response.status_code != 200:
        return _error_result("source_unavailable", base_url)

    results, explicit_empty = parse_welib_search_html(response.text)
    if not results and not explicit_empty:
        return _error_result("welib_search_page_incomplete", base_url)

    prefer_epub = len(norm_formats) > 1 and norm_formats[0] == "epub"
    ranked = _rank_welib_candidates(results, prefer_epub=prefer_epub)
    return {
        "success": True,
        "source": "welib",
        "count": len(ranked[:limit]),
        "results": ranked[:limit],
    }


def get_welib_md5_summary(
    base_url: str, md5: str, cookie_config: dict
) -> tuple[dict | None, str | None]:
    """Fetch `/dyn/md5/summary/{md5}` -> (summary_dict, gate_error)."""
    url = f"{base_url}/dyn/md5/summary/{md5}"
    try:
        r = welib_request(
            "GET",
            url,
            cookie_config=cookie_config,
            timeout=20,
            allow_redirects=False,
        )
    except Exception as e:
        print(f"  WeLib summary request failed: {e}", file=sys.stderr)
        return None, None

    gate = classify_welib_response(r, base_url)
    if gate:
        return None, gate
    if r.status_code != 200:
        return None, None
    try:
        data = r.json()
    except ValueError:
        return None, None
    if not isinstance(data, dict):
        return None, None
    return data, None


def parse_welib_fast_download_paths(html_text: str, md5: str) -> list[str]:
    """Extract ordered unique non-convert `/fast_download/{md5}/{pi}/{di}` paths."""
    if not _HAS_BS4:
        return []
    wanted = str(md5 or "").strip().lower()
    if not wanted:
        return []
    soup = BeautifulSoup(str(html_text or ""), "html.parser")
    paths: list[str] = []
    seen: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href") or "").strip()
        path = urllib.parse.urlparse(href).path
        match = _FAST_PATH_RE.fullmatch(path)
        if not match or match.group(1).lower() != wanted:
            continue
        normalised = f"/fast_download/{wanted}/{match.group(2)}/{match.group(3)}"
        if normalised not in seen:
            seen.add(normalised)
            paths.append(normalised)
    return paths


def fetch_welib_detail_fast_paths(
    base_url: str, md5: str, cookie_config: dict
) -> tuple[list[str], str | None]:
    """Fetch `/md5/{md5}` and return non-convert fast download paths + gate error."""
    url = f"{base_url}/md5/{md5}"
    try:
        r = welib_request(
            "GET",
            url,
            cookie_config=cookie_config,
            timeout=25,
            allow_redirects=False,
        )
    except Exception as e:
        print(f"  WeLib detail request failed: {e}", file=sys.stderr)
        return [], None

    gate = classify_welib_response(r, base_url)
    if gate:
        return [], gate
    if r.status_code != 200:
        return [], None
    return parse_welib_fast_download_paths(r.text, md5), None


def _is_safe_file_redirect(base_url: str, candidate: str) -> str:
    value = html.unescape(str(candidate or "")).replace(r"\/", "/").strip()
    if not value:
        return ""
    try:
        joined = urllib.parse.urljoin(base_url + "/", value)
    except (TypeError, ValueError):
        return ""
    parsed_port = _parse_safe_http_url(joined)
    if parsed_port is None:
        return ""
    parsed, _port = parsed_port
    path = parsed.path.lower()
    base_host = (urllib.parse.urlparse(base_url).hostname or "").lower()
    target_host = (parsed.hostname or "").lower()
    if "/fast_download/" in path or "/slow_download/" in path:
        return ""
    if (not target_host or target_host == base_host) and (
        _path_has_prefix(path, _GATE_REDIRECT_CAPTCHA_PREFIXES)
        or _path_has_prefix(path, _GATE_REDIRECT_SESSION_PREFIXES)
    ):
        return ""
    return joined


def _extract_html_download_url(request_url: str, html_text: str) -> str:
    page = str(html_text or "")
    candidates: list[str] = []
    if _HAS_BS4:
        soup = BeautifulSoup(page, "html.parser")
        for anchor in soup.find_all("a", href=True):
            label = " ".join(anchor.get_text(" ", strip=True).split()).lower()
            if "download now" in label or anchor.has_attr("download"):
                candidates.append(anchor.get("href", ""))
    clipboard = re.search(
        r"navigator\.clipboard\.writeText\(\s*['\"]([^'\"]+)['\"]\s*\)",
        page,
        re.IGNORECASE,
    )
    if clipboard:
        candidates.append(clipboard.group(1))
    location = re.search(
        r"window\.location\.href\s*=\s*['\"]([^'\"]+)['\"]",
        page,
        re.IGNORECASE,
    )
    if location:
        candidates.append(location.group(1))
    for candidate in candidates:
        safe = _is_safe_file_redirect(request_url, candidate)
        if safe:
            return safe
    return ""


def resolve_welib_fast_download_url(
    base_url: str, fast_path: str, md5: str, cookie_config: dict
) -> tuple[str | None, str | None]:
    """Resolve one WeLib `/fast_download/{md5}/{pi}/{di}` endpoint to a CDN URL.

    Returns (download_url, error_code). Never follows redirects automatically so
    WeLib session cookies never leak to third-party CDN hosts and login/captcha
    redirects are caught cleanly.
    """
    request_url = urllib.parse.urljoin(base_url + "/", fast_path.lstrip("/"))
    headers = {**HEADERS_BROWSER, "Referer": f"{base_url}/md5/{md5}"}
    try:
        r = welib_request(
            "GET",
            request_url,
            cookie_config=cookie_config,
            timeout=30,
            allow_redirects=False,
            headers=headers,
        )
    except Exception as e:
        print(f"  WeLib fast_download request failed: {e}", file=sys.stderr)
        return None, None

    gate = classify_welib_response(r, base_url)
    if gate:
        return None, gate

    if r.status_code in {301, 302, 303, 307, 308}:
        location = _header_value(getattr(r, "headers", {}), "location")
        safe_url = _is_safe_file_redirect(request_url, location)
        if safe_url:
            return safe_url, None
        return None, None

    if r.status_code == 200:
        body_lower = str(getattr(r, "text", "") or "").lower()
        if any(marker in body_lower for marker in _QUOTA_EXHAUSTED_MARKERS):
            return None, "welib_quota_exhausted"
        extracted = _extract_html_download_url(request_url, r.text)
        if extracted:
            return extracted, None

    return None, None
