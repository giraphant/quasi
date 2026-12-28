"""CookieCloud pull → in-memory domain cookie dicts (EZProxy, WeLib, etc.).

Connection params come from `QUASI_COOKIECLOUD_*` env vars, which the quasi
shim fills from the macOS Keychain (`scripts/config/config.py`). The script
never reads any config file and credentials never appear in argv.

No files are read or written. Pulled cookie payloads are cached in memory for
the lifetime of the Python process; `invalidate_cache()` forces a re-fetch on
the next `get_ezproxy_config()`, `get_domain_cookies()`, or
`get_domain_cookies_with_meta()` call.
"""
from __future__ import annotations

from datetime import datetime, timezone
import math
import os
import re
import sys
import time
import urllib.parse

import requests

_cache: dict | None = None
_payload_cache: dict[tuple[str, str], dict] = {}
_domain_cache: dict[tuple[str, str, str], dict] = {}
_domain_meta_cache: dict[tuple[str, str, str], dict] = {}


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


def _normalise_epoch(value) -> float | None:
    """Normalise a Unix timestamp in seconds or milliseconds to seconds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    ts = float(value)
    if not math.isfinite(ts) or ts <= 0:
        return None
    if ts > 1e12:
        ts /= 1000.0
    return ts


def parse_update_time_epoch(value) -> float | None:
    """Parse a CookieCloud `update_time` value into a UTC epoch float."""
    epoch = _normalise_epoch(value)
    if epoch is not None:
        return epoch
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def normalise_update_time(value) -> str | None:
    """Return a safe UTC ISO-8601 string for `update_time`, or None."""
    epoch = parse_update_time_epoch(value)
    if epoch is None:
        return None
    try:
        dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    if dt.microsecond:
        return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def format_update_time_age(update_time, *, now: float | None = None) -> str:
    """Format how old a CookieCloud `update_time` snapshot is (in Chinese)."""
    epoch = parse_update_time_epoch(update_time)
    if epoch is None:
        return "时间未知"
    current = time.time() if now is None else float(now)
    elapsed = max(0, int(round(current - epoch)))
    if elapsed < 60:
        return f"{elapsed} 秒前"
    if elapsed < 3600:
        return f"{elapsed // 60} 分钟前"
    if elapsed < 86400:
        hours, rem = divmod(elapsed, 3600)
        minutes = rem // 60
        return f"{hours} 小时 {minutes} 分钟前" if minutes else f"{hours} 小时前"
    days, rem = divmod(elapsed, 86400)
    hours = rem // 3600
    return f"{days} 天 {hours} 小时前" if hours else f"{days} 天前"


def is_update_time_newer(candidate, baseline) -> bool:
    """Return True iff `candidate` represents a strictly newer snapshot."""
    cand_epoch = parse_update_time_epoch(candidate)
    if cand_epoch is None:
        return False
    base_epoch = parse_update_time_epoch(baseline)
    if base_epoch is None:
        return True
    return cand_epoch > base_epoch


def _normalise_cookie_path(raw_path) -> str:
    text = str(raw_path or "").strip()
    if not text or not text.startswith("/"):
        return "/"
    return text


def _path_matches(request_path: str, cookie_path: str) -> bool:
    """RFC 6265 §5.1.4 path-match check."""
    req = request_path if request_path.startswith("/") else "/" + request_path
    cpath = _normalise_cookie_path(cookie_path)
    if req == cpath:
        return True
    if not req.startswith(cpath):
        return False
    return cpath.endswith("/") or req[len(cpath)] == "/"


def _filter_cookie_records(
    data: dict, target_domain: str, *, now: float | None = None
) -> list[dict]:
    """Pick active (non-expired) cookies valid for the target domain tree."""
    target = target_domain.lstrip(".").lower()
    now_ts = time.time() if now is None else float(now)
    cookie_data = data.get("cookie_data")
    if not isinstance(cookie_data, dict):
        return []
    out: list[dict] = []
    for bucket in cookie_data.values():
        if not isinstance(bucket, list):
            continue
        for c in bucket:
            if not isinstance(c, dict):
                continue
            dom = (c.get("domain") or "").lstrip(".").lower()
            if not dom or not _domain_matches_config(dom, target):
                continue
            name = c.get("name")
            value = c.get("value")
            if not (name and value):
                continue
            is_session = c.get("session") is True
            exp_ts = _normalise_epoch(c.get("expirationDate"))
            if not is_session and exp_ts is not None and exp_ts < now_ts:
                continue
            record: dict = {
                "name": name,
                "value": value,
                "domain": dom,
                "path": _normalise_cookie_path(c.get("path")),
                "secure": bool(c.get("secure")),
            }
            if exp_ts is not None:
                record["expiration_date"] = exp_ts
            out.append(record)
    return out


def _count_domain_cookie_records(data: dict, target_domain: str) -> int:
    """Count non-empty cookies matching `target_domain` before expiry filtering."""
    target = target_domain.lstrip(".").lower()
    cookie_data = data.get("cookie_data")
    if not isinstance(cookie_data, dict):
        return 0
    count = 0
    for bucket in cookie_data.values():
        if not isinstance(bucket, list):
            continue
        for c in bucket:
            if not isinstance(c, dict):
                continue
            dom = (c.get("domain") or "").lstrip(".").lower()
            if not dom or not _domain_matches_config(dom, target):
                continue
            if c.get("name") and c.get("value"):
                count += 1
    return count


def _filter_cookies(data: dict, target_domain: str) -> dict[str, str]:
    return {
        rec["name"]: rec["value"]
        for rec in _filter_cookie_records(data, target_domain)
    }


def _record_expiration(rec: dict) -> float | None:
    if "expiration_date" in rec:
        return _normalise_epoch(rec.get("expiration_date"))
    return _normalise_epoch(rec.get("expirationDate"))


def _should_replace_cookie(existing: dict, candidate: dict) -> bool:
    """Prefer more specific path, then domain, then newer expiry, then later."""
    ex_spec = (
        len(_normalise_cookie_path(existing.get("path"))),
        len((existing.get("domain") or "").lstrip(".").lower()),
    )
    cand_spec = (
        len(_normalise_cookie_path(candidate.get("path"))),
        len((candidate.get("domain") or "").lstrip(".").lower()),
    )
    if cand_spec != ex_spec:
        return cand_spec > ex_spec
    ex_exp = _record_expiration(existing)
    cand_exp = _record_expiration(candidate)
    if ex_exp is not None and cand_exp is not None and cand_exp != ex_exp:
        return cand_exp > ex_exp
    return True


def build_cookie_header(cookie_config: dict | None, url: str) -> str:
    """Build a deduplicated Cookie header valid for `url`'s scheme/host/path."""
    if not cookie_config:
        return ""
    parsed = urllib.parse.urlparse(str(url or ""))
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    req_path = parsed.path or "/"
    if not host:
        return ""
    raw_records = cookie_config.get("cookie_records")
    if isinstance(raw_records, list) and raw_records:
        selected: dict[str, dict] = {}
        for rec in raw_records:
            if not isinstance(rec, dict):
                continue
            name = rec.get("name")
            value = rec.get("value")
            if not (name and value):
                continue
            if not _host_matches_cookie_domain(host, rec.get("domain", "")):
                continue
            if bool(rec.get("secure")) and scheme != "https":
                continue
            if not _path_matches(req_path, rec.get("path", "/")):
                continue
            if name not in selected or _should_replace_cookie(selected[name], rec):
                selected[name] = rec
        return "; ".join(f"{name}={rec['value']}" for name, rec in selected.items())
    if "cookies" in cookie_config and _host_matches_cookie_domain(
        host, cookie_config.get("domain", "")
    ):
        return "; ".join(
            f"{name}={value}" for name, value in cookie_config["cookies"].items()
        )
    return ""


def get_domain_cookies_with_meta(domain: str, verbose: bool = True) -> dict | None:
    """Return CookieCloud cookies for `domain` plus snapshot `update_time`."""
    target = (domain or "").strip().lstrip(".").lower()
    if not target:
        return None
    auth = _auth_config()
    if not auth:
        return None

    cache_key = (auth["server"], auth["uuid"], target)
    if cache_key in _domain_meta_cache:
        return _domain_meta_cache[cache_key]

    data = _get_payload(auth)
    if not data:
        return None

    update_time = normalise_update_time(data.get("update_time"))
    raw_matched = _count_domain_cookie_records(data, target)
    cookie_records = _filter_cookie_records(data, target)
    expired_count = max(0, raw_matched - len(cookie_records))
    snapshot_desc = (
        f"update_time={update_time}, {format_update_time_age(update_time)}"
        if update_time
        else "update_time=unknown"
    )
    if not cookie_records:
        if verbose:
            detail = f"{expired_count} expired, " if expired_count else ""
            print(
                f"  cookiecloud: no active cookies matched domain {target!r} "
                f"({detail}{snapshot_desc})",
                file=sys.stderr,
            )
        return None

    result = {
        "cookies": {rec["name"]: rec["value"] for rec in cookie_records},
        "cookie_records": cookie_records,
        "domain": target,
        "update_time": update_time,
    }
    _domain_meta_cache[cache_key] = result
    _domain_cache[cache_key] = {
        "cookies": result["cookies"],
        "cookie_records": result["cookie_records"],
        "domain": target,
    }
    if verbose:
        expired_note = f", {expired_count} expired filtered" if expired_count else ""
        print(
            f"  cookiecloud: {len(cookie_records)} cookies pulled "
            f"(domain {target!r}{expired_note}, {snapshot_desc})",
            file=sys.stderr,
        )
    return result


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

    meta = get_domain_cookies_with_meta(target, verbose=verbose)
    if not meta:
        return None
    return _domain_cache[cache_key]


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
    _domain_meta_cache.clear()


if __name__ == "__main__":
    cfg = get_ezproxy_config()
    if not cfg:
        print("cookiecloud: not configured or fetch failed", file=sys.stderr)
        sys.exit(1)
    print(f"domain:    {cfg['domain']}")
    print(f"login_url: {cfg['login_url']}")
    print(f"cookies:   {sorted(cfg['cookies'].keys())}")
    sys.exit(0)
