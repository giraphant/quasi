"""CookieCloud pull → in-memory domain cookie dicts (EZProxy, WeLib, etc.).

Connection params come from `QUASI_COOKIECLOUD_*` env vars, which the quasi
shim fills from the macOS Keychain (`scripts/config/config.py`). The script
never reads any config file and credentials never appear in argv.

No files are read or written. Pulled cookie payloads are cached in memory for
the lifetime of the Python process; `invalidate_cache()` forces a re-fetch on
the next `get_ezproxy_config()` or `get_domain_cookies()` call.
"""
from __future__ import annotations

import os
import re
import sys
import urllib.parse

import requests

_cache: dict | None = None
_payload_cache: dict[tuple[str, str], dict] = {}
_domain_cache: dict[tuple[str, str, str], dict] = {}


def _auth_config() -> dict | None:
    server = os.environ.get("QUASI_COOKIECLOUD_SERVER", "").strip()
    uuid = os.environ.get("QUASI_COOKIECLOUD_UUID", "").strip()
    password = os.environ.get("QUASI_COOKIECLOUD_PASSWORD", "").strip()
    if not all([server, uuid, password]):
        return None
    return {
        "server": server,
        "uuid": uuid,
        "password": password,
    }


def is_cookiecloud_configured() -> bool:
    """Return whether the core CookieCloud connection env vars are set."""
    return _auth_config() is not None


def _env_config() -> dict | None:
    auth = _auth_config()
    domain = os.environ.get("QUASI_COOKIECLOUD_EZPROXY_DOMAIN", "").strip()
    base_url = os.environ.get("QUASI_COOKIECLOUD_EZPROXY_BASE_URL", "").strip()
    if not auth or not all([domain, base_url]):
        return None
    return {
        **auth,
        "ezproxy_domain": domain,
        "login_url": _ezproxy_login_url(base_url),
    }


def _ezproxy_login_url(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    if not base:
        return ""
    if not re.match(r"^https?://", base, re.IGNORECASE):
        base = f"https://{base}"
    return f"{base}/login?url="


def _fetch(cfg: dict, timeout: int = 15) -> dict | None:
    url = f"{cfg['server'].rstrip('/')}/get/{cfg['uuid']}"
    try:
        r = requests.post(url, json={"password": cfg["password"]}, timeout=timeout)
    except requests.RequestException as e:
        print(f"  cookiecloud fetch failed: {e}", file=sys.stderr)
        return None
    if r.status_code != 200:
        print(f"  cookiecloud HTTP {r.status_code}: {r.text[:200]}", file=sys.stderr)
        return None
    try:
        data = r.json()
    except ValueError:
        print("  cookiecloud non-JSON response", file=sys.stderr)
        return None
    if "encrypted" in data and "cookie_data" not in data:
        print("  cookiecloud password rejected (got encrypted blob)", file=sys.stderr)
        return None
    return data


def _get_payload(cfg: dict) -> dict | None:
    key = (cfg["server"], cfg["uuid"])
    if key in _payload_cache:
        return _payload_cache[key]
    data = _fetch(cfg)
    if data is not None:
        _payload_cache[key] = data
    return data


def _domain_matches_config(cookie_domain: str, configured_domain: str) -> bool:
    cookie_domain = cookie_domain.lstrip(".").lower()
    configured_domain = configured_domain.lstrip(".").lower()
    return (
        cookie_domain == configured_domain
        or cookie_domain.endswith(f".{configured_domain}")
        or configured_domain.endswith(f".{cookie_domain}")
    )


def _host_matches_cookie_domain(host: str, cookie_domain: str) -> bool:
    host = host.strip(".").lower()
    cookie_domain = cookie_domain.lstrip(".").lower()
    return bool(host and cookie_domain) and (
        host == cookie_domain or host.endswith(f".{cookie_domain}")
    )


def _filter_cookie_records(data: dict, target_domain: str) -> list[dict[str, str]]:
    """Pick cookies valid for the target domain tree."""
    target = target_domain.lstrip(".").lower()
    out: list[dict[str, str]] = []
    for bucket in data.get("cookie_data", {}).values():
        for c in bucket:
            dom = (c.get("domain") or "").lstrip(".").lower()
            if not dom or not _domain_matches_config(dom, target):
                continue
            name = c.get("name")
            value = c.get("value")
            if name and value:
                out.append({
                    "name": name,
                    "value": value,
                    "domain": dom,
                    "path": c.get("path") or "/",
                })
    return out


def _filter_cookies(data: dict, target_domain: str) -> dict[str, str]:
    return {
        rec["name"]: rec["value"]
        for rec in _filter_cookie_records(data, target_domain)
    }


def build_cookie_header(cookie_config: dict | None, url: str) -> str:
    """Build a Cookie header containing only records valid for `url`'s host."""
    if not cookie_config:
        return ""
    host = (urllib.parse.urlparse(str(url or "")).hostname or "").lower()
    if not host:
        return ""
    parts: list[str] = []
    for rec in cookie_config.get("cookie_records", []):
        if _host_matches_cookie_domain(host, rec.get("domain", "")):
            parts.append(f"{rec['name']}={rec['value']}")
    if parts:
        return "; ".join(parts)
    if "cookies" in cookie_config and _host_matches_cookie_domain(
        host, cookie_config.get("domain", "")
    ):
        return "; ".join(
            f"{name}={value}" for name, value in cookie_config["cookies"].items()
        )
    return ""


def get_domain_cookies(domain: str, verbose: bool = True) -> dict | None:
    """Return CookieCloud cookies matching `domain` (in-memory cached)."""
    target = (domain or "").strip().lstrip(".").lower()
    if not target:
        return None
    auth = _auth_config()
    if not auth:
        return None

    cache_key = (auth["server"], auth["uuid"], target)
    if cache_key in _domain_cache:
        return _domain_cache[cache_key]

    data = _get_payload(auth)
    if not data:
        return None

    cookie_records = _filter_cookie_records(data, target)
    if not cookie_records:
        if verbose:
            print(
                f"  cookiecloud: no cookies matched domain {target!r}",
                file=sys.stderr,
            )
        return None

    result = {
        "cookies": {rec["name"]: rec["value"] for rec in cookie_records},
        "cookie_records": cookie_records,
        "domain": target,
    }
    _domain_cache[cache_key] = result
    if verbose:
        print(
            f"  cookiecloud: {len(cookie_records)} cookies pulled "
            f"(domain {target!r})",
            file=sys.stderr,
        )
    return result


def get_ezproxy_config(verbose: bool = True) -> dict | None:
    """Return EZProxy config dict from CookieCloud (cached)."""
    global _cache
    if _cache is not None:
        return _cache

    cfg = _env_config()
    if not cfg:
        return None

    data = _get_payload(cfg)
    if not data:
        return None

    cookie_records = _filter_cookie_records(data, cfg["ezproxy_domain"])
    if not cookie_records:
        print(
            f"  cookiecloud: no cookies matched domain {cfg['ezproxy_domain']!r}",
            file=sys.stderr,
        )
        return None

    cookies = {rec["name"]: rec["value"] for rec in cookie_records}
    _cache = {
        "cookies": cookies,
        "cookie_records": cookie_records,
        "domain": cfg["ezproxy_domain"],
        "login_url": cfg["login_url"],
    }
    if verbose:
        print(
            f"  cookiecloud: {len(cookie_records)} cookies pulled "
            f"(domain {cfg['ezproxy_domain']!r})",
            file=sys.stderr,
        )
    return _cache


def invalidate_cache() -> None:
    """Drop cached cookies so the next fetch pulls fresh CookieCloud state."""
    global _cache
    _cache = None
    _payload_cache.clear()
    _domain_cache.clear()


if __name__ == "__main__":
    cfg = get_ezproxy_config()
    if not cfg:
        print("cookiecloud: not configured or fetch failed", file=sys.stderr)
        sys.exit(1)
    print(f"domain:    {cfg['domain']}")
    print(f"login_url: {cfg['login_url']}")
    print(f"cookies:   {sorted(cfg['cookies'].keys())}")
    sys.exit(0)
