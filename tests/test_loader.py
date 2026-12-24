"""Tests for fincli.plugs.loader — discovery of <name>/<name>.py plug folders."""

from __future__ import annotations

import pytest

from fincli.config import Config
from fincli.plugs.base import PlugType
from fincli.plugs.loader import (
    LoadedPlug,
    load_all,
    load_by_name,
    load_plug_file,
    migrate_flat_plugs,
    plug_file,
)

SOURCE = (
    "from fincli.plugs.base import FinPlug, PlugType\n"
    "class P(FinPlug):\n"
    "    name = {name!r}\n"
    "    plug_type = PlugType.APP\n"
)


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture
def plugs_dir(tmp_path, monkeypatch):
    """A fresh PLUGS_DIR pointed at an empty tmp directory."""
    d = tmp_path / "plugs"
    d.mkdir(parents=True)
    monkeypatch.setattr(Config, "PLUGS_DIR", d)
    return d


def test_load_all_finds_dummy_app_plug(plugs_dir, plug_factory):
    path = plug_factory(
        plugs_dir,
        name="dummy",
        class_name="DummyPlug",
        plug_type="APP",
        description="a dummy app",
    )
    loaded = load_all()
    assert len(loaded) == 1
    lp = loaded[0]
    assert isinstance(lp, LoadedPlug)
    assert lp.name == "dummy"
    assert lp.instance.name == "dummy"
    assert lp.plug_type is PlugType.APP  # from the declared plug_type
    assert lp.instance.description == "a dummy app"
    assert lp.path == path  # the real .py file


def test_load_all_explicit_dir_argument(plugs_dir, plug_factory):
    plug_factory(plugs_dir, name="cache", class_name="CachePlug", plug_type="ASSET")
    loaded = load_all(plugs_dir)
    assert [lp.name for lp in loaded] == ["cache"]
    assert loaded[0].plug_type is PlugType.ASSET


def test_load_all_multiple_types(plugs_dir, plug_factory):
    plug_factory(plugs_dir, name="webapp", class_name="WebApp", plug_type="APP")
    plug_factory(plugs_dir, name="db", class_name="Db", plug_type="ASSET")
    plug_factory(plugs_dir, name="tool", class_name="Tool", plug_type="GLOBAL")
    loaded = load_all()
    names = {lp.name: lp.plug_type for lp in loaded}
    assert names == {
        "webapp": PlugType.APP,
        "db": PlugType.ASSET,
        "tool": PlugType.GLOBAL,
    }


def test_load_all_skips_underscore_dot_and_non_py(plugs_dir, plug_factory):
    plug_factory(plugs_dir, name="real", class_name="Real", plug_type="APP")
    _write(plugs_dir / "_helper" / "_helper.py", SOURCE.format(name="h"))
    _write(plugs_dir / ".hidden" / ".hidden.py", SOURCE.format(name="x"))
    (plugs_dir / "notes.txt").write_text("not a plug\n")
    (plugs_dir / "empty").mkdir()  # a folder without empty.py
    _write(plugs_dir / "real" / "helper.py", SOURCE.format(name="other"))
    loaded = load_all()
    assert [lp.name for lp in loaded] == ["real"]  # only <name>/<name>.py loads


def test_the_readme_beside_a_plug_is_not_a_plug(plugs_dir, plug_factory):
    path = plug_factory(plugs_dir, name="real", class_name="Real", plug_type="APP")
    (path.parent / "README.md").write_text("---\ntitle: Real\n---\n")
    assert [lp.name for lp in load_all()] == ["real"]


def test_load_plug_file_no_finplug_subclass(plugs_dir):
    py = plugs_dir / "broken.py"
    py.write_text("X = 1\n")
    assert load_plug_file(py) is None


def test_load_plug_file_import_error_returns_none(plugs_dir):
    py = plugs_dir / "syntaxerr.py"
    py.write_text("def (:\n")  # syntax error
    assert load_plug_file(py) is None


def test_load_plug_file_setup_failure_returns_none(plugs_dir):
    py = plugs_dir / "badsetup.py"
    py.write_text(
        "from fincli.plugs.base import FinPlug, PlugType\n"
        "class BadSetup(FinPlug):\n"
        "    name='bad'\n"
        "    plug_type=PlugType.APP\n"
        "    def setup(self):\n"
        "        raise RuntimeError('boom')\n"
    )
    assert load_plug_file(py) is None


def test_load_by_name_filename_match(plugs_dir, plug_factory):
    plug_factory(plugs_dir, name="laravel", class_name="Laravel", plug_type="APP")
    lp = load_by_name("laravel")
    assert lp is not None
    assert lp.name == "laravel"


def test_load_by_name_unknown_returns_none(plugs_dir):
    assert load_by_name("nope") is None


def test_load_by_name_fallback_to_declared_name(plugs_dir):
    # Folder name differs from the declared plug name.
    _write(plugs_dir / "filename" / "filename.py", SOURCE.format(name="declaredname"))
    lp = load_by_name("declaredname")
    assert lp is not None
    assert lp.instance.name == "declaredname"


def test_load_all_only_counts_class_defined_in_module(plugs_dir):
    # A module that imports FinPlug but defines no subclass of its own.
    _write(
        plugs_dir / "importer" / "importer.py",
        "from fincli.plugs.base import FinPlug  # imported, not subclassed\nVALUE = 1\n",
    )
    assert load_all() == []


def test_one_bad_plug_never_hides_the_others(plugs_dir, plug_factory):
    plug_factory(plugs_dir, name="good", class_name="Good", plug_type="APP")
    _write(plugs_dir / "bad" / "bad.py", "def (:\n")  # syntax error
    assert [lp.name for lp in load_all()] == ["good"]


# --------------------------------------------------------------------------- #
# flat plugs from an older Fin
# --------------------------------------------------------------------------- #
def test_a_flat_plug_file_moves_into_its_folder(plugs_dir):
    (plugs_dir / "laravel.py").write_text(SOURCE.format(name="laravel"))
    [lp] = load_all()
    assert lp.path == plug_file("laravel") == plugs_dir / "laravel" / "laravel.py"
    assert not (plugs_dir / "laravel.py").exists()


def test_load_by_name_moves_flat_plugs_too(plugs_dir):
    (plugs_dir / "laravel.py").write_text(SOURCE.format(name="laravel"))
    assert load_by_name("laravel").path == plugs_dir / "laravel" / "laravel.py"


def test_a_flat_link_to_a_checkout_file_becomes_a_folder_link(tmp_path, plugs_dir):
    """The old dev_link.py linked files; the new layout links the folder."""
    checkout = tmp_path / "fin-plugs" / "plugs" / "redis"
    target = _write(checkout / "redis.py", SOURCE.format(name="redis"))
    (checkout / "README.md").write_text("docs\n")
    (plugs_dir / "redis.py").symlink_to(target)
    [lp] = load_all()
    folder = plugs_dir / "redis"
    assert folder.is_symlink() and folder.resolve() == checkout.resolve()
    assert (folder / "README.md").read_text() == "docs\n"
    assert lp.path == folder / "redis.py"
    assert target.read_text() == SOURCE.format(name="redis")  # checkout untouched


def test_any_other_flat_link_moves_into_a_folder_as_a_link(tmp_path, plugs_dir):
    target = _write(tmp_path / "elsewhere" / "mine.py", SOURCE.format(name="redis"))
    (plugs_dir / "redis.py").symlink_to(target)
    load_all()
    moved = plugs_dir / "redis" / "redis.py"
    assert moved.is_symlink() and moved.resolve() == target.resolve()
    assert not (plugs_dir / "redis").is_symlink()


def test_a_flat_file_next_to_its_folder_is_left_alone(plugs_dir, plug_factory):
    plug_factory(plugs_dir, name="redis", class_name="Redis", plug_type="ASSET")
    (plugs_dir / "redis.py").write_text(SOURCE.format(name="old"))
    assert [lp.path for lp in load_all()] == [plugs_dir / "redis" / "redis.py"]
    assert (plugs_dir / "redis.py").exists()


def test_a_linked_plugs_dir_is_never_rearranged(tmp_path, monkeypatch):
    real = tmp_path / "checkout"
    _write(real / "laravel.py", SOURCE.format(name="laravel"))
    link = tmp_path / "plugs"
    link.symlink_to(real)
    migrate_flat_plugs(link)
    assert (real / "laravel.py").is_file() and not (real / "laravel").exists()
