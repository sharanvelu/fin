"""Plug versions: catalog lookups, install/update/rollback, and the CLI flags.

The remote catalog is faked at the HTTP layer (``catalog._http_get``): a
schema-2 catalog document plus per-version plug files served from
``<version_files_base_url>/plugs/<name>.py`` and the latest from master.
"""

from __future__ import annotations

import json
import urllib.error

import pytest
from conftest import plug_source
from conftest import write_plug

from fincli.app import EXIT_OK
from fincli.app import EXIT_USER
from fincli.commands import plugs_cmd as pc
from fincli.config import Config
from fincli.core.errors import FinError
from fincli.core.errors import NotFound
from fincli.plugs import catalog
from fincli.plugs.registry import HISTORY_LIMIT
from fincli.plugs.registry import Registry

MASTER = "https://example.test/master"
TAGS = "https://example.test/refs/tags/{name}/{version}"
CATALOG_URL = "https://example.test/catalog.json"

#: name -> (class name, type, versions newest first)
PLUGS = {
    "redis": ("Redis", "ASSET", ["1.2.0", "1.1.0", "1.0.0"]),
    "mysql": ("MySQL", "ASSET", ["2.0.0", "1.0.0"]),
}


def _source(name: str, version: str) -> str:
    cls, plug_type, _ = PLUGS[name]
    return plug_source(name=name, class_name=cls, plug_type=plug_type, version=version)


def _document(schema: int = 2) -> dict:
    entries = []
    for name, (_, plug_type, versions) in PLUGS.items():
        entry = {
            "name": name,
            "type": plug_type,
            "version": versions[0],
            "description": f"{name} plug",
            "commands": [],
            "file": f"plugs/{name}.py",
        }
        if schema >= 2:
            entry["versions"] = versions
        entries.append(entry)
    doc: dict = {"schema_version": schema, "files_base_url": MASTER, "plugs": entries}
    if schema >= 2:
        doc["version_files_base_url"] = TAGS
    return doc


class _Remote(list):
    """Records fetched URLs (it is the list) and serves ``files`` by URL."""

    def __init__(self, files: dict[str, bytes]):
        super().__init__()
        self.files = files

    def get(self, url: str) -> bytes:
        self.append(url)
        if url not in self.files:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
        return self.files[url]


@pytest.fixture
def remote(monkeypatch):
    """Serve the fake catalog + plug files; returns the list of fetched URLs."""
    monkeypatch.setattr(Config, "PLUGS_REPO_RAW", MASTER)
    monkeypatch.setattr(Config, "PLUGS_CATALOG_URL", CATALOG_URL)
    files = {CATALOG_URL: json.dumps(_document()).encode()}
    for name, (_, _, versions) in PLUGS.items():
        files[f"{MASTER}/plugs/{name}.py"] = _source(name, versions[0]).encode()
        for v in versions:
            url = TAGS.format(name=name, version=v) + f"/plugs/{name}.py"
            files[url] = _source(name, v).encode()
    served = _Remote(files)
    monkeypatch.setattr(catalog, "_http_get", served.get)
    return served


@pytest.fixture
def plugs_dir(tmp_path, monkeypatch):
    plugs = tmp_path / "plugs"
    plugs.mkdir()
    monkeypatch.setattr(Config, "PLUGS_DIR", plugs)
    return plugs


@pytest.fixture
def registry(plugs_dir):
    reg = Registry()
    yield reg
    reg.close()


def _installed_version(plugs_dir, name: str) -> str:
    reg = Registry()
    try:
        return reg.get(name).version
    finally:
        reg.close()


# --------------------------------------------------------------------------- #
# catalog helpers
# --------------------------------------------------------------------------- #
def test_available_versions_schema2_sorted_newest_first():
    entry = {"version": "1.10.0", "versions": ["1.2.0", "1.10.0", "1.9.0", "bad"]}
    assert catalog.available_versions(entry) == ["1.10.0", "1.9.0", "1.2.0"]


def test_available_versions_orders_revisions():
    entry = {"version": "8.12.3", "versions": ["8.12.2", "8.12.3", "8.12.2-1", "19.0"]}
    assert catalog.available_versions(entry) == ["19.0", "8.12.3", "8.12.2-1", "8.12.2"]


def test_available_versions_schema1_falls_back_to_current():
    assert catalog.available_versions({"version": "1.0.0"}) == ["1.0.0"]


@pytest.mark.parametrize(
    "version", ["8.12.2", "19.0", "8.12.2-1", "2025.11.1", "2026.12.7", "1.0.0"]
)
def test_validate_version_accepts(version):
    assert catalog.validate_version(version) == version


@pytest.mark.parametrize(
    "version",
    [
        "v1.0.0",
        "../1.0.0",
        "1.0.0/x",
        "",
        "8.12.2-0",
        "8.12.2-alpine",
        "latest",
        "1..2",
    ],
)
def test_validate_version_rejects(version):
    with pytest.raises(FinError):
        catalog.validate_version(version)


def test_find_entry_unknown_suggests(remote):
    with pytest.raises(NotFound, match="Did you mean: redis"):
        catalog.find_entry("rediss")


def test_fetch_specific_version_uses_tag_url(remote):
    source = catalog.fetch_plug_source("redis", "1.0.0")
    assert 'version = "1.0.0"' in source
    assert remote[-1] == "https://example.test/refs/tags/redis/1.0.0/plugs/redis.py"


def test_fetch_latest_still_uses_master(remote):
    catalog.fetch_plug_source("redis")
    assert remote == [f"{MASTER}/plugs/redis.py"]


def test_fetch_unlisted_version_lists_available(remote):
    with pytest.raises(NotFound, match=r"Available: 1\.2\.0, 1\.1\.0, 1\.0\.0"):
        catalog.fetch_plug_source("redis", "9.9.9")


def test_fetch_version_from_schema1_catalog_is_unsupported(remote, monkeypatch):
    doc = _document(schema=1)
    with pytest.raises(FinError, match="predates per-plug versions"):
        catalog.fetch_plug_source("redis", "1.2.0", document=doc)


def test_fetch_listed_version_with_missing_file_is_notfound(remote):
    del remote.files[TAGS.format(name="redis", version="1.1.0") + "/plugs/redis.py"]
    with pytest.raises(NotFound, match="file is missing"):
        catalog.fetch_plug_source("redis", "1.1.0")


# --------------------------------------------------------------------------- #
# install
# --------------------------------------------------------------------------- #
def test_install_specific_version(registry, remote, plugs_dir):
    registry.install("redis", version="1.1.0")
    assert registry.get("redis").version == "1.1.0"
    assert registry._source("redis") == ("catalog", "")


def test_install_rejects_file_declaring_other_version(registry, remote):
    remote.files[TAGS.format(name="redis", version="1.1.0") + "/plugs/redis.py"] = (
        _source("redis", "1.0.0").encode()
    )
    with pytest.raises(FinError, match="declares version 1.0.0, expected 1.1.0"):
        registry.install("redis", version="1.1.0")


def test_install_git_url_with_version_is_rejected(registry):
    with pytest.raises(FinError, match="only applies to catalog plugs"):
        registry.install("https://example.test/acme/plug.git", version="1.0.0")


def test_install_already_installed_points_to_update(registry, remote):
    registry.install("redis", version="1.0.0")
    with pytest.raises(FinError, match="fin plugs update redis"):
        registry.install("redis")


# --------------------------------------------------------------------------- #
# update
# --------------------------------------------------------------------------- #
def test_update_to_latest_archives_previous(registry, remote):
    registry.install("redis", version="1.0.0")
    change = registry.update("redis")
    assert (change.old_version, change.new_version, change.status) == (
        "1.0.0",
        "1.2.0",
        "updated",
    )
    assert registry.get("redis").version == "1.2.0"
    (archived,) = registry.history("redis")
    assert archived.name == "0001-1.0.0.py"
    assert 'version = "1.0.0"' in archived.read_text()


def test_update_already_latest_is_unchanged(registry, remote):
    registry.install("redis")
    change = registry.update("redis")
    assert change.status == "unchanged"
    assert registry.history("redis") == []


def test_update_to_lower_version_is_downgrade(registry, remote):
    registry.install("redis")
    change = registry.update("redis", version="1.0.0")
    assert (change.new_version, change.status) == ("1.0.0", "downgraded")


def test_update_not_installed_raises(registry, remote):
    with pytest.raises(NotFound):
        registry.update("redis")


def test_update_git_plug_with_version_is_rejected(registry, remote):
    registry.install("redis", version="1.0.0")
    registry._set_source("redis", "git", "https://example.test/redis.git")
    with pytest.raises(FinError, match="installed from git"):
        registry.update("redis", version="1.1.0")


def test_update_all_reports_each_plug(registry, remote, plugs_dir):
    registry.install("redis", version="1.0.0")
    registry.install("mysql")  # already latest
    write_plug(plugs_dir, name="local", class_name="Local", plug_type="GLOBAL")
    results = {c.name: c for c in registry.update_all()}
    assert results["redis"].status == "updated"
    assert results["mysql"].status == "unchanged"
    assert results["local"].status == "skipped"
    assert "not in the catalog" in results["local"].detail


def test_update_all_skips_git_plugs(registry, remote):
    registry.install("redis", version="1.0.0")
    registry._set_source("redis", "git", "https://example.test/redis.git")
    (change,) = registry.update_all()
    assert change.status == "skipped" and "git" in change.detail
    assert registry.get("redis").version == "1.0.0"


def test_update_all_reports_failures_without_raising(registry, remote):
    registry.install("redis", version="1.0.0")
    remote.files[f"{MASTER}/plugs/redis.py"] = b"x = 1  # broken"
    (change,) = registry.update_all()
    assert change.status == "failed"
    assert registry.get("redis").version == "1.0.0"


# --------------------------------------------------------------------------- #
# rollback
# --------------------------------------------------------------------------- #
def test_rollback_steps_back_through_history(registry, remote):
    registry.install("redis", version="1.0.0")
    registry.update("redis", version="1.1.0")
    registry.update("redis")  # 1.2.0
    first = registry.rollback("redis")
    assert (first.old_version, first.new_version, first.status) == (
        "1.2.0",
        "1.1.0",
        "restored",
    )
    second = registry.rollback("redis")
    assert second.new_version == "1.0.0"
    with pytest.raises(FinError, match="No previous version"):
        registry.rollback("redis")


def test_rollback_works_offline(registry, remote, monkeypatch):
    registry.install("redis", version="1.0.0")
    registry.update("redis")

    def offline(url):
        raise AssertionError(f"rollback must not hit the network: {url}")

    monkeypatch.setattr(catalog, "_http_get", offline)
    assert registry.rollback("redis").new_version == "1.0.0"


def test_rollback_with_version_installs_that_version(registry, remote):
    registry.install("redis")
    change = registry.rollback("redis", version="1.1.0")
    assert (change.new_version, change.status) == ("1.1.0", "downgraded")
    assert [registry.history_version(p) for p in registry.history("redis")] == ["1.2.0"]


def test_history_is_bounded(registry, remote):
    registry.install("redis", version="1.0.0")
    for _ in range(HISTORY_LIMIT + 3):
        registry.update("redis", version="1.1.0")
        registry.update("redis", version="1.0.0")
    assert len(registry.history("redis")) == HISTORY_LIMIT


def test_uninstall_clears_history_and_source(registry, remote):
    registry.install("redis", version="1.0.0")
    registry.update("redis")
    registry._set_source("redis", "git", "u")
    registry.uninstall("redis")
    assert registry.history("redis") == []
    assert registry._source("redis") == ("catalog", "")


def test_dev_symlinked_plugs_dir_is_never_overwritten(tmp_path, monkeypatch, remote):
    real = tmp_path / "checkout"
    real.mkdir()
    write_plug(real, name="redis", class_name="Redis", plug_type="ASSET")
    link = tmp_path / "linked"
    link.symlink_to(real)
    monkeypatch.setattr(Config, "PLUGS_DIR", link)
    reg = Registry()
    try:
        for action in (
            lambda: reg.update("redis"),
            lambda: reg.update_all(),
            lambda: reg.rollback("redis"),
        ):
            with pytest.raises(FinError, match="development checkout"):
                action()
    finally:
        reg.close()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "args, expected",
    [
        (["install", "redis", "--version=1.1.0"], (["install", "redis"], "1.1.0")),
        (["install", "redis", "--version", "1.1.0"], (["install", "redis"], "1.1.0")),
        (["update", "--version=1.0.0", "redis"], (["update", "redis"], "1.0.0")),
        (["search", "redis"], (["search", "redis"], None)),
    ],
)
def test_parse_args(args, expected):
    assert pc._parse_args(args) == expected


@pytest.mark.parametrize(
    "args",
    [
        ["install", "redis", "--version"],
        ["install", "redis", "--version="],
        ["install", "redis", "--force"],
    ],
)
def test_parse_args_rejects(args):
    with pytest.raises(ValueError):
        pc._parse_args(args)


def test_cmd_install_with_version(plugs_dir, remote):
    assert pc.plugs(["install", "redis", "--version=1.1.0"]) == EXIT_OK
    assert _installed_version(plugs_dir, "redis") == "1.1.0"


def test_cmd_update_then_rollback(plugs_dir, remote):
    assert pc.plugs(["install", "redis", "--version", "1.0.0"]) == EXIT_OK
    assert pc.plugs(["update", "redis"]) == EXIT_OK
    assert _installed_version(plugs_dir, "redis") == "1.2.0"
    assert pc.plugs(["info", "redis"]) == EXIT_OK  # shows rollback history
    assert pc.plugs(["rollback", "redis"]) == EXIT_OK
    assert _installed_version(plugs_dir, "redis") == "1.0.0"


def test_cmd_update_all(plugs_dir, remote):
    assert pc.plugs(["install", "redis", "--version=1.0.0"]) == EXIT_OK
    assert pc.plugs(["update"]) == EXIT_OK
    assert _installed_version(plugs_dir, "redis") == "1.2.0"


def test_cmd_update_all_with_failure_exits_user(plugs_dir, remote):
    assert pc.plugs(["install", "redis", "--version=1.0.0"]) == EXIT_OK
    remote.files[f"{MASTER}/plugs/redis.py"] = b"x = 1"
    assert pc.plugs(["update"]) == EXIT_USER


@pytest.mark.parametrize(
    "args",
    [
        ["list", "--version=1.0.0"],
        ["search", "redis", "--version=1.0.0"],
        ["update", "--version=1.0.0"],  # version needs a plug name
        ["rollback"],
        ["install", "redis", "--bogus"],
    ],
)
def test_cmd_usage_errors(plugs_dir, args):
    assert pc.plugs(args) == EXIT_USER


class _PrintRecorder:
    """Stands in for the module's ``console``: records what is printed.

    Replaces the module attribute rather than patching ``console.print``:
    ``console`` is a lazy proxy, and pytest's ``monkeypatch.setattr`` does not
    see attributes that only exist on the wrapped Rich console.
    """

    def __init__(self) -> None:
        self.printed: list = []

    def print(self, *args, **_kwargs) -> None:
        self.printed.extend(args)


def test_cmd_search_shows_versions(plugs_dir, remote, monkeypatch):
    pc.plugs(["install", "redis", "--version=1.0.0"])
    recorder = _PrintRecorder()
    monkeypatch.setattr(pc, "console", recorder)
    assert pc.plugs(["search", "redis"]) == EXIT_OK
    printed = recorder.printed
    (table,) = printed
    cells = {col.header: list(col._cells) for col in table.columns}
    assert cells["Versions"] == ["1.2.0, 1.1.0, 1.0.0"]
    assert cells["Latest"] == ["1.2.0"]
    assert "update available" in cells["Installed"][0]
