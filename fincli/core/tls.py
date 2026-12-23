"""TLS settings for Fin's own HTTPS requests (the plug registry).

Corporate VPNs and TLS-inspecting proxies (Zscaler, Netskope, …) re-sign
HTTPS traffic with their own root CA, which IT installs into the **operating
system's** trust store, not into Python's or certifi's CA bundle. So Fin
checks certificates with the OS itself, through ``truststore``: the
Keychain on macOS, the certificate store on Windows, and the system CA bundle
on Linux. Whatever the machine's browsers trust, Fin trusts too, with no
setup.

CA certificates in ``~/.fin/certs`` (``Config.certs_dir()``; the files Fin
already installs into opted-in containers) are trusted **in addition**, for a
proxy whose CA is not in the OS store.

Without ``truststore`` (a source install missing the dependency) this falls
back to certifi's bundle, then to the interpreter's defaults.
"""

from __future__ import annotations

import functools
import ssl


@functools.cache
def ssl_context() -> ssl.SSLContext:
    """A client context trusting the OS store plus ``~/.fin/certs`` (cached)."""
    from fincli.core.certs import discover_certs

    context = _system_context()
    for cert in discover_certs():
        try:
            context.load_verify_locations(cafile=str(cert))
        except (ssl.SSLError, OSError, ValueError):
            continue  # not a CA certificate Python can read; skip it
    return context


def trust_source() -> str:
    """Where the OS-level trust comes from, for error messages."""
    try:
        import truststore  # noqa: F401
    except ImportError:
        return "certifi's CA bundle"
    return "the operating system's certificate store"


def _system_context() -> ssl.SSLContext:
    try:
        import truststore
    except ImportError:
        pass
    else:
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        import certifi
    except ImportError:  # pragma: no cover - certifi ships with the docker SDK
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())
