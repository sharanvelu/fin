"""Plug READMEs in the plug folder (fincli.plugs.docs) and ``fin plugs info``.

Install writes the installed version's README beside the plug
(``PLUGS_DIR/<name>/README.md``), update replaces it (archiving the old one
with the replaced file), rollback restores it, uninstall drops the folder;
``info`` for the installed version reads it without the network and builds the
env / commands / containers tables from the installed plug itself.
"""

from __future__ import annotations

import pytest
from conftest import plug_source

from fincli.commands import plugs_cmd as pc
from fincli.config import Config
from fincli.core.errors import FinError
from fincli.plugs import catalog, docs
from fincli.plugs.registry import Registry

#: A plug with an env contract, a command and a container.
BODY = """
    def env_spec(self):
        from fincli.core.env import EnvSpec, EnvVar
        return EnvSpec([EnvVar("CACHE_PORT", default="11211", value_type=int,
                               description="Host port")])

    def commands(self):
        return {"stats": PlugCommand(name="stats", handler=lambda ctx, a: 0,
                                     help="Show stats.", aliases=("st",))}

    def asset_specs(self, env):
        from fincli.plugs.base import ContainerSpec, PortMapping
        return [ContainerSpec(service="cache", image="cache:{version}",
                              container_name="fin_cache",
                              ports=[PortMapping(container=11211, host=11211)])]
"""


def _source(version: str, name: str = "cache") -> str:
    return plug_source(
        name=name,
        class_name="Cache",
        plug_type="ASSET",
        version=version,
        body_extra=BODY.replace("{version}", version),
    )


def _docs(title: str) -> dict:
    return {
        "title": title,
        "summary": f"{title} summary.",
        "markdown": f"## Overview\n\n{title} body.\n",
        "manifest": {"schema": 1, "env": [], "commands": [], "containers": []},
    }


@pytest.fixture
def plugs_dir(tmp_path, monkeypatch):
    plugs = tmp_path / "plugs"
    plugs.mkdir()
    monkeypatch.setattr(Config, "PLUGS_DIR", plugs)
    return plugs


@pytest.fixture
def remote(fake_registry):
    fake_registry.publish("cache", "1.0.0", _source("1.0.0"), docs=_docs("Old"))
    fake_registry.publish("cache", "2.0.0", _source("2.0.0"), docs=_docs("New"))
    fake_registry.publish("cache", "3.0.0", _source("3.0.0"))  # no docs
    return fake_registry


@pytest.fixture
def registry(plugs_dir):
    reg = Registry()
    yield reg
    reg.close()


@pytest.fixture
def offline(monkeypatch):
    """Make any registry call fail, as without a network."""

    def down(*args, **kwargs):
        raise FinError("Could not reach the plug registry.", title="Network Error")

    monkeypatch.setattr(catalog, "_version_meta", down)


def _out(capsys) -> str:
    return " ".join(capsys.readouterr().out.split())


def _readme(name: str = "cache"):
    return Config.PLUGS_DIR / name / "README.md"


def _readme_title(name: str = "cache") -> str | None:
    readme = _readme(name)
    if not readme.is_file():
        return None
    return docs.parse_readme(readme.read_text())["title"]


def _write_plug(plugs_dir, version: str):
    path = plugs_dir / "cache" / "cache.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_source(version))
    return path


# --------------------------------------------------------------------------- #
# README text
# --------------------------------------------------------------------------- #
def test_readme_round_trips_through_frontmatter():
    text = docs.render_readme("Redis", "Shared Redis.", "## Overview\n\nBody.")
    assert text.startswith("---\ntitle: Redis\nsummary: Shared Redis.\n---\n")
    assert docs.parse_readme(text) == {
        "title": "Redis",
        "summary": "Shared Redis.",
        "markdown": "## Overview\n\nBody.\n",
    }


def test_parse_readme_strips_quotes_and_tolerates_no_frontmatter():
    parsed = docs.parse_readme("---\ntitle: \"A: B\"\nsummary: 'x'\n---\nBody\n")
    assert (parsed["title"], parsed["summary"], parsed["markdown"]) == (
        "A: B",
        "x",
        "Body\n",
    )
    bare = docs.parse_readme("Just text.\n", default_title="cache")
    assert bare == {"title": "cache", "summary": "", "markdown": "Just text.\n"}


def test_describe_builds_the_manifest_tables_from_the_plug(plugs_dir):
    from fincli.plugs.loader import load_plug_file

    facts = docs.describe(load_plug_file(_write_plug(plugs_dir, "1.0.0")).instance)
    assert facts["env"] == [
        {
            "name": "CACHE_PORT",
            "required": False,
            "default": "11211",
            "choices": None,
            "type": "int",
            "description": "Host port",
        }
    ]
    assert facts["commands"] == [
        {"name": "stats", "help": "Show stats.", "aliases": ["st"]}
    ]
    [container] = facts["containers"]
    assert container["image"] == "cache:1.0.0"
    assert container["ports"] == ["11211:11211/tcp"]


# --------------------------------------------------------------------------- #
# lifecycle
# --------------------------------------------------------------------------- #
def test_install_saves_the_installed_versions_readme(registry, remote):
    registry.install("cache", version="1.0.0")
    assert _readme_title() == "Old"
    assert _readme().parent == Config.PLUGS_DIR / "cache"  # beside cache.py


def test_install_of_a_docs_less_version_saves_nothing(registry, remote):
    registry.install("cache", version="3.0.0")
    assert _readme_title() is None


def test_install_succeeds_when_the_docs_fetch_fails(registry, remote, monkeypatch):
    def broken(name, version=None):
        raise FinError("Could not reach the plug registry.")

    monkeypatch.setattr(catalog, "fetch_plug_docs", broken)
    registry.install("cache", version="1.0.0")
    assert (Config.PLUGS_DIR / "cache" / "cache.py").is_file()
    assert _readme_title() is None


def test_update_replaces_and_rollback_restores_the_readme(
    registry, remote, monkeypatch
):
    registry.install("cache", version="1.0.0")
    registry.update("cache", version="2.0.0")
    assert _readme_title() == "New"
    [archived] = registry.history("cache")
    assert archived.with_suffix(".md").is_file()

    # Rollback needs no network, and brings the old README back with the file.
    monkeypatch.setattr(catalog, "_version_meta", None)
    registry.rollback("cache")
    assert _readme_title() == "Old"
    assert not archived.with_suffix(".md").exists()


def test_update_to_a_docs_less_version_forgets_the_old_readme(registry, remote):
    registry.install("cache", version="1.0.0")
    registry.update("cache", version="3.0.0")
    assert _readme_title() is None
    registry.rollback("cache")
    assert _readme_title() == "Old"


def test_uninstall_drops_the_readme(registry, remote):
    registry.install("cache", version="1.0.0")
    registry.uninstall("cache")
    assert not (Config.PLUGS_DIR / "cache").exists()


def test_git_install_saves_the_repos_readme(registry, tmp_path):
    from test_registry import _make_git_plug_repo

    readme = docs.render_readme("From git", "Git summary.", "Git body.\n")
    repo = _make_git_plug_repo(
        tmp_path / "gitrepo",
        {"cache/cache.py": _source("1.0.0"), "cache/README.md": readme},
    )
    registry.install("ignored", repo_url=str(repo))
    assert _readme().read_text() == readme


# --------------------------------------------------------------------------- #
# fin plugs info
# --------------------------------------------------------------------------- #
def test_info_reads_the_saved_readme_offline(plugs_dir, remote, capsys, monkeypatch):
    reg = Registry()
    reg.install("cache", version="1.0.0")
    reg.close()
    monkeypatch.setattr(catalog, "_version_meta", None)  # any registry call fails

    assert pc.plugs(["info", "cache"]) == EXIT_OK
    out = _out(capsys)
    assert "Old · 1.0.0" in out and "Old summary." in out and "Old body." in out
    # Tables come from the installed plug, not the (empty) published manifest.
    assert "CACHE_PORT" in out and "11211" in out
    assert "fin stats" in out and "st" in out
    assert "cache:1.0.0" in out and "fin_cache" in out
    assert "/docs/plugs/cache/1.0.0" in out
    assert "Install with" not in out


def test_info_version_flag_for_the_installed_version_stays_local(
    plugs_dir, remote, capsys, monkeypatch
):
    reg = Registry()
    reg.install("cache", version="1.0.0")
    reg.close()
    monkeypatch.setattr(catalog, "_version_meta", None)
    assert pc.plugs(["info", "cache", "--version=1.0.0"]) == EXIT_OK
    assert "Old · 1.0.0" in _out(capsys)


def test_info_other_version_comes_from_the_registry(plugs_dir, remote, capsys):
    reg = Registry()
    reg.install("cache", version="1.0.0")
    reg.close()
    assert pc.plugs(["info", "cache", "--version=2.0.0"]) == EXIT_OK
    out = _out(capsys)
    assert "New · 2.0.0 (installed: 1.0.0)" in out
    assert _readme_title() == "Old"  # another version is never saved


def test_info_fetches_and_saves_a_readme_missing_on_disk(
    plugs_dir, remote, capsys, monkeypatch
):
    """A plug installed before READMEs were saved gets it on first info."""
    _write_plug(plugs_dir, "2.0.0")
    assert pc.plugs(["info", "cache"]) == EXIT_OK
    assert "New · 2.0.0" in _out(capsys)
    assert _readme_title() == "New"

    monkeypatch.setattr(catalog, "_version_meta", None)
    assert pc.plugs(["info", "cache"]) == EXIT_OK
    assert "New body." in _out(capsys)


def test_info_offline_without_a_saved_readme_still_shows_the_tables(
    plugs_dir, offline, capsys
):
    _write_plug(plugs_dir, "2.0.0")
    assert pc.plugs(["info", "cache"]) == EXIT_OK
    out = _out(capsys)
    assert "Could not reach the plug registry" in out
    assert "CACHE_PORT" in out and "fin stats" in out


def test_info_of_a_local_plug_shows_its_tables_without_a_docs_link(
    plugs_dir, fake_registry, capsys
):
    _write_plug(plugs_dir, "1.0.0")
    assert pc.plugs(["info", "cache"]) == EXIT_OK
    out = _out(capsys)
    assert "not in the plug registry" in out
    assert "CACHE_PORT" in out
    assert "/docs/plugs/" not in out


def test_info_of_a_dev_linked_plug_reads_the_checkout_readme_live(
    tmp_path, plugs_dir, offline, capsys
):
    checkout = tmp_path / "fin-plugs" / "plugs" / "cache"
    checkout.mkdir(parents=True)
    (checkout / "cache.py").write_text(_source("1.0.0"))
    readme = checkout / "README.md"
    readme.write_text(docs.render_readme("Dev", "Dev summary.", "Draft one.\n"))
    (plugs_dir / "cache").symlink_to(checkout, target_is_directory=True)

    assert pc.plugs(["info", "cache"]) == EXIT_OK
    assert "Draft one." in _out(capsys)
    readme.write_text(docs.render_readme("Dev", "Dev summary.", "Draft two.\n"))
    assert pc.plugs(["info", "cache"]) == EXIT_OK
    out = _out(capsys)
    assert "Draft two." in out and "/docs/plugs/" not in out
    assert _readme().resolve() == readme.resolve()  # the checkout's own file


def test_info_of_a_git_plug_reads_its_saved_readme(registry, tmp_path, capsys):
    from test_registry import _make_git_plug_repo

    repo = _make_git_plug_repo(
        tmp_path / "gitrepo",
        {
            "cache/cache.py": _source("1.0.0"),
            "cache/README.md": docs.render_readme("Git", "S.", "Git body.\n"),
        },
    )
    registry.install("ignored", repo_url=str(repo))
    assert pc.plugs(["info", "cache"]) == EXIT_OK
    out = _out(capsys)
    assert "Git · 1.0.0" in out and "Git body." in out
    assert "/docs/plugs/" not in out


EXIT_OK = 0
