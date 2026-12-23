"""Remote plug catalog — plain-HTTPS fetches against the fin-plugs repo.

The fin-plugs repository stores every plug as one file (``plugs/<name>.py``)
on its master branch, and its release workflow publishes a generated
``catalog.json`` as an asset of each release. Installing fetches the plug
file straight from ``raw.githubusercontent.com`` (the URL is fully determined
by the plug name); searching fetches the latest release's catalog. No git
binary, no GitHub API, no rate limits. URLs come from
:attr:`fincli.config.Config.PLUGS_REPO_RAW` and
:attr:`fincli.config.Config.PLUGS_CATALOG_URL` (env-overridable via
``FIN_PLUGS_REPO_RAW`` / ``FIN_PLUGS_CATALOG_URL`` for forks and tests).

Versions: every released plug version is pinned by a ``<plug>/<version>`` git
tag in the plug repo. A schema-2 catalog lists each plug's ``versions``
(newest first) and a ``version_files_base_url`` template; installing a
specific version downloads the plug file from that tag. Without a version,
the latest file is fetched from master exactly as before.

The rest of Fin only uses :func:`find_entry`, :func:`available_versions`,
:func:`latest_version` and :func:`fetch_plug_source`, so the planned plug
service (a REST API returning versions and a download URL; see the TODO in
DESIGN.md) can replace this GitHub-backed implementation behind them.
"""

from __future__ import annotations

import difflib
import json
import re
import ssl
import urllib.error
import urllib.request

from fincli.app import EXIT_SYSTEM
from fincli.config import Config
from fincli.core.errors import FinError, NotFound

#: Network timeout for catalog/plug fetches, seconds.
TIMEOUT = 15


def _ssl_context() -> ssl.SSLContext:
    """TLS context using certifi's CA bundle when available.

    certifi ships transitively with the docker SDK (via requests), so it is
    present both from source and inside the PyInstaller bundle — and unlike
    the interpreter's default trust store, it works on macOS Pythons that
    were installed without system certificates.
    """
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:  # pragma: no cover - certifi is a transitive dep
        return ssl.create_default_context()


#: Valid plug names — these become path segments of the raw URL.
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
#: Valid plug versions — dotted numbers plus an optional ``-<revision>``
#: (``8.12.2``, ``19.0``, ``8.12.2-1``). Asset plugs carry their image's
#: version; also a URL path segment, so kept strict.
_VERSION_RE = re.compile(r"^\d+(\.\d+)*(-[1-9]\d*)?$")


def plug_url(name: str) -> str:
    """Raw URL of a plug's single-file source."""
    return f"{Config.PLUGS_REPO_RAW}/plugs/{name}.py"


def catalog_url() -> str:
    """URL of the catalog index (latest release asset of the plug repo)."""
    return Config.PLUGS_CATALOG_URL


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


def _http_get(url: str) -> bytes:
    """GET *url*, mapping network failures to friendly FinErrors.

    A 404 propagates as ``urllib.error.HTTPError`` so callers can turn it
    into a context-aware NotFound; every other failure is terminal here.
    """
    try:
        with urllib.request.urlopen(
            url, timeout=TIMEOUT, context=_ssl_context()
        ) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise
        raise FinError(
            f"Plug catalog request failed (HTTP {exc.code}): {url}",
            exit_code=EXIT_SYSTEM,
            title="Network Error",
        ) from exc
    except urllib.error.URLError as exc:
        raise FinError(
            f"Could not reach the plug catalog ({exc.reason}). "
            "Check your internet connection.",
            exit_code=EXIT_SYSTEM,
            title="Network Error",
        ) from exc


def fetch_catalog() -> list[dict]:
    """Fetch and parse catalog.json; return its list of plug entries."""
    return fetch_catalog_document()["plugs"]


def fetch_catalog_document() -> dict:
    """Fetch and parse catalog.json; return the whole document.

    Guaranteed to hold a ``plugs`` list; schema-2 catalogs also carry
    ``version_files_base_url`` (see :func:`fetch_plug_source`).
    """
    try:
        raw = _http_get(catalog_url())
    except urllib.error.HTTPError as exc:
        raise FinError(
            f"The plug catalog was not found at {catalog_url()}.",
            exit_code=EXIT_SYSTEM,
            title="Network Error",
        ) from exc
    try:
        data = json.loads(raw)
        plugs = data["plugs"]
        if not isinstance(plugs, list):
            raise TypeError("'plugs' is not a list")
    except (ValueError, KeyError, TypeError) as exc:
        raise FinError(
            f"The plug catalog at {catalog_url()} is malformed: {exc}",
            title="Catalog Error",
        ) from exc
    return data


def find_entry(name: str, document: dict | None = None) -> dict:
    """Return the catalog entry for plug *name*; NotFound if it is absent."""
    document = document if document is not None else fetch_catalog_document()
    for entry in document["plugs"]:
        if entry.get("name") == name:
            return entry
    names = [str(e.get("name", "")) for e in document["plugs"]]
    suggestions = difflib.get_close_matches(name, names, n=3, cutoff=0.6)
    hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
    raise NotFound(f"No plug named '{name}' in the catalog.{hint}")


def available_versions(entry: dict) -> list[str]:
    """Installable versions of a catalog entry, newest first.

    Schema-1 catalogs carry no ``versions`` list; their only installable
    version is the current one.
    """
    versions = entry.get("versions") or [entry.get("version")]
    clean = {str(v) for v in versions if v and _VERSION_RE.match(str(v))}
    return sorted(clean, key=version_key, reverse=True)


def latest_version(entry: dict) -> str:
    """The catalog's current version of a plug."""
    return str(entry.get("version") or (available_versions(entry) or ["-"])[0])


def search_catalog(query: str) -> list[dict]:
    """Return catalog entries whose name or description matches *query*."""
    needle = query.lower()
    return [
        entry
        for entry in fetch_catalog()
        if needle in str(entry.get("name", "")).lower()
        or needle in str(entry.get("description", "")).lower()
    ]


def fetch_plug_source(
    name: str, version: str | None = None, *, document: dict | None = None
) -> str:
    """Fetch the source of plug *name*: the latest, or a specific *version*.

    Without *version* the file comes from the master branch. With one, the
    version must be listed in the catalog and the file comes from its
    ``<plug>/<version>`` tag. Raises :class:`NotFound` for an unknown plug
    (with did-you-mean suggestions) or version (listing the available ones).
    *document* reuses an already-fetched catalog.
    """
    validate_name(name)
    if version is not None:
        return _fetch_version_source(name, validate_version(version), document)
    try:
        return _http_get(plug_url(name)).decode("utf-8")
    except urllib.error.HTTPError as exc:  # only 404 escapes _http_get
        hint = ""
        suggestions = _suggest(name)
        if suggestions:
            hint = " Did you mean: " + ", ".join(suggestions) + "?"
        raise NotFound(
            f"No plug named '{name}' in the catalog ({Config.PLUGS_REPO_RAW}).{hint}"
        ) from exc


def _fetch_version_source(name: str, version: str, document: dict | None) -> str:
    """Download ``<plug>/<version>``'s file via the catalog's URL template."""
    document = document if document is not None else fetch_catalog_document()
    entry = find_entry(name, document)
    versions = available_versions(entry)
    if version not in versions:
        raise NotFound(
            f"Plug '{name}' has no version {version} in the catalog. "
            f"Available: {', '.join(versions) or 'none'}."
        )
    template = document.get("version_files_base_url")
    if not template:
        raise FinError(
            f"The plug catalog at {catalog_url()} does not support installing "
            "specific versions (it predates per-plug versions).",
            title="Catalog Error",
        )
    file = str(entry.get("file") or f"plugs/{name}.py")
    url = f"{str(template).format(name=name, version=version)}/{file}"
    try:
        return _http_get(url).decode("utf-8")
    except urllib.error.HTTPError as exc:  # only 404 escapes _http_get
        raise NotFound(
            f"Plug '{name}' version {version} is listed in the catalog but "
            f"its file is missing ({url})."
        ) from exc


def _suggest(name: str) -> list[str]:
    """Best-effort close-name suggestions from the catalog; never raises."""
    try:
        names = [str(e.get("name", "")) for e in fetch_catalog()]
    except FinError:
        return []
    return difflib.get_close_matches(name, names, n=3, cutoff=0.6)
