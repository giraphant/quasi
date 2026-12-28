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
import os
import re
import sys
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


def welib_error_hint(error_code: str, base_url: str | None = None) -> str:
    origin = base_url or get_welib_base_url() or DEFAULT_WELIB_BASE_URL
    host = (urllib.parse.urlparse(origin).hostname or "welib.gl").lower()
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
    cookie_cfg = cc.get_domain_cookies(host, verbose=verbose)
    if not cookie_cfg:
        return None, "welib_cookies_missing"

    return {
        "base_url": base_url,
        "host": host,
        "domain": cookie_cfg.get("domain", host),
        "cookies": cookie_cfg.get("cookies", {}),
        "cookie_records": cookie_cfg.get("cookie_records", []),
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
):
    """Send one HTTP request, attaching WeLib cookies only for matching hosts."""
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

        results.append({
            "md5": md5,
            "title": title or md5,
            "author": author,
            "publisher": "",
            "year": year,
            "language": language,
            "format": fmt,
            "size": size,
        })

    return results, _is_explicit_no_results(soup)


def _error_result(error_code: str, base_url: str | None = None) -> dict:
    payload = {
        "success": False,
        "source": "welib",
        "count": 0,
        "results": [],
        "error": error_code,
    }
    hint = welib_error_hint(error_code, base_url)
    if hint:
        payload["hint"] = hint
    return payload


def search_welib(query: str, fmt="pdf", lang: str | None = None, limit: int = 5) -> dict:
    """Search WeLib by query/title/author using CookieCloud session cookies.

    Returns {success, source: "welib", count, results, error?, hint?}.
    Retries once with refreshed CookieCloud cookies if the cached session hits
    a gate; otherwise fails closed without attempting any challenge bypass.
    """
    if not _HAS_BS4:
        return _error_result("bs4_unavailable")

    config, cfg_error = load_welib_config(refresh=False, verbose=True)
    if not config:
        return _error_result(cfg_error or "welib_cookies_missing")

    base_url = config["base_url"]
    format_query = "".join(
        f"&ext={urllib.parse.quote_plus(file_format)}"
        for file_format in _normalise_search_formats(fmt)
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
            )
        except Exception as e:
            print(f"  WeLib search request failed: {e}", file=sys.stderr)
            return _error_result("source_unavailable", base_url)

        gate = classify_welib_response(response, base_url)
        if gate in {"welib_captcha_required", "welib_session_expired"} and attempt == 0:
            refreshed, refresh_err = load_welib_config(refresh=True, verbose=False)
            if refreshed:
                print("  WeLib: refreshed cookies via CookieCloud, retrying search...", file=sys.stderr)
                config = refreshed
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

    return {
        "success": True,
        "source": "welib",
        "count": len(results[:limit]),
        "results": results[:limit],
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
