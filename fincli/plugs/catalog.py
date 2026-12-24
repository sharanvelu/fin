"""Remote plug catalog — a client for the Fin plug registry API.

The plug registry (hosted by the Fin docs site, ``fin-site``; see its
``REGISTRY.md``) holds every published plug version: metadata in a database,
plug files in object storage. Fin talks to its public, unauthenticated JSON
API over plain HTTPS::

    GET /api/v1/plugs?q=<query>                      search (latest versions)
    GET /api/v1/plugs/<name>                         a plug + versions, newest first
    GET /api/v1/plugs/<name>/versions/<v|latest>     one version (sha256, source_url, docs_url)
    GET <source_url>                                 {"source": "<the plug file>", ...}
    GET <docs_url>                                   {"title", "summary", "markdown", "manifest", ...}

The source arrives **inside JSON** from the registry's own origin
(``source_url``). Corporate proxies block the object store's host that
``download_url`` redirects to, and TLS-inspecting proxies (Zscaler's Cloud
Sandbox, …) hold back plain file downloads such as ``file_url`` for minutes
of analysis, but API JSON passes straight through. ``file_url`` and
``download_url`` are fallbacks for a registry without ``source_url``.

Every download is checked against the version's ``sha256``. The base URL is
:attr:`fincli.config.Config.PLUGS_REGISTRY_URL` (env-overridable via
``FIN_PLUGS_REGISTRY_URL`` for mirrors and tests).

Versions: dotted numbers plus an optional ``-<revision>`` (an ASSET plug
carries its image's version, e.g. ``postgres`` 19.0, 18.7, 17.12, 16.16). A
*yanked* version leaves search and ``latest`` but an exact ``--version``
still installs it.

A version may carry **docs**: the plug's ``README.md`` (title, summary and a
Markdown body) and a ``manifest`` generated from the plug (env vars,
commands, containers), immutable with the version; the docs site renders
them. Fin writes the installed version's README into the plug's folder at
install/update time (:mod:`fincli.plugs.docs`), so ``fin plugs info`` calls :func:`fetch_plug_docs`
only for other versions, or once for a plug installed before READMEs were
saved.

The rest of Fin only uses :func:`fetch_catalog_document`, :func:`find_entry`,
:func:`available_versions`, :func:`latest_version`, :func:`search_catalog`,
:func:`fetch_plug_source` and :func:`fetch_plug_docs`; a catalog entry is a dict with ``name``,
``type``, ``description``, ``commands``, ``version`` (the latest) and — from
:func:`plug_detail` / :func:`search_catalog` — ``versions`` (newest first).
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request

from fincli import __version__
from fincli.app import EXIT_SYSTEM
from fincli.config import Config
from fincli.core.errors import FinError, NotFound

#: Network timeout for registry/plug fetches, seconds.
TIMEOUT = 15


def _ssl_context() -> ssl.SSLContext:
    """TLS context trusting the OS certificate store (see :mod:`fincli.core.tls`).

    That is what makes Fin work behind corporate VPNs / TLS-inspecting
    proxies whose root CA IT installed into the OS, with no setup.
    """
    from fincli.core.tls import ssl_context

    return ssl_context()


#: Valid plug names — these become path segments of registry URLs.
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
#: Valid plug versions — dotted numbers plus an optional ``-<revision>``
#: (``8.12.2``, ``19.0``, ``8.12.2-1``). Asset plugs carry their image's
#: version; also a URL path segment, so kept strict.
_VERSION_RE = re.compile(r"^\d+(\.\d+)*(-[1-9]\d*)?$")


def registry_url() -> str:
    """Base URL of the plug registry (no trailing slash)."""
    return Config.PLUGS_REGISTRY_URL.rstrip("/")


def api_url(*segments: str, **query: str) -> str:
    """URL of ``/api/v1/plugs[/<segment>...]`` with an optional query string."""
    path = "".join("/" + urllib.parse.quote(s, safe="") for s in segments)
    url = f"{registry_url()}/api/v1/plugs{path}"
    params = {k: v for k, v in query.items() if v}
    return f"{url}?{urllib.parse.urlencode(params)}" if params else url


def validate_name(name: str) -> str:
    """Return *name* if it is a legal plug name, else raise FinError."""
    if not _NAME_RE.match(name):
        raise FinError(
            f"'{name}' is not a valid plug name — use lowercase letters, "
            "digits, '-' and '_' (e.g. 'laravel').",
            title="Invalid Argument",
        )
    return name


def validate_version(version: str) -> str:
    """Return *version* if it is a legal plug version, else raise."""
    if not _VERSION_RE.match(version):
        raise FinError(
            f"'{version}' is not a valid plug version — use dotted numbers with "
            "an optional -N revision (e.g. '8.12.2' or '8.12.2-1').",
            title="Invalid Argument",
        )
    return version


def version_key(version: str) -> tuple[tuple[int, ...], int]:
    """Sort key: numeric base, then revision (8.12.2 < 8.12.2-1 < 8.12.3).

    Malformed versions sort first.
    """
    base, _, revision = version.partition("-")
    try:
        return tuple(int(part) for part in base.split(".")), int(revision or 0)
    except ValueError:
        return (-1,), 0


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def _http_get(url: str) -> bytes:
    """GET *url* (following redirects), mapping failures to friendly FinErrors.

    A 404 propagates as ``urllib.error.HTTPError`` so callers can turn it
    into a context-aware NotFound; every other failure is terminal here.
    """
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json, text/x-python;q=0.9, */*;q=0.8",
            "User-Agent": f"fin/{__version__}",
        },
    )
    try:
        with urllib.request.urlopen(
            request, timeout=TIMEOUT, context=_ssl_context()
        ) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise
        detail = _error_message(exc)
        if exc.code == 429:
            detail = "too many requests — try again in a minute"
        raise FinError(
            f"Plug registry request failed (HTTP {exc.code}"
            + (f": {detail}" if detail else "")
            + f"): {url}",
            exit_code=EXIT_SYSTEM,
            title="Network Error",
        ) from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ssl.SSLCertVerificationError):
            raise _untrusted_certificate(exc.reason) from exc
        raise FinError(
            f"Could not reach the plug registry at {registry_url()} "
            f"({exc.reason}). Check your internet connection.",
            exit_code=EXIT_SYSTEM,
            title="Network Error",
        ) from exc


def _untrusted_certificate(reason: ssl.SSLCertVerificationError) -> FinError:
    """A certificate failure: usually a proxy whose CA Fin does not trust."""
    from fincli.core.tls import trust_source

    return FinError(
        f"The plug registry at {registry_url()} presented a certificate Fin "
        f"does not trust ({reason.verify_message or reason}). Fin trusts "
        f"{trust_source()}. Behind a corporate VPN or proxy, save its root CA "
        f"certificate (.crt or .pem) into {Config.certs_dir()} and retry.",
        exit_code=EXIT_SYSTEM,
        title="Certificate Error",
    )


def _error_message(exc: urllib.error.HTTPError) -> str:
    """The registry's ``{"error": {"message"}}`` from an error response, if any."""
    try:
        body = json.loads(exc.read() or b"{}")
        return str(body["error"]["message"])
    except Exception:  # noqa: BLE001 - any unreadable body just has no detail
        return ""


def _get_json(url: str) -> dict:
    """GET and parse a JSON object; a 404 propagates as ``HTTPError``."""
    raw = _http_get(url)
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise TypeError("not a JSON object")
    except (ValueError, TypeError) as exc:
        raise FinError(
            f"The plug registry returned a malformed response from {url}: {exc}",
            title="Catalog Error",
        ) from exc
    return data


def _entry(summary: dict) -> dict:
    """A catalog entry from a registry plug summary or detail."""
    entry = {
        "name": summary.get("name"),
        "type": summary.get("type"),
        "description": summary.get("description") or "",
        "commands": list(summary.get("commands") or []),
        "version": summary.get("latest_version"),
    }
    if isinstance(summary.get("versions"), list):
        entry["versions"] = [
            str(v.get("version")) for v in summary["versions"] if isinstance(v, dict)
        ]
    return entry


def _plug_list(url: str) -> list[dict]:
    data = _get_json(url)
    plugs = data.get("plugs")
    if not isinstance(plugs, list):
        raise FinError(
            f"The plug registry returned a malformed plug list from {url}.",
            title="Catalog Error",
        )
    return [_entry(p) for p in plugs if isinstance(p, dict)]


# --------------------------------------------------------------------------- #
# catalog
# --------------------------------------------------------------------------- #
def fetch_catalog_document() -> dict:
    """Every installable plug (latest versions) as ``{"plugs": [entry, ...]}``.

    One request; entries carry ``version`` (the latest) but no ``versions``
    list. Used to update many plugs against a single snapshot.
    """
    try:
        return {"plugs": _plug_list(api_url())}
    except urllib.error.HTTPError as exc:
        raise FinError(
            f"The plug registry API was not found at {api_url()}.",
            exit_code=EXIT_SYSTEM,
            title="Network Error",
        ) from exc


def fetch_catalog() -> list[dict]:
    """Every installable plug's catalog entry."""
    return fetch_catalog_document()["plugs"]


def plug_detail(name: str) -> dict:
    """A plug's catalog entry including its installable ``versions``.

    Raises :class:`NotFound` (with did-you-mean suggestions) for an unknown
    plug.
    """
    validate_name(name)
    try:
        return _entry(_get_json(api_url(name)))
    except urllib.error.HTTPError as exc:  # only 404 escapes _http_get
        raise _plug_not_found(name) from exc


def find_entry(name: str, document: dict | None = None) -> dict:
    """Return the catalog entry for plug *name*; NotFound if it is absent."""
    document = document if document is not None else fetch_catalog_document()
    for entry in document["plugs"]:
        if entry.get("name") == name:
            return entry
    names = [str(e.get("name", "")) for e in document["plugs"]]
    raise _plug_not_found(name, names)


def available_versions(entry: dict) -> list[str]:
    """Installable versions of a catalog entry, newest first.

    Entries without a ``versions`` list (from :func:`fetch_catalog_document`)
    report only their latest version.
    """
    versions = entry.get("versions") or [entry.get("version")]
    clean = {str(v) for v in versions if v and _VERSION_RE.match(str(v))}
    return sorted(clean, key=version_key, reverse=True)


def latest_version(entry: dict) -> str:
    """The registry's latest installable version of a plug."""
    return str(entry.get("version") or (available_versions(entry) or ["-"])[0])


def search_catalog(query: str) -> list[dict]:
    """Plugs whose name or description matches *query*, with their versions."""
    results = _plug_list(api_url(q=query))
    for entry in results:
        try:
            entry["versions"] = plug_detail(str(entry["name"])).get("versions", [])
        except NotFound:  # removed between the two requests
            entry["versions"] = []
    return results


def _version_meta(name: str, version: str | None) -> dict:
    """The registry's record of one version (``latest`` when *version* is None).

    Raises :class:`NotFound` for an unknown plug (with did-you-mean
    suggestions) or version (listing the available ones).
    """
    validate_name(name)
    if version is not None:
        validate_version(version)
    try:
        return _get_json(api_url(name, "versions", version or "latest"))
    except urllib.error.HTTPError as exc:  # only 404 escapes _http_get
        if version is None:
            raise _plug_not_found(name) from exc
        versions = available_versions(plug_detail(name))  # NotFound: no such plug
        raise NotFound(
            f"Plug '{name}' has no version {version} in the registry. "
            f"Available: {', '.join(versions) or 'none'}."
        ) from exc


def docs_page_url(name: str, version: str) -> str:
    """The docs site's page for one plug version."""
    return (
        f"{registry_url()}/docs/plugs/{urllib.parse.quote(name, safe='')}"
        f"/{urllib.parse.quote(version, safe='')}"
    )


def fetch_plug_docs(name: str, version: str | None = None) -> dict:
    """The docs of plug *name* at *version* (default: the latest).

    Returns ``{"version": <resolved>, "docs": <docs or None>}``; ``docs`` is
    the registry's ``{title, summary, markdown, manifest}`` for the version,
    or None when it was published without docs. Raises :class:`NotFound` for
    an unknown plug or version.
    """
    meta = _version_meta(name, version)
    resolved = str(meta.get("version") or version or "")
    docs_url = meta.get("docs_url")
    if not docs_url:
        return {"version": resolved, "docs": None}
    try:
        docs = _get_json(str(docs_url))
    except urllib.error.HTTPError:  # 404 no_docs: published without docs
        return {"version": resolved, "docs": None}
    manifest = docs.get("manifest")
    return {
        "version": resolved,
        "docs": {
            "title": str(docs.get("title") or name),
            "summary": str(docs.get("summary") or ""),
            "markdown": str(docs.get("markdown") or ""),
            "manifest": manifest if isinstance(manifest, dict) else {},
        },
    }


def fetch_plug_source(name: str, version: str | None = None) -> str:
    """Download the source of plug *name*: its latest, or a specific *version*.

    The file is verified against the version's ``sha256``. Raises
    :class:`NotFound` for an unknown plug (with did-you-mean suggestions) or
    version (listing the available ones).
    """
    meta = _version_meta(name, version)
    resolved = str(meta.get("version") or version or "")
    expected = str(meta.get("sha256") or "").lower()
    source_url = meta.get("source_url")
    url = source_url or meta.get("file_url") or meta.get("download_url")
    if not url or not expected:
        raise FinError(
            f"The plug registry returned no download for {name} {resolved}.",
            title="Catalog Error",
        )
    try:
        if source_url:
            source = _get_json(str(source_url)).get("source")
            if not isinstance(source, str):
                raise FinError(
                    f"The plug registry returned no source for {name} {resolved}.",
                    title="Catalog Error",
                )
            content = source.encode("utf-8")
        else:
            content = _http_get(str(url))
    except urllib.error.HTTPError as exc:
        raise NotFound(
            f"Plug '{name}' version {resolved} is listed in the registry but "
            "its file is missing."
        ) from exc
    actual = hashlib.sha256(content).hexdigest()
    if actual != expected:
        raise FinError(
            f"The download of plug '{name}' {resolved} is corrupt (sha256 "
            f"{actual}, expected {expected}) — refusing to install it.",
            exit_code=EXIT_SYSTEM,
            title="Integrity Error",
        )
    return content.decode("utf-8")


def _plug_not_found(name: str, names: list[str] | None = None) -> NotFound:
    """NotFound for an unknown plug, with close-name suggestions."""
    if names is None:
        names = _plug_names()
    suggestions = difflib.get_close_matches(name, names, n=3, cutoff=0.6)
    hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
    return NotFound(f"No plug named '{name}' in the plug registry.{hint}")


def _plug_names() -> list[str]:
    """Best-effort list of registry plug names; never raises."""
    try:
        return [str(e.get("name", "")) for e in fetch_catalog()]
    except FinError:
        return []
