"""Tests for fincli.plugs.catalog — the plug registry API client."""

from __future__ import annotations

import io
import json
import ssl
import urllib.error

import pytest
from conftest import plug_source

from fincli import __version__
from fincli.config import Config
from fincli.core.errors import FinError, NotFound
from fincli.plugs import catalog


# --------------------------------------------------------------------------- #
# URL building / name validation
# --------------------------------------------------------------------------- #
def test_api_url_uses_configured_base_and_quotes(monkeypatch):
    monkeypatch.setattr(Config, "PLUGS_REGISTRY_URL", "https://example.test/")
    assert catalog.api_url() == "https://example.test/api/v1/plugs"
    assert (
        catalog.api_url("redis", "versions", "8.12.2-1")
        == "https://example.test/api/v1/plugs/redis/versions/8.12.2-1"
    )
    assert catalog.api_url(q="a b&c") == "https://example.test/api/v1/plugs?q=a+b%26c"
    assert catalog.api_url(q="") == "https://example.test/api/v1/plugs"


@pytest.mark.parametrize("name", ["laravel", "postgres", "my-plug", "my_plug2"])
def test_validate_name_accepts(name):
    assert catalog.validate_name(name) == name


@pytest.mark.parametrize("name", ["Laravel", "../etc", "a b", "", "-lead", ".hid"])
def test_validate_name_rejects(name):
    with pytest.raises(FinError):
        catalog.validate_name(name)


# --------------------------------------------------------------------------- #
# the HTTP layer (urlopen mocked)
# --------------------------------------------------------------------------- #
class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _http_error(url, code, body=b""):
    return urllib.error.HTTPError(url, code, "err", hdrs=None, fp=io.BytesIO(body))


def test_http_get_sends_fin_user_agent(monkeypatch):
    seen = []

    def urlopen(request, timeout=0, context=None):
        seen.append(request)
        return _Resp(b"ok")

    monkeypatch.setattr(catalog.urllib.request, "urlopen", urlopen)
    assert catalog._http_get("https://example.test/x") == b"ok"
    assert seen[0].get_header("User-agent") == f"fin/{__version__}"


def test_http_get_404_propagates(monkeypatch):
    def urlopen(request, timeout=0, context=None):
        raise _http_error(request.full_url, 404)

    monkeypatch.setattr(catalog.urllib.request, "urlopen", urlopen)
    with pytest.raises(urllib.error.HTTPError):
        catalog._http_get("https://example.test/x")


def test_http_get_offline_raises_network_error(monkeypatch):
    def urlopen(request, timeout=0, context=None):
        raise urllib.error.URLError("dns down")

    monkeypatch.setattr(catalog.urllib.request, "urlopen", urlopen)
    with pytest.raises(FinError) as exc:
        catalog._http_get("https://example.test/x")
    assert exc.value.title == "Network Error"
    assert "dns down" in exc.value.message


def test_http_get_error_includes_the_registry_message(monkeypatch):
    body = json.dumps({"error": {"code": "internal", "message": "db down"}}).encode()

    def urlopen(request, timeout=0, context=None):
        raise _http_error(request.full_url, 500, body)

    monkeypatch.setattr(catalog.urllib.request, "urlopen", urlopen)
    with pytest.raises(FinError) as exc:
        catalog._http_get("https://example.test/x")
    assert exc.value.title == "Network Error"
    assert "HTTP 500: db down" in exc.value.message


def test_http_get_rate_limited(monkeypatch):
    def urlopen(request, timeout=0, context=None):
        raise _http_error(request.full_url, 429)

    monkeypatch.setattr(catalog.urllib.request, "urlopen", urlopen)
    with pytest.raises(FinError, match="try again in a minute"):
        catalog._http_get("https://example.test/x")


@pytest.mark.parametrize("payload", [b"not json", b"[]", b'{"plugs": 5}'])
def test_fetch_catalog_malformed_raises(monkeypatch, payload):
    monkeypatch.setattr(catalog, "_http_get", lambda url: payload)
    with pytest.raises(FinError) as exc:
        catalog.fetch_catalog()
    assert exc.value.title == "Catalog Error"


def test_fetch_catalog_404_raises_network_error(monkeypatch):
    def get(url):
        raise _http_error(url, 404)

    monkeypatch.setattr(catalog, "_http_get", get)
    with pytest.raises(FinError) as exc:
        catalog.fetch_catalog()
    assert exc.value.title == "Network Error"


# --------------------------------------------------------------------------- #
# against the fake registry
# --------------------------------------------------------------------------- #
def _publish(fake, name, version, plug_type="APP", description=None):
    fake.publish(
        name,
        version,
        plug_source(
            name=name, class_name=name.title(), plug_type=plug_type, version=version
        ),
        plug_type=plug_type,
    )
    if description:
        fake.plugs[name]["description"] = description


def test_fetch_catalog_lists_latest_versions(fake_registry):
    _publish(fake_registry, "laravel", "1.0.0")
    _publish(fake_registry, "laravel", "1.1.0")
    _publish(fake_registry, "redis", "8.12.2", "ASSET")
    entries = {e["name"]: e for e in catalog.fetch_catalog()}
    assert entries["laravel"]["version"] == "1.1.0"
    assert entries["laravel"]["type"] == "APP"
    assert entries["redis"]["version"] == "8.12.2"
    assert "versions" not in entries["redis"]


def test_search_matches_name_and_description_with_versions(fake_registry):
    _publish(fake_registry, "laravel", "1.0.0", description="PHP framework")
    _publish(fake_registry, "laravel", "1.1.0", description="PHP framework")
    _publish(fake_registry, "django", "1.0.0", description="Python web framework")
    _publish(fake_registry, "redis", "8.12.2", "ASSET", description="Cache")

    results = {e["name"]: e for e in catalog.search_catalog("FRAMEWORK")}
    assert sorted(results) == ["django", "laravel"]
    assert results["laravel"]["versions"] == ["1.1.0", "1.0.0"]
    assert [e["name"] for e in catalog.search_catalog("red")] == ["redis"]
    assert catalog.search_catalog("nomatch") == []
    assert f"{fake_registry.base}/api/v1/plugs?q=FRAMEWORK" in fake_registry


def test_plug_detail_unknown_suggests(fake_registry):
    _publish(fake_registry, "laravel", "1.0.0")
    with pytest.raises(NotFound, match="Did you mean: laravel"):
        catalog.plug_detail("laravl")


def test_fetch_plug_source_returns_text(fake_registry):
    _publish(fake_registry, "laravel", "1.0.0")
    assert 'name = "laravel"' in catalog.fetch_plug_source("laravel")


def test_fetch_plug_source_without_download_is_catalog_error(monkeypatch):
    responses = {
        "https://example.test/api/v1/plugs/laravel/versions/latest": json.dumps(
            {"name": "laravel", "version": "1.0.0"}
        ).encode()
    }
    monkeypatch.setattr(Config, "PLUGS_REGISTRY_URL", "https://example.test")
    monkeypatch.setattr(catalog, "_http_get", responses.__getitem__)
    with pytest.raises(FinError, match="no download") as exc:
        catalog.fetch_plug_source("laravel")
    assert exc.value.title == "Catalog Error"


def test_http_get_untrusted_certificate_explains_the_fix(monkeypatch):
    def urlopen(request, timeout=0, context=None):
        reason = ssl.SSLCertVerificationError(1, "verify failed")
        reason.verify_message = "self-signed certificate in certificate chain"
        raise urllib.error.URLError(reason)

    monkeypatch.setattr(catalog.urllib.request, "urlopen", urlopen)
    with pytest.raises(FinError) as exc:
        catalog._http_get("https://example.test/x")
    assert exc.value.title == "Certificate Error"
    assert "self-signed certificate in certificate chain" in exc.value.message
    assert str(Config.certs_dir()) in exc.value.message
    assert "operating system's certificate store" in exc.value.message
