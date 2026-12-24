"""Tests for fincli.commands.plugs_cmd — list / info / search / install / uninstall."""

from __future__ import annotations

import pytest

from fincli.app import EXIT_OK, EXIT_USER
from fincli.commands import plugs_cmd as pc
from fincli.config import Config
from fincli.core.errors import FinError, NotFound


@pytest.fixture
def populated_plugs(tmp_path, monkeypatch, plug_factory):
    plugs = tmp_path / "plugs"
    plugs.mkdir(parents=True)
    monkeypatch.setattr(Config, "PLUGS_DIR", plugs)
    monkeypatch.setattr(Config, "REGISTRY_DB", tmp_path / "registry.db")
    plug_factory(
        plugs,
        name="laravel",
        class_name="Laravel",
        plug_type="APP",
        description="Laravel app",
    )
    plug_factory(
        plugs,
        name="mysql",
        class_name="MySQL",
        plug_type="ASSET",
        description="MySQL",
    )
    return plugs


def test_plugs_list_empty(tmp_path, monkeypatch):
    plugs = tmp_path / "plugs"
    plugs.mkdir(parents=True)
    monkeypatch.setattr(Config, "PLUGS_DIR", plugs)
    monkeypatch.setattr(Config, "REGISTRY_DB", tmp_path / "registry.db")
    assert pc.plugs(["list"]) == EXIT_OK
    assert pc.plugs([]) == EXIT_OK  # default subcommand


def test_plugs_list_populated(populated_plugs):
    assert pc.plugs(["list"]) == EXIT_OK
    assert pc.plugs(["ls"]) == EXIT_OK


#: The /docs body of a documented registry version.
REDIS_DOCS = {
    "title": "Redis",
    "summary": "Shared Redis container.",
    "markdown": (
        "## Overview\n\nOne Redis container.\n\n"
        "```dotenv filename=.env\nFIN_PLUGS=redis\n```\n\n"
        "> [!TIP] No auth\n> Connect with host and port.\n"
    ),
    "manifest": {
        "schema": 1,
        "name": "redis",
        "env": [
            {
                "name": "REDIS_PORT",
                "required": False,
                "default": "6379",
                "choices": None,
                "type": "int",
                "description": "Host port",
            }
        ],
        "commands": [
            {"name": "redis-cli", "help": "Open redis-cli.", "aliases": ["rc"]}
        ],
        "containers": [
            {
                "service": "redis",
                "container_name": "fin_redis",
                "image": "redis:8.12.2-alpine",
                "ports": ["6379:6379/tcp"],
                "volumes": ["fin_asset_redis:/data:rw"],
                "web_port": None,
                "workdir_mount": None,
            }
        ],
    },
}


def _out(capsys) -> str:
    return " ".join(capsys.readouterr().out.split())


def test_plugs_info(populated_plugs, fake_registry, capsys):
    """An installed plug the registry doesn't know: install details only."""
    assert pc.plugs(["info", "laravel"]) == EXIT_OK
    out = _out(capsys)
    assert "laravel" in out and "installed" in out
    assert "not in the plug registry" in out


def test_plugs_info_requires_name(populated_plugs):
    assert pc.plugs(["info"]) == EXIT_USER


def test_plugs_info_unknown_raises_notfound(populated_plugs, fake_registry):
    with pytest.raises(NotFound):
        pc.plugs(["info", "ghost"])


def test_plugs_info_shows_registry_docs_for_a_plug_not_installed(
    populated_plugs, fake_registry, capsys
):
    fake_registry.publish("redis", "8.12.2-1", "x = 1\n", docs=REDIS_DOCS)
    assert pc.plugs(["info", "redis"]) == EXIT_OK
    out = _out(capsys)
    assert "Redis · 8.12.2-1" in out
    assert "Shared Redis container." in out
    assert "One Redis container." in out
    assert "FIN_PLUGS=redis" in out
    assert "filename=" not in out  # docs-site-only fence info is dropped
    assert "Tip: No auth" in out and "[!TIP]" not in out
    assert "REDIS_PORT" in out and "6379" in out
    assert "fin redis-cli" in out and "rc" in out
    assert "redis:8.12.2-alpine" in out and "fin_asset_redis:/data:rw" in out
    assert "fin plugs install redis" in out and "--version" not in out
    assert "/docs/plugs/redis/8.12.2-1" in out


def test_plugs_info_shows_the_installed_versions_docs(
    populated_plugs, fake_registry, capsys
):
    """No --version: the docs of the version that is installed, not the latest."""
    fake_registry.publish(
        "mysql", "1.0.0", "x = 1\n", docs={**REDIS_DOCS, "title": "Old"}
    )
    fake_registry.publish(
        "mysql", "9.9.9", "x = 1\n", docs={**REDIS_DOCS, "title": "New"}
    )
    assert pc.plugs(["info", "mysql"]) == EXIT_OK
    out = _out(capsys)
    assert "installed" in out and "Old · 1.0.0" in out and "New" not in out


def test_plugs_info_version_picks_another_version(
    populated_plugs, fake_registry, capsys
):
    fake_registry.publish(
        "mysql", "1.0.0", "x = 1\n", docs={**REDIS_DOCS, "title": "Old"}
    )
    fake_registry.publish(
        "mysql", "9.9.9", "x = 1\n", docs={**REDIS_DOCS, "title": "New"}
    )
    assert pc.plugs(["info", "mysql", "--version=9.9.9"]) == EXIT_OK
    out = _out(capsys)
    assert "New · 9.9.9 (installed: 1.0.0)" in out


def test_plugs_info_unknown_version_raises(populated_plugs, fake_registry):
    fake_registry.publish("mysql", "1.0.0", "x = 1\n")
    with pytest.raises(NotFound, match="no version 7.0.0"):
        pc.plugs(["info", "mysql", "--version=7.0.0"])


def test_plugs_info_version_without_docs(populated_plugs, fake_registry, capsys):
    fake_registry.publish("redis", "7.4.12", "x = 1\n")
    assert pc.plugs(["info", "redis"]) == EXIT_OK
    assert "published without docs" in _out(capsys)


def test_plugs_info_falls_back_to_local_when_registry_is_down(
    populated_plugs, monkeypatch, capsys
):
    from fincli.plugs import catalog

    def down(name, version=None):
        raise FinError("Could not reach the plug registry.", title="Network Error")

    monkeypatch.setattr(catalog, "fetch_plug_docs", down)
    assert pc.plugs(["info", "laravel"]) == EXIT_OK
    out = _out(capsys)
    assert "laravel" in out and "Could not reach the plug registry" in out


def test_plugs_info_registry_down_and_not_installed_is_an_error(
    populated_plugs, monkeypatch
):
    from fincli.plugs import catalog

    def down(name, version=None):
        raise FinError("Could not reach the plug registry.", title="Network Error")

    monkeypatch.setattr(catalog, "fetch_plug_docs", down)
    with pytest.raises(FinError, match="Could not reach"):
        pc.plugs(["info", "redis"])


def test_plugs_search_requires_query(populated_plugs):
    assert pc.plugs(["search"]) == EXIT_USER


def test_plugs_search_renders_catalog_results(populated_plugs, fake_registry):
    from conftest import plug_source

    for name, plug_type in (("laravel", "APP"), ("postgres", "ASSET")):
        fake_registry.publish(
            name,
            "1.0.0",
            plug_source(name=name, class_name="P", plug_type=plug_type),
            plug_type=plug_type,
        )
    assert pc.plugs(["search", "a"]) == EXIT_OK


def test_plugs_search_no_matches_is_ok(populated_plugs, fake_registry):
    assert pc.plugs(["search", "ghost"]) == EXIT_OK


def test_plugs_search_offline_raises_network_error(populated_plugs, monkeypatch):
    from fincli.plugs import catalog

    def boom(url):
        raise FinError("offline", title="Network Error")

    monkeypatch.setattr(catalog, "_http_get", boom)
    with pytest.raises(FinError) as exc:
        pc.plugs(["search", "anything"])
    assert exc.value.title == "Network Error"


def test_plugs_install_requires_name(populated_plugs):
    assert pc.plugs(["install"]) == EXIT_USER


def test_plugs_install_from_catalog(populated_plugs, monkeypatch):
    from conftest import plug_source

    from fincli.plugs import catalog

    monkeypatch.setattr(
        catalog,
        "fetch_plug_source",
        lambda name, version=None, **_: plug_source(
            name=name, class_name="Redis", plug_type="ASSET"
        ),
    )
    monkeypatch.setattr(
        catalog,
        "fetch_plug_docs",
        lambda name, version=None: {"version": version, "docs": None},
    )
    assert pc.plugs(["install", "redis"]) == EXIT_OK
    assert (populated_plugs / "redis" / "redis.py").is_file()


def test_plugs_install_unknown_raises(populated_plugs, monkeypatch):
    from fincli.plugs import catalog

    def raise_not_found(name, version=None, **_):
        raise NotFound(f"No plug named '{name}' in the catalog.")

    monkeypatch.setattr(catalog, "fetch_plug_source", raise_not_found)
    with pytest.raises(NotFound):
        pc.plugs(["install", "plainname"])


def test_plugs_uninstall_requires_name(populated_plugs):
    assert pc.plugs(["uninstall"]) == EXIT_USER


def test_plugs_uninstall_removes(populated_plugs):
    assert pc.plugs(["uninstall", "mysql"]) == EXIT_OK
    # The mysql plug file should be gone now.
    assert not (populated_plugs / "mysql").exists()


def test_plugs_unknown_subcommand(populated_plugs):
    assert pc.plugs(["frobnicate"]) == EXIT_USER
