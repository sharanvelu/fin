"""fincli.core.tls — the OS trust store plus ~/.fin/certs for Fin's HTTPS."""

from __future__ import annotations

import shutil
import ssl
import sys

import certifi
import pytest
import truststore

from fincli.config import Config
from fincli.core import tls


@pytest.fixture(autouse=True)
def fresh_context():
    tls.ssl_context.cache_clear()
    yield
    tls.ssl_context.cache_clear()


def test_uses_the_os_trust_store():
    context = tls.ssl_context()
    assert isinstance(context, truststore.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert tls.trust_source() == "the operating system's certificate store"


def test_is_cached():
    assert tls.ssl_context() is tls.ssl_context()


def test_trusts_extra_cas_from_the_fin_certs_dir(monkeypatch):
    loaded = []
    real = truststore.SSLContext.load_verify_locations

    def spy(self, cafile=None, capath=None, cadata=None):
        loaded.append(cafile)
        return real(self, cafile=cafile, capath=capath, cadata=cadata)

    monkeypatch.setattr(truststore.SSLContext, "load_verify_locations", spy)
    certs = Config.certs_dir()
    certs.mkdir(parents=True)
    shutil.copyfile(certifi.where(), certs / "corporate-root.pem")
    (certs / "broken.crt").write_text("not a certificate")  # skipped, no crash
    (certs / "notes.txt").write_text("ignored: not a cert suffix")

    tls.ssl_context()
    assert sorted(loaded) == [
        str(certs / "broken.crt"),
        str(certs / "corporate-root.pem"),
    ]


def test_falls_back_to_certifi_without_truststore(monkeypatch):
    monkeypatch.setitem(sys.modules, "truststore", None)  # import fails
    context = tls.ssl_context()
    assert not isinstance(context, truststore.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.cert_store_stats()["x509_ca"] > 0
    assert tls.trust_source() == "certifi's CA bundle"
