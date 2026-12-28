"""Unit tests for WeLib search, member fast-download, CookieCloud domain scoping,
and book_source routing in download.py."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
COOKIECLOUD = PLUGIN_ROOT / "scripts" / "download" / "cookiecloud.py"
WELIB = PLUGIN_ROOT / "scripts" / "download" / "welib.py"
DOWNLOAD = PLUGIN_ROOT / "scripts" / "download" / "download.py"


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


def test_welib_search_refreshes_cookies_once_on_captcha_and_fails_closed(monkeypatch):
    mod = _load_module(WELIB, "welib_search_refresh_under_test")
    configs = [
        ({"base_url": "https://welib.gl", "host": "welib.gl", "cookies": {"session": "old"}, "cookie_records": []}, None),
        ({"base_url": "https://welib.gl", "host": "welib.gl", "cookies": {"session": "fresh"}, "cookie_records": []}, None),
    ]
    load_calls = []

    def fake_load(*, refresh=False, verbose=True):
        load_calls.append(refresh)
        return configs[1 if refresh else 0]

    monkeypatch.setattr(mod, "load_welib_config", fake_load)

    # First attempt hits /verify_captcha; refreshed session succeeds.
    responses = [
        _FakeResponse(302, headers={"Location": "/verify_captcha"}),
        _FakeResponse(200, text=SAMPLE_WELIB_SEARCH_HTML),
    ]
    seen_urls = []

    def fake_req(method, url, *, cookie_config=None, timeout=30, stream=False, allow_redirects=False, headers=None):
        seen_urls.append((url, cookie_config["cookies"]["session"], allow_redirects))
        return responses.pop(0)

    monkeypatch.setattr(mod, "welib_request", fake_req)
    res = mod.search_welib("Gianfranco Poggi Durkheim", fmt=["epub", "pdf"], lang="en", limit=5)

    assert res["success"] is True
    assert res["source"] == "welib"
    assert res["count"] == 2
    assert load_calls == [False, True]
    assert seen_urls[0][1] == "old" and seen_urls[1][1] == "fresh"
    assert seen_urls[0][2] is False
    assert "&ext=epub&ext=pdf" in seen_urls[0][0]
    assert "&lang=en" in seen_urls[0][0]

    # When both attempts hit /verify_captcha, fail closed with machine error + hint.
    load_calls.clear()
    monkeypatch.setattr(
        mod,
        "welib_request",
        lambda *a, **kw: _FakeResponse(302, headers={"Location": "/verify_captcha"}),
    )
    failed = mod.search_welib("Durkheim", fmt=["pdf"])
    assert failed["success"] is False
    assert failed["error"] == "welib_captcha_required"
    assert "Chrome" in failed["hint"]
    assert load_calls == [False, True]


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
    cfg = {"base_url": "https://welib.gl", "host": "welib.gl", "cookies": {"session": "s"}, "cookie_records": []}

    monkeypatch.setattr(mod, "load_welib_config", lambda **kw: (cfg, None))
    monkeypatch.setattr(
        mod,
        "get_welib_md5_summary",
        lambda base, m, c: ({"is_member": 1, "downloads_left": 10, "download_still_active": 0}, None),
    )
    monkeypatch.setattr(
        mod,
        "resolve_welib_fast_download_url",
        lambda *a, **kw: (None, "welib_captcha_required"),
    )
    monkeypatch.setattr(mod, "_try_libgen_download", lambda *a, **kw: False)

    with pytest.raises(mod.WeLibCaptchaRequired) as exc_info:
        mod.download_from_welib(md5, output_dir=str(tmp_path), filename="gated", fmt="pdf")
    assert exc_info.value.code == "welib_captcha_required"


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
