"""Unit tests for WeLib search, member fast-download, CookieCloud domain scoping,
and book_source routing in download.py."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
COOKIECLOUD = PLUGIN_ROOT / "scripts" / "download" / "cookiecloud.py"
WELIB = PLUGIN_ROOT / "scripts" / "download" / "welib.py"
DOWNLOAD = PLUGIN_ROOT / "scripts" / "download" / "download.py"


@pytest.fixture(autouse=True)
def _isolate_quasi_data_dir(tmp_path, monkeypatch):
    """Ensure tests never read or write the real ~/.cache/quasi/ state files."""
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(tmp_path / "quasi-data"))


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(str(path.parent))
    return mod


def _readable_pdf_bytes(text: str = "Durkheim sociology monograph") -> bytes:
    fitz = pytest.importorskip("pymupdf")
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


class _FakeResponse:
    def __init__(self, status_code: int = 200, text: str = "", headers=None, json_data=None):
        self.status_code = status_code
        self.text = text
        self.headers = dict(headers or {})
        self._json_data = json_data

    def json(self):
        if self._json_data is not None:
            return self._json_data
        return json.loads(self.text)


SAMPLE_WELIB_SEARCH_HTML = """
<!doctype html>
<html>
<head><title>Gianfranco Poggi Durkheim - Search - WeLib</title></head>
<body>
<main>
  <div class="flex flex-wrap">
    <div>
      <a href="/md5/6e3f5dbe8aa6f23bde22261a0e0c4b52">
        <img data-title="Durkheim (Founders of Modern Political and Social Thought)"
             data-author="Poggi, Gianfranco" />
      </a>
    </div>
    <div>
      <a href="/md5/6e3f5dbe8aa6f23bde22261a0e0c4b52">
        <h2>Durkheim (Founders of Modern Political and Social Thought)</h2>
      </a>
      <p><a href="/search?q=Poggi">Poggi, Gianfranco</a></p>
      <div class="mb-1 overflow-x-auto whitespace-nowrap">
        <span class="uppercase">epub · PDF</span>
        <span>· English</span>
        <span>· 2000</span>
        <span>· 11.5 MB</span>
      </div>
    </div>
  </div>
  <div class="flex flex-wrap">
    <div>
      <a href="/md5/d8a961b73b62ee75e5f5c875f40dafcd">
        <img data-title="Modern Devletin Gelişimi" data-author="" />
      </a>
    </div>
    <div>
      <a href="/md5/d8a961b73b62ee75e5f5c875f40dafcd">
        <h2>Modern Devletin Gelişimi</h2>
      </a>
      <div class="mb-1 overflow-x-auto whitespace-nowrap">
        <span>pdf</span>
        <span>· 2.5 MB</span>
      </div>
    </div>
  </div>
</main>
</body>
</html>
"""


def test_cookiecloud_domain_cookies_work_without_ezproxy_vars(monkeypatch):
    mod = _load_module(COOKIECLOUD, "cc_domain_only_under_test")
    monkeypatch.setenv("QUASI_COOKIECLOUD_SERVER", "https://cc.example.com")
    monkeypatch.setenv("QUASI_COOKIECLOUD_UUID", "u1")
    monkeypatch.setenv("QUASI_COOKIECLOUD_PASSWORD", "p1")
    monkeypatch.delenv("QUASI_COOKIECLOUD_EZPROXY_DOMAIN", raising=False)
    monkeypatch.delenv("QUASI_COOKIECLOUD_EZPROXY_BASE_URL", raising=False)

    fetch_calls = []

    def fake_fetch(cfg, timeout=15):
        fetch_calls.append(cfg)
        return {
            "cookie_data": {
                "welib.gl": [
                    {"domain": "welib.gl", "name": "session", "value": "s1"},
                    {"domain": "welib.gl", "name": "aa_account_id2", "value": "a1"},
                ],
                "other.org": [
                    {"domain": "other.org", "name": "unrelated", "value": "x"},
                ],
            }
        }

    monkeypatch.setattr(mod, "_fetch", fake_fetch)
    assert mod.is_cookiecloud_configured() is True
    assert mod.get_ezproxy_config(verbose=False) is None

    first = mod.get_domain_cookies("welib.gl", verbose=False)
    second = mod.get_domain_cookies("welib.gl", verbose=False)
    assert first is second
    assert len(fetch_calls) == 1
    assert first["cookies"] == {"session": "s1", "aa_account_id2": "a1"}

    # Host scoping: never emit welib.gl cookies for a third-party CDN.
    assert mod.build_cookie_header(first, "https://welib.gl/search?q=test") == "session=s1; aa_account_id2=a1"
    assert mod.build_cookie_header(first, "https://y-cdn-y.com/hs3/file.pdf") == ""
    assert mod.build_cookie_header(first, "https://evil-welib.gl/x") == ""

    mod.invalidate_cache()
    mod.get_domain_cookies("welib.gl", verbose=False)
    assert len(fetch_calls) == 2


def test_welib_base_url_normalisation_and_validation(monkeypatch):
    mod = _load_module(WELIB, "welib_url_under_test")
    monkeypatch.delenv("QUASI_WELIB_BASE_URL", raising=False)
    assert mod.get_welib_base_url() == "https://welib.gl"
    assert mod.normalise_welib_base_url("welib.st/") == "https://welib.st"
    assert mod.normalise_welib_base_url("http://127.0.0.1:8080/foo") == "http://127.0.0.1:8080"
    assert mod.normalise_welib_base_url("https://user:pass@welib.gl") == ""
    assert mod.normalise_welib_base_url("ftp://welib.gl") == ""

    monkeypatch.setenv("QUASI_WELIB_BASE_URL", "https://user:pass@welib.gl")
    cfg, err = mod.load_welib_config(verbose=False)
    assert cfg is None and err == "welib_invalid_base_url"


def test_welib_response_gate_classifier_distinguishes_gates_and_cdn_redirects():
    mod = _load_module(WELIB, "welib_gate_under_test")
    base = "https://welib.gl"

    assert mod.classify_welib_response(
        _FakeResponse(302, headers={"Location": "/verify_captcha"}), base
    ) == "welib_captcha_required"
    assert mod.classify_welib_response(
        _FakeResponse(302, headers={"Location": "/account?return_url=/donate"}), base
    ) == "welib_session_expired"
    assert mod.classify_welib_response(
        _FakeResponse(403, headers={"cf-mitigated": "challenge", "server": "cloudflare"}), base
    ) == "welib_cloudflare_challenge"
    assert mod.classify_welib_response(
        _FakeResponse(200, text="<html><title>Verify you are human by completing the action below. - WeLib</title></html>"),
        base,
    ) == "welib_captcha_required"
    # Third-party CDN redirects must never trip same-host /account or /login rules.
    assert mod.classify_welib_response(
        _FakeResponse(302, headers={"Location": "https://y-cdn-y.com/account/book.pdf"}), base
    ) is None


def test_welib_search_parser_extracts_native_format_and_optional_metadata():
    mod = _load_module(WELIB, "welib_parse_under_test")
    results, explicit_empty = mod.parse_welib_search_html(SAMPLE_WELIB_SEARCH_HTML)

    assert explicit_empty is False
    assert results == [
        {
            "md5": "6e3f5dbe8aa6f23bde22261a0e0c4b52",
            "title": "Durkheim (Founders of Modern Political and Social Thought)",
            "author": "Poggi, Gianfranco",
            "publisher": "",
            "year": "2000",
            "language": "English",
            "format": "epub",
            "size": "11.5 MB",
        },
        {
            "md5": "d8a961b73b62ee75e5f5c875f40dafcd",
            "title": "Modern Devletin Gelişimi",
            "author": "",
            "publisher": "",
            "year": "",
            "language": "",
            "format": "pdf",
            "size": "2.5 MB",
        },
    ]

    empty_results, is_empty = mod.parse_welib_search_html(
        "<html><body><main>No files found. Try fewer terms.</main></body></html>"
    )
    assert empty_results == [] and is_empty is True

    broken_results, is_broken_empty = mod.parse_welib_search_html(
        "<html><body><main>Temporary upstream hiccup</main></body></html>"
    )
    assert broken_results == [] and is_broken_empty is False


def test_welib_search_captcha_respects_snapshot_breaker_and_no_blind_retry(monkeypatch, tmp_path):
    mod = _load_module(WELIB, "welib_search_refresh_under_test")
    t1 = "2026-12-28T14:00:00Z"
    t2 = "2026-12-28T14:15:00Z"
    breaker_file = tmp_path / "quasi-data" / "welib-breaker.state"

    # Case 1: In-flight captcha where CookieCloud ALREADY has strictly newer T2 -> clears breaker and retries once.
    configs = [
        ({"base_url": "https://welib.gl", "host": "welib.gl", "cookies": {"session": "old"}, "cookie_records": [], "update_time": t1}, None),
        ({"base_url": "https://welib.gl", "host": "welib.gl", "cookies": {"session": "fresh"}, "cookie_records": [], "update_time": t2}, None),
    ]
    load_calls = []

    def fake_load_upgrade(*, refresh=False, verbose=True):
        load_calls.append(refresh)
        return configs[1 if refresh else 0]

    monkeypatch.setattr(mod, "load_welib_config", fake_load_upgrade)
    responses = [
        _FakeResponse(302, headers={"Location": "/verify_captcha"}),
        _FakeResponse(200, text=SAMPLE_WELIB_SEARCH_HTML),
    ]
    seen_urls = []

    def fake_req(method, url, *, cookie_config=None, timeout=30, stream=False, allow_redirects=False, headers=None, throttle_kind="download"):
        seen_urls.append((url, cookie_config["cookies"]["session"], allow_redirects, throttle_kind))
        return responses.pop(0)

    monkeypatch.setattr(mod, "welib_request", fake_req)
    res = mod.search_welib("Gianfranco Poggi Durkheim", fmt=["epub", "pdf"], lang="en", limit=5)

    assert res["success"] is True
    assert res["source"] == "welib"
    assert res["count"] == 2
    assert load_calls == [False, True]
    assert [u[1] for u in seen_urls] == ["old", "fresh"]
    assert seen_urls[0][2] is False
    assert seen_urls[0][3] == "search"
    assert "&ext=epub&ext=pdf" in seen_urls[0][0]
    assert "&lang=en" in seen_urls[0][0]
    assert not breaker_file.exists()

    # Case 2: Same snapshot T1 -> NO second HTTP hit to WeLib, breaker persisted (no secrets).
    load_calls.clear()
    req_calls = []
    same_cfg = {
        "base_url": "https://welib.gl",
        "host": "welib.gl",
        "cookies": {"session": "secret-cookie-val"},
        "cookie_records": [],
        "update_time": t1,
    }
    monkeypatch.setattr(mod, "load_welib_config", lambda *, refresh=False, verbose=True: (load_calls.append(refresh) or (same_cfg, None)))
    monkeypatch.setattr(
        mod,
        "welib_request",
        lambda *a, **kw: req_calls.append(1) or _FakeResponse(302, headers={"Location": "/verify_captcha"}),
    )
    failed = mod.search_welib("Durkheim", fmt=["pdf"])
    assert failed["success"] is False
    assert failed["error"] == "welib_captcha_required"
    assert "Chrome" in failed["hint"]
    assert t1 in failed["hint"]
    assert "CookieCloud" in failed["hint"]
    assert "secret-cookie-val" not in failed["hint"]
    assert len(req_calls) == 1
    assert load_calls == [False, True]
    assert breaker_file.exists()
    raw_breaker = breaker_file.read_text(encoding="utf-8")
    assert "secret-cookie-val" not in raw_breaker
    assert "session" not in raw_breaker
    breaker_data = json.loads(raw_breaker)
    assert breaker_data["error"] == "welib_captcha_required"
    assert breaker_data["snapshot_update_time"] == t1

    # Case 3: Subsequent call while snapshot is still T1 -> fail-fast with 0 HTTP requests to WeLib.
    load_calls.clear()
    req_calls.clear()
    blocked = mod.search_welib("Durkheim", fmt=["pdf"])
    assert blocked["success"] is False
    assert blocked["error"] == "welib_captcha_required"
    assert t1 in blocked["hint"]
    assert req_calls == []
    assert load_calls == [True]
    assert breaker_file.exists()

    # Case 4: User syncs CookieCloud -> T2 > T1 -> breaker auto-clears and search proceeds.
    newer_cfg = {**same_cfg, "cookies": {"session": "new-session"}, "update_time": t2}
    monkeypatch.setattr(mod, "load_welib_config", lambda *, refresh=False, verbose=True: (newer_cfg, None))
    monkeypatch.setattr(mod, "welib_request", lambda *a, **kw: _FakeResponse(200, text=SAMPLE_WELIB_SEARCH_HTML))
    recovered = mod.search_welib("Durkheim", fmt=["epub", "pdf"])
    assert recovered["success"] is True
    assert recovered["count"] == 2
    assert not breaker_file.exists()


def test_welib_search_breaker_handles_missing_update_time_and_session_expired(monkeypatch, tmp_path):
    mod = _load_module(WELIB, "welib_search_missing_ts_under_test")
    breaker_file = tmp_path / "quasi-data" / "welib-breaker.state"
    no_ts_cfg = {"base_url": "https://welib.gl", "host": "welib.gl", "cookies": {"s": "v"}, "cookie_records": [], "update_time": None}
    req_calls = []

    monkeypatch.setattr(mod, "load_welib_config", lambda *, refresh=False, verbose=True: (no_ts_cfg, None))
    monkeypatch.setattr(
        mod,
        "welib_request",
        lambda *a, **kw: req_calls.append(1) or _FakeResponse(200, text="<title>Verify you are human - WeLib</title>"),
    )
    first = mod.search_welib("Durkheim")
    assert first["success"] is False and first["error"] == "welib_captcha_required"
    assert "未知" in first["hint"]
    assert len(req_calls) == 1
    assert json.loads(breaker_file.read_text(encoding="utf-8"))["snapshot_update_time"] is None

    # Second call with still-missing update_time -> 0 HTTP requests.
    req_calls.clear()
    second = mod.search_welib("Durkheim")
    assert second["success"] is False and second["error"] == "welib_captcha_required"
    assert req_calls == []

    # Valid update_time arriving clears breaker.
    ts_cfg = {**no_ts_cfg, "update_time": "2026-12-28T15:00:00Z"}
    monkeypatch.setattr(mod, "load_welib_config", lambda *, refresh=False, verbose=True: (ts_cfg, None))
    monkeypatch.setattr(mod, "welib_request", lambda *a, **kw: _FakeResponse(200, text=SAMPLE_WELIB_SEARCH_HTML))
    third = mod.search_welib("Durkheim")
    assert third["success"] is True and not breaker_file.exists()

    # welib_session_expired still refreshes once without tripping captcha breaker.
    responses = [
        _FakeResponse(302, headers={"Location": "/account"}),
        _FakeResponse(200, text=SAMPLE_WELIB_SEARCH_HTML),
    ]
    monkeypatch.setattr(mod, "welib_request", lambda *a, **kw: responses.pop(0))
    sess_ok = mod.search_welib("Durkheim")
    assert sess_ok["success"] is True
    assert not breaker_file.exists()


def test_welib_search_cloudflare_challenge_also_trips_breaker(monkeypatch, tmp_path):
    mod = _load_module(WELIB, "welib_search_cf_breaker_under_test")
    t1 = "2026-12-28T12:00:00Z"
    cfg = {"base_url": "https://welib.gl", "host": "welib.gl", "cookies": {"s": "v"}, "cookie_records": [], "update_time": t1}
    req_calls = []

    monkeypatch.setattr(mod, "load_welib_config", lambda *, refresh=False, verbose=True: (cfg, None))
    monkeypatch.setattr(
        mod,
        "welib_request",
        lambda *a, **kw: req_calls.append(1) or _FakeResponse(403, headers={"cf-mitigated": "challenge", "server": "cloudflare"}),
    )
    first = mod.search_welib("Durkheim")
    assert first["success"] is False and first["error"] == "welib_cloudflare_challenge"
    assert len(req_calls) == 1

    req_calls.clear()
    second = mod.search_welib("Durkheim")
    assert second["success"] is False and second["error"] == "welib_cloudflare_challenge"
    assert req_calls == []


def test_cookiecloud_expiry_path_secure_dedup_and_meta_redaction(monkeypatch, capsys):
    mod = _load_module(COOKIECLOUD, "cookiecloud_hardening_under_test")
    now_ts = 1_766_936_000.0
    data = {
        "update_time": "2026-12-28T15:00:00Z",
        "cookie_data": {
            "welib.gl": [
                {"domain": ".welib.gl", "name": "expired_sec", "value": "v1", "path": "/", "expirationDate": now_ts - 60},
                {"domain": "welib.gl", "name": "expired_ms", "value": "v2", "path": "/", "expirationDate": (now_ts - 60) * 1000},
                {"domain": "welib.gl", "name": "valid_sec", "value": "vs", "path": "/", "expirationDate": now_ts + 3600},
                {"domain": "welib.gl", "name": "valid_ms", "value": "vm", "path": "/", "expirationDate": (now_ts + 7200) * 1000},
                {"domain": "welib.gl", "name": "sess_none", "value": "sn", "path": "/", "expirationDate": None},
                {"domain": "welib.gl", "name": "sess_zero", "value": "sz", "path": "/", "expirationDate": 0},
                {"domain": "welib.gl", "name": "sess_missing", "value": "sm", "path": "/"},
                {"domain": "welib.gl", "name": "sess_flag", "value": "sf", "path": "/", "session": True, "expirationDate": now_ts - 3600},
                {"domain": "welib.gl", "name": "bool_exp", "value": "sb", "path": "/", "expirationDate": True},
            ]
        },
    }
    records = mod._filter_cookie_records(data, "welib.gl", now=now_ts)
    names = {r["name"] for r in records}
    assert names == {
        "valid_sec",
        "valid_ms",
        "sess_none",
        "sess_zero",
        "sess_missing",
        "sess_flag",
        "bool_exp",
    }

    # Path prefix boundary, secure flag (no fallback leak to `cookies`), and dedup priority.
    cfg = {
        "domain": "welib.gl",
        "cookies": {"tok": "SHOULD_NOT_LEAK"},
        "cookie_records": [
            {"domain": "welib.gl", "name": "tok", "value": "root_old", "path": "/", "secure": True, "expiration_date": now_ts + 100},
            {"domain": "welib.gl", "name": "tok", "value": "root_new", "path": "/", "secure": True, "expiration_date": now_ts + 500},
            {"domain": "sub.welib.gl", "name": "tok", "value": "sub_dom", "path": "/", "secure": True, "expiration_date": now_ts + 10},
            {"domain": "welib.gl", "name": "tok", "value": "api_path", "path": "/api", "secure": True, "expiration_date": now_ts + 5},
            {"domain": "welib.gl", "name": "plain", "value": "ok", "path": "/api/", "secure": False},
            {"domain": "welib.gl", "name": "tie", "value": "first", "path": "/"},
            {"domain": "welib.gl", "name": "tie", "value": "second", "path": "/"},
        ],
    }
    assert mod.build_cookie_header(cfg, "https://sub.welib.gl/api/v1") == "tok=api_path; plain=ok; tie=second"
    assert mod.build_cookie_header(cfg, "https://sub.welib.gl/apiv2") == "tok=sub_dom; tie=second"
    assert mod.build_cookie_header(cfg, "https://welib.gl/search") == "tok=root_new; tie=second"
    assert mod.build_cookie_header(cfg, "http://welib.gl/api/v1") == "plain=ok; tie=second"
    assert mod.build_cookie_header(cfg, "http://welib.gl/search") == "tie=second"
    only_secure = {
        "domain": "welib.gl",
        "cookies": {"secret_tok": "LEAK"},
        "cookie_records": [{"domain": "welib.gl", "name": "secret_tok", "value": "LEAK", "path": "/", "secure": True}],
    }
    assert mod.build_cookie_header(only_secure, "http://welib.gl/search") == ""

    # update_time helpers (Python 3.9 Z-suffix safe).
    assert mod.normalise_update_time("2026-12-28T15:00:00Z") == "2026-12-28T15:00:00Z"
    assert mod.is_update_time_newer("2026-12-28T15:00:01Z", "2026-12-28T15:00:00Z") is True
    assert mod.is_update_time_newer("2026-12-28T15:00:00Z", "2026-12-28T15:00:00Z") is False
    assert mod.is_update_time_newer("2026-12-28T14:59:59Z", "2026-12-28T15:00:00Z") is False
    assert mod.is_update_time_newer(None, None) is False
    assert mod.is_update_time_newer("2026-12-28T15:00:00Z", None) is True
    assert mod.format_update_time_age("2026-12-28T15:00:00Z", now=mod.parse_update_time_epoch("2026-12-28T15:12:00Z")) == "12 分钟前"

    # get_domain_cookies_with_meta preserves update_time, keeps get_domain_cookies 3-key shape, redacts secrets.
    monkeypatch.setenv("QUASI_COOKIECLOUD_SERVER", "https://secret-cc.example")
    monkeypatch.setenv("QUASI_COOKIECLOUD_UUID", "secret-uuid-123")
    monkeypatch.setenv("QUASI_COOKIECLOUD_PASSWORD", "secret-pass-456")
    monkeypatch.setattr(mod, "_fetch", lambda cfg, timeout=15: {
        "update_time": "2026-12-28T15:00:00.000Z",
        "cookie_data": {
            "welib.gl": [
                {"domain": "welib.gl", "name": "super_secret_name", "value": "super_secret_val", "path": "/", "session": True},
                {"domain": "welib.gl", "name": "old_expired", "value": "gone", "path": "/", "expirationDate": 1_000_000},
            ]
        },
    })
    meta = mod.get_domain_cookies_with_meta("welib.gl", verbose=True)
    plain = mod.get_domain_cookies("welib.gl", verbose=True)
    err_out = capsys.readouterr().err
    assert meta is not None and meta["update_time"] == "2026-12-28T15:00:00Z"
    assert plain is not None and set(plain.keys()) == {"cookies", "cookie_records", "domain"}
    assert "1 cookies pulled" in err_out
    assert "1 expired filtered" in err_out
    assert "2026-12-28T15:00:00Z" in err_out
    for forbidden in ("super_secret_name", "super_secret_val", "old_expired", "secret-cc.example", "secret-uuid-123", "secret-pass-456"):
        assert forbidden not in err_out


@pytest.mark.parametrize(
    ("initial_state", "interval", "current_time", "expected_wait", "expected_sleeps", "expected_final_state"),
    [
        (None, 5.0, 100.0, 0.0, [], "100.0"),
        ("90.0", 5.0, 100.0, 0.0, [], "100.0"),
        ("97.5", 5.0, 100.0, 2.5, [2.5], "100.0"),
        ("999.0", 5.0, 100.0, 5.0, [5.0], "100.0"),
        ("99.0", 0.0, 100.0, 0.0, [], "99.0"),
        ("corrupt", 2.0, 100.0, 0.0, [], "100.0"),
    ],
)
def test_welib_throttle_single_process_cases(
    tmp_path, initial_state, interval, current_time, expected_wait, expected_sleeps, expected_final_state
):
    mod = _load_module(WELIB, "welib_throttle_single_under_test")
    state = tmp_path / "welib-throttle.state"
    if initial_state is not None:
        state.write_text(initial_state)
    sleeps: list[float] = []
    waited = mod.welib_throttle(
        "search",
        state_path=state,
        interval=interval,
        now=lambda: current_time,
        sleep=sleeps.append,
    )
    assert waited == expected_wait
    assert sleeps == expected_sleeps
    assert state.read_text().strip() == expected_final_state


def test_welib_throttle_env_and_cross_process_serialization(tmp_path, monkeypatch):
    mod = _load_module(WELIB, "welib_throttle_xproc_under_test")
    monkeypatch.setenv("QUASI_WELIB_SEARCH_INTERVAL", "6.5")
    monkeypatch.setenv("QUASI_WELIB_DOWNLOAD_INTERVAL", "bad")
    assert mod.get_welib_throttle_interval("search") == 6.5
    assert mod.get_welib_throttle_interval("download") == mod.WELIB_DOWNLOAD_MIN_INTERVAL

    state = tmp_path / "welib-throttle.state"
    worker = tmp_path / "welib_throttle_worker.py"
    worker.write_text(
        "import sys, time, importlib.util\n"
        "from pathlib import Path\n"
        "path = sys.argv[1]\n"
        "sys.path.insert(0, str(Path(path).parent))\n"
        "spec = importlib.util.spec_from_file_location('wl_worker', path)\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "mod.welib_throttle('search', state_path=sys.argv[2], interval=0.6)\n"
        "sys.stdout.write(repr(time.time()))\n"
    )
    procs = [
        subprocess.Popen(
            [sys.executable, str(worker), str(WELIB), str(state)],
            stdout=subprocess.PIPE,
            text=True,
        )
        for _ in range(3)
    ]
    times = sorted(float(p.communicate()[0]) for p in procs)
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert all(g >= 0.45 for g in gaps), f"WeLib throttle passes too close together: {gaps}"


def test_welib_request_passes_throttle_kind_and_scopes_cookies(monkeypatch):
    mod = _load_module(WELIB, "welib_request_throttle_under_test")
    calls = []
    monkeypatch.setattr(mod, "welib_throttle", lambda kind="download", **kw: calls.append(kind) or 0.0)
    monkeypatch.setattr(mod, "_HAS_CFFI", False)

    sent = []

    def fake_requests_request(method, url, headers=None, timeout=30, allow_redirects=False, stream=False):
        sent.append((method, url, dict(headers or {}), allow_redirects))
        return _FakeResponse(200, text="ok")

    monkeypatch.setattr(mod.requests, "request", fake_requests_request)
    cfg = {
        "domain": "welib.gl",
        "cookie_records": [
            {"domain": "welib.gl", "name": "tok", "value": "v", "path": "/", "secure": True},
        ],
    }
    mod.welib_request("GET", "https://welib.gl/search?q=x", cookie_config=cfg, throttle_kind="search")
    mod.welib_request("GET", "https://welib.gl/md5/abc", cookie_config=cfg)
    mod.welib_request("GET", "http://welib.gl/search?q=x", cookie_config=cfg, throttle_kind="search")

    assert calls == ["search", "download", "search"]
    assert sent[0][2]["Cookie"] == "tok=v"
    assert sent[1][2]["Cookie"] == "tok=v"
    assert "Cookie" not in sent[2][2]


def test_welib_candidate_ranking_prefers_epub_and_demotes_scan_hints_without_dropping(monkeypatch):
    mod = _load_module(WELIB, "welib_ranking_under_test")
    html = """
    <html><body><main>
      <div class="flex flex-wrap">
        <div><a href="/md5/11111111111111111111111111111111"><img data-title="Scanned Book" data-publisher="Google Books" /></a></div>
        <div><a href="/md5/11111111111111111111111111111111"><h2>Scanned Book</h2></a>
          <div class="overflow-x-auto"><span>pdf</span><span>· English</span><span>· 1995</span><span>· 20 MB</span></div>
        </div>
      </div>
      <div class="flex flex-wrap">
        <div><a href="/md5/22222222222222222222222222222222"><img data-title="Google Books and Copyright" /></a></div>
        <div><a href="/md5/22222222222222222222222222222222"><h2>Google Books and Copyright</h2></a>
          <div class="overflow-x-auto"><span>pdf</span><span>· English</span><span>· 2020</span><span>· 5 MB</span></div>
        </div>
      </div>
      <div class="flex flex-wrap">
        <div><a href="/md5/33333333333333333333333333333333"><img data-title="Clean EPUB" /></a></div>
        <div><a href="/md5/33333333333333333333333333333333"><h2>Clean EPUB</h2></a>
          <div class="overflow-x-auto"><span>epub · PDF</span><span>· English</span><span>· 2020</span><span>· 1.2 MB</span></div>
        </div>
      </div>
    </main></body></html>
    """
    parsed, _ = mod.parse_welib_search_html(html)
    assert parsed[0]["publisher"] == "Google Books"
    assert parsed[0]["scan_hint"] == "Google Books"
    # Title mentioning "Google Books" must NOT be flagged as a scan.
    assert "scan_hint" not in parsed[1]
    assert "scan_hint" not in parsed[2]

    cfg = {"base_url": "https://welib.gl", "host": "welib.gl", "cookies": {"s": "v"}, "cookie_records": [], "update_time": "2026-12-28T15:00:00Z"}
    monkeypatch.setattr(mod, "load_welib_config", lambda **kw: (cfg, None))
    monkeypatch.setattr(mod, "welib_request", lambda *a, **kw: _FakeResponse(200, text=html))

    # Default multi-format search (epub first) ranks EPUB ahead of clean PDF ahead of scanned PDF, even with limit=2.
    ranked_default = mod.search_welib("test", fmt=["epub", "pdf"], limit=2)
    assert [r["md5"] for r in ranked_default["results"]] == [
        "33333333333333333333333333333333",
        "22222222222222222222222222222222",
    ]
    ranked_all = mod.search_welib("test", fmt=["epub", "pdf"], limit=5)
    assert [r["md5"] for r in ranked_all["results"]] == [
        "33333333333333333333333333333333",
        "22222222222222222222222222222222",
        "11111111111111111111111111111111",
    ]

    # Explicit single-format PDF query preserves PDF order except gentle scan demotion; never drops unique scan.
    only_scan_html = """
    <html><body><main>
      <div class="flex flex-wrap">
        <div><a href="/md5/11111111111111111111111111111111"><img data-title="Only Scan" data-publisher="Google Books" /></a></div>
        <div><a href="/md5/11111111111111111111111111111111"><h2>Only Scan</h2></a>
          <div class="overflow-x-auto"><span>pdf</span><span>· 10 MB</span></div>
        </div>
      </div>
    </main></body></html>
    """
    monkeypatch.setattr(mod, "welib_request", lambda *a, **kw: _FakeResponse(200, text=only_scan_html))
    only_res = mod.search_welib("only", fmt=["pdf"], limit=5)
    assert only_res["count"] == 1
    assert only_res["results"][0]["scan_hint"] == "Google Books"


def test_welib_fast_download_path_parser_excludes_convert_and_other_md5():
    mod = _load_module(WELIB, "welib_fast_paths_under_test")
    md5 = "6e3f5dbe8aa6f23bde22261a0e0c4b52"
    detail_html = f"""
    <div id="md5-panel-downloads">
      <a href="/fast_download/{md5}/0/0">Download</a>
      <a href="/fast_download/{md5}/0/0/convert/epub">EPUB</a>
      <a href="/fast_download/{md5}/0/1">Server 2</a>
      <a href="/fast_download/{md5}/0/0">Duplicate</a>
      <a href="/fast_download/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/0/0">Other book</a>
    </div>
    """
    assert mod.parse_welib_fast_download_paths(detail_html, md5) == [
        f"/fast_download/{md5}/0/0",
        f"/fast_download/{md5}/0/1",
    ]


def test_welib_resolve_fast_download_handles_redirect_and_quota_and_gates(monkeypatch):
    mod = _load_module(WELIB, "welib_resolve_under_test")
    md5 = "6e3f5dbe8aa6f23bde22261a0e0c4b52"
    cfg = {"base_url": "https://welib.gl", "host": "welib.gl", "cookies": {"session": "s"}, "cookie_records": []}

    monkeypatch.setattr(
        mod,
        "welib_request",
        lambda *a, **kw: _FakeResponse(302, headers={"Location": "https://y-cdn-y.com/hs3/book.pdf"}),
    )
    assert mod.resolve_welib_fast_download_url("https://welib.gl", f"/fast_download/{md5}/0/0", md5, cfg) == (
        "https://y-cdn-y.com/hs3/book.pdf",
        None,
    )

    monkeypatch.setattr(
        mod,
        "welib_request",
        lambda *a, **kw: _FakeResponse(200, text="<html><body>You’ve run out of fast downloads for today.</body></html>"),
    )
    assert mod.resolve_welib_fast_download_url("https://welib.gl", f"/fast_download/{md5}/0/0", md5, cfg) == (
        None,
        "welib_quota_exhausted",
    )

    monkeypatch.setattr(
        mod,
        "welib_request",
        lambda *a, **kw: _FakeResponse(302, headers={"Location": "/account?return_url=/donate"}),
    )
    assert mod.resolve_welib_fast_download_url("https://welib.gl", f"/fast_download/{md5}/0/0", md5, cfg) == (
        None,
        "welib_session_expired",
    )


def test_download_from_welib_happy_path_and_no_cookies_on_cdn(tmp_path, monkeypatch):
    mod = _load_module(DOWNLOAD, "download_welib_happy_under_test")
    md5 = "6e3f5dbe8aa6f23bde22261a0e0c4b52"
    pdf_bytes = _readable_pdf_bytes()
    cfg = {
        "base_url": "https://welib.gl",
        "host": "welib.gl",
        "cookies": {"session": "secret-session"},
        "cookie_records": [{"domain": "welib.gl", "name": "session", "value": "secret-session", "path": "/"}],
    }

    monkeypatch.setattr(mod, "load_welib_config", lambda **kw: (cfg, None))
    monkeypatch.setattr(
        mod,
        "get_welib_md5_summary",
        lambda base, m, c: ({"is_member": 1, "downloads_left": 24, "download_still_active": 0}, None),
    )
    monkeypatch.setattr(
        mod,
        "resolve_welib_fast_download_url",
        lambda base, path, m, c: ("https://y-cdn-y.com/hs3/book.pdf", None),
    )

    cdn_headers_seen = []

    def fake_stream(url, dest, *, headers=None, requester=None, allow_html=False):
        cdn_headers_seen.append((url, dict(headers or {})))
        Path(dest).write_bytes(pdf_bytes)
        return True

    monkeypatch.setattr(mod, "_stream_download", fake_stream)
    out = mod.download_from_welib(md5, output_dir=str(tmp_path), filename="poggi-durkheim", fmt="pdf")

    assert out == str(tmp_path / "poggi-durkheim.pdf")
    assert Path(out).read_bytes() == pdf_bytes
    assert len(cdn_headers_seen) == 1
    assert cdn_headers_seen[0][0] == "https://y-cdn-y.com/hs3/book.pdf"
    assert "Cookie" not in cdn_headers_seen[0][1]
    assert cdn_headers_seen[0][1]["Referer"] == f"https://welib.gl/fast_download/{md5}/0/0"


def test_download_from_welib_allows_active_redownload_at_zero_left(tmp_path, monkeypatch):
    mod = _load_module(DOWNLOAD, "download_welib_active_under_test")
    md5 = "6e3f5dbe8aa6f23bde22261a0e0c4b52"
    pdf_bytes = _readable_pdf_bytes()
    cfg = {"base_url": "https://welib.gl", "host": "welib.gl", "cookies": {"session": "s"}, "cookie_records": []}

    monkeypatch.setattr(mod, "load_welib_config", lambda **kw: (cfg, None))
    monkeypatch.setattr(
        mod,
        "get_welib_md5_summary",
        lambda base, m, c: ({"is_member": 1, "downloads_left": 0, "download_still_active": 1}, None),
    )
    monkeypatch.setattr(
        mod,
        "resolve_welib_fast_download_url",
        lambda base, path, m, c: ("https://y-cdn-y.com/hs3/book.pdf", None),
    )

    def fake_stream(url, dest, **kw):
        Path(dest).write_bytes(pdf_bytes)
        return True

    monkeypatch.setattr(mod, "_stream_download", fake_stream)
    out = mod.download_from_welib(md5, output_dir=str(tmp_path), filename="poggi", fmt="pdf")
    assert out == str(tmp_path / "poggi.pdf")


def test_download_from_welib_quota_exhausted_falls_back_to_libgen_then_raises(tmp_path, monkeypatch):
    mod = _load_module(DOWNLOAD, "download_welib_quota_under_test")
    md5 = "6e3f5dbe8aa6f23bde22261a0e0c4b52"
    pdf_bytes = _readable_pdf_bytes()
    cfg = {"base_url": "https://welib.gl", "host": "welib.gl", "cookies": {"session": "s"}, "cookie_records": []}

    monkeypatch.setattr(mod, "load_welib_config", lambda **kw: (cfg, None))
    monkeypatch.setattr(
        mod,
        "get_welib_md5_summary",
        lambda base, m, c: ({"is_member": 1, "downloads_left": 0, "download_still_active": 0}, None),
    )
    fast_called = []
    monkeypatch.setattr(
        mod,
        "resolve_welib_fast_download_url",
        lambda *a, **kw: fast_called.append(1) or (None, None),
    )

    # Case 1: LibGen rescues exhausted WeLib quota.
    def libgen_ok(m, dest, fmt):
        Path(dest).write_bytes(pdf_bytes)
        return True

    monkeypatch.setattr(mod, "_try_libgen_download", libgen_ok)
    out = mod.download_from_welib(md5, output_dir=str(tmp_path), filename="rescued", fmt="pdf")
    assert out == str(tmp_path / "rescued.pdf")
    assert fast_called == []

    # Case 2: LibGen also fails -> raises WeLibQuotaExhausted.
    monkeypatch.setattr(mod, "_try_libgen_download", lambda *a, **kw: False)
    with pytest.raises(mod.WeLibQuotaExhausted):
        mod.download_from_welib(md5, output_dir=str(tmp_path), filename="blocked", fmt="pdf")


def test_download_from_welib_captcha_raises_when_libgen_fails(tmp_path, monkeypatch):
    mod = _load_module(DOWNLOAD, "download_welib_captcha_under_test")
    md5 = "6e3f5dbe8aa6f23bde22261a0e0c4b52"
    t1 = "2026-12-28T13:00:00Z"
    t2 = "2026-12-28T13:20:00Z"
    cfg = {"base_url": "https://welib.gl", "host": "welib.gl", "cookies": {"session": "s"}, "cookie_records": [], "update_time": t1}

    monkeypatch.setattr(mod, "load_welib_config", lambda **kw: (cfg, None))
    summary_calls = []
    monkeypatch.setattr(
        mod,
        "get_welib_md5_summary",
        lambda base, m, c: summary_calls.append(1) or ({"is_member": 1, "downloads_left": 10, "download_still_active": 0}, None),
    )
    fast_calls = []
    monkeypatch.setattr(
        mod,
        "resolve_welib_fast_download_url",
        lambda *a, **kw: fast_calls.append(1) or (None, "welib_captcha_required"),
    )
    detail_calls = []
    monkeypatch.setattr(
        mod,
        "fetch_welib_detail_fast_paths",
        lambda *a, **kw: detail_calls.append(1) or ([], None),
    )
    monkeypatch.setattr(mod, "_try_libgen_download", lambda *a, **kw: False)

    # First hit: no double-hit on fast_download, skips detail page, persists breaker.
    with pytest.raises(mod.WeLibCaptchaRequired) as exc_info:
        mod.download_from_welib(md5, output_dir=str(tmp_path), filename="gated", fmt="pdf")
    assert exc_info.value.code == "welib_captcha_required"
    assert t1 in str(exc_info.value)
    assert len(summary_calls) == 1
    assert len(fast_calls) == 1
    assert detail_calls == []

    # Second call with same snapshot T1: 0 HTTP requests to WeLib!
    summary_calls.clear()
    fast_calls.clear()
    with pytest.raises(mod.WeLibCaptchaRequired) as exc_info2:
        mod.download_from_welib(md5, output_dir=str(tmp_path), filename="gated", fmt="pdf")
    assert exc_info2.value.code == "welib_captcha_required"
    assert summary_calls == []
    assert fast_calls == []
    assert detail_calls == []

    # Newer snapshot T2 clears breaker and succeeds.
    pdf_bytes = _readable_pdf_bytes()
    newer_cfg = {**cfg, "update_time": t2}
    monkeypatch.setattr(mod, "load_welib_config", lambda **kw: (newer_cfg, None))
    monkeypatch.setattr(
        mod,
        "resolve_welib_fast_download_url",
        lambda *a, **kw: ("https://y-cdn-y.com/hs3/book.pdf", None),
    )

    def fake_stream(url, dest, **kw):
        Path(dest).write_bytes(pdf_bytes)
        return True

    monkeypatch.setattr(mod, "_stream_download", fake_stream)
    out = mod.download_from_welib(md5, output_dir=str(tmp_path), filename="recovered", fmt="pdf")
    assert out == str(tmp_path / "recovered.pdf")
    assert not (tmp_path / "quasi-data" / "welib-breaker.state").exists()


def test_download_from_welib_prints_quota_ratio_when_total_present(tmp_path, monkeypatch, capsys):
    mod = _load_module(DOWNLOAD, "download_welib_quota_fmt_under_test")
    md5 = "6e3f5dbe8aa6f23bde22261a0e0c4b52"
    pdf_bytes = _readable_pdf_bytes()
    cfg = {"base_url": "https://welib.gl", "host": "welib.gl", "cookies": {"session": "s"}, "cookie_records": [], "update_time": "2026-12-28T15:00:00Z"}

    monkeypatch.setattr(mod, "load_welib_config", lambda **kw: (cfg, None))
    monkeypatch.setattr(
        mod,
        "get_welib_md5_summary",
        lambda base, m, c: ({"is_member": 1, "downloads_left": 18, "downloads_per_day": 25, "download_still_active": 0}, None),
    )
    monkeypatch.setattr(
        mod,
        "resolve_welib_fast_download_url",
        lambda *a, **kw: ("https://y-cdn-y.com/hs3/book.pdf", None),
    )

    def fake_stream(url, dest, **kw):
        Path(dest).write_bytes(pdf_bytes)
        return True

    monkeypatch.setattr(mod, "_stream_download", fake_stream)
    out = mod.download_from_welib(md5, output_dir=str(tmp_path), filename="q1", fmt="pdf")
    assert out == str(tmp_path / "q1.pdf")
    assert "WeLib quota: 18/25 fast downloads left" in capsys.readouterr().err

    monkeypatch.setattr(
        mod,
        "get_welib_md5_summary",
        lambda base, m, c: ({"is_member": 1, "downloads_left": 7, "max_downloads": 20, "download_still_active": 0}, None),
    )
    out2 = mod.download_from_welib(md5, output_dir=str(tmp_path), filename="q2", fmt="pdf")
    assert out2 == str(tmp_path / "q2.pdf")
    assert "WeLib quota: 7/20 fast downloads left" in capsys.readouterr().err


def test_download_from_welib_stage1_and_detail_captcha_trip_breaker(tmp_path, monkeypatch):
    mod = _load_module(DOWNLOAD, "download_welib_stage_breakers_under_test")
    md5 = "6e3f5dbe8aa6f23bde22261a0e0c4b52"
    t1 = "2026-12-28T13:00:00Z"
    cfg = {"base_url": "https://welib.gl", "host": "welib.gl", "cookies": {"session": "s"}, "cookie_records": [], "update_time": t1}
    monkeypatch.setattr(mod, "load_welib_config", lambda **kw: (cfg, None))
    monkeypatch.setattr(mod, "_try_libgen_download", lambda *a, **kw: False)

    # Stage 1 summary captcha: single attempt, no fast_download hit.
    s_calls, f_calls, d_calls = [], [], []
    monkeypatch.setattr(mod, "get_welib_md5_summary", lambda *a, **kw: s_calls.append(1) or (None, "welib_captcha_required"))
    monkeypatch.setattr(mod, "resolve_welib_fast_download_url", lambda *a, **kw: f_calls.append(1) or (None, None))
    monkeypatch.setattr(mod, "fetch_welib_detail_fast_paths", lambda *a, **kw: d_calls.append(1) or ([], None))
    with pytest.raises(mod.WeLibCaptchaRequired):
        mod.download_from_welib(md5, output_dir=str(tmp_path), filename="s1", fmt="pdf")
    assert len(s_calls) == 1 and f_calls == [] and d_calls == []

    # Clear breaker and verify detail page captcha also trips breaker with 1 call.
    mod.clear_welib_breaker("https://welib.gl")
    s_calls.clear(); f_calls.clear(); d_calls.clear()
    monkeypatch.setattr(mod, "get_welib_md5_summary", lambda *a, **kw: s_calls.append(1) or ({"is_member": 1, "downloads_left": 5, "download_still_active": 0}, None))
    monkeypatch.setattr(mod, "resolve_welib_fast_download_url", lambda *a, **kw: f_calls.append(1) or (None, None))
    monkeypatch.setattr(mod, "fetch_welib_detail_fast_paths", lambda *a, **kw: d_calls.append(1) or ([], "welib_captcha_required"))
    with pytest.raises(mod.WeLibCaptchaRequired):
        mod.download_from_welib(md5, output_dir=str(tmp_path), filename="det", fmt="pdf")
    assert len(s_calls) == 1 and len(f_calls) == 1 and len(d_calls) == 1
    assert (tmp_path / "quasi-data" / "welib-breaker.state").exists()


def test_book_cli_routes_by_book_source_and_reports_welib_errors_as_json(tmp_path, monkeypatch, capsys):
    mod = _load_module(DOWNLOAD, "download_book_routing_under_test")
    md5 = "6e3f5dbe8aa6f23bde22261a0e0c4b52"

    # Invalid book_source fails closed.
    monkeypatch.setenv("QUASI_BOOK_SOURCE", "invalid")
    cand_args = SimpleNamespace(query="q", title=None, author=None, year=None, format=None, lang=None, limit=5)
    assert mod._cmd_book_candidates(cand_args) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "invalid_book_source"

    # Default book_source -> welib; captcha error produces structured JSON + exit 3.
    monkeypatch.delenv("QUASI_BOOK_SOURCE", raising=False)
    monkeypatch.setattr(
        mod,
        "download_from_welib",
        lambda **kw: (_ for _ in ()).throw(mod.WeLibCaptchaRequired("open chrome", code="welib_captcha_required")),
    )
    fetch_args = SimpleNamespace(md5=md5, slug="poggi", format="pdf", temp_dir=str(tmp_path))
    code = mod._cmd_book_fetch(fetch_args)
    payload = json.loads(capsys.readouterr().out)
    assert code == 3
    assert payload["status"] == "failed"
    assert payload["source"] == "welib"
    assert payload["error"] == "welib_captcha_required"
    assert payload["hint"] == "open chrome"

    # QUASI_BOOK_SOURCE=anna preserves AA fetch path.
    monkeypatch.setenv("QUASI_BOOK_SOURCE", "anna")
    pdf_path = tmp_path / "poggi.pdf"
    pdf_path.write_bytes(_readable_pdf_bytes())
    monkeypatch.setattr(mod, "download_from_aa", lambda **kw: str(pdf_path))
    code_aa = mod._cmd_book_fetch(fetch_args)
    payload_aa = json.loads(capsys.readouterr().out)
    assert code_aa == 0
    assert payload_aa["source"] == "anna_archive"
