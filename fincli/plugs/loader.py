"""Plugin loader — discovers and instantiates plugs via importlib.

Discovery model — one folder per plug, the same shape as the fin-plugs repo:

    PLUGS_DIR/
      <plug_name>/
        <plug_name>.py    → defines a FinPlug subclass
        README.md         → its docs (``fin plugs info``; optional)

Only ``<name>/<name>.py`` is loaded; other files in a folder (the README,
``__pycache__``) are never imported. A flat ``PLUGS_DIR/<name>.py`` left by an
older Fin is moved into its folder the first time the loader sees it (a
symlinked flat file pointing at a ``<name>/<name>.py`` checkout file becomes a
symlink to that checkout folder). For development, fin-plugs'
``scripts/dev_link.py`` links the checkout's plug folders into ``PLUGS_DIR``.

The loader imports each file and picks one
class extending :class:`FinPlug`; if a file defines several, the pick is
effectively alphabetical by class name (``inspect.getmembers`` sorts members),
so define one plug class per file. Git-URL installs reject a repo containing
multiple plug *folders*, but a single file with two subclasses still passes.
The loader instantiates the class, calls ``setup()``, and returns it. The
plug's type is its declared ``plug_type``. Load failures are reported as
warnings — one bad plug never crashes Fin.
"""

from __future__ import annotations

import importlib.util
import inspect
import sys
from pathlib import Path
from typing import Iterable

from fincli.config import Config
from fincli.plugs.base import FinPlug, PlugType
from fincli.ui.console import warning


class LoadedPlug:
    """A successfully-loaded plug plus where it came from."""

    def __init__(self, instance: FinPlug, path: Path, plug_type: PlugType):
        self.instance = instance
        self.path = path
        self.plug_type = plug_type

    @property
    def name(self) -> str:
        return self.instance.name


def _find_plug_class(module) -> type[FinPlug] | None:
    """Return a FinPlug subclass defined in *module*, if any.

    ``inspect.getmembers`` sorts classes alphabetically by name, so when a
    module defines several subclasses the pick is alphabetical, not
    definition order.
    """
    for _, obj in inspect.getmembers(module, inspect.isclass):
        if issubclass(obj, FinPlug) and obj is not FinPlug:
            # Only count classes actually defined in this module (not imports).
            if obj.__module__ == module.__name__:
                return obj
    return None


def _import_file(py: Path):
    """Import a plug file and return the module object."""
    mod_name = f"fin_plug_{py.parent.name}_{py.stem}"
    spec = importlib.util.spec_from_file_location(mod_name, py)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot build import spec for {py}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def load_plug_file(py: Path) -> LoadedPlug | None:
    """Load one plug file (``<name>.py``). Returns None on failure."""
    try:
        module = _import_file(py)
    except Exception as exc:  # noqa: BLE001 - we degrade gracefully
        warning(f"Failed to import plug at {py.name}: {exc}")
        return None

    plug_cls = _find_plug_class(module)
    if plug_cls is None:
        warning(f"No FinPlug subclass found in plug '{py.stem}' — skipping.")
        return None

    try:
        instance = plug_cls()
        instance.setup()
    except Exception as exc:  # noqa: BLE001
        warning(f"Failed to initialise plug '{py.stem}': {exc}")
        return None

    return LoadedPlug(instance=instance, path=py, plug_type=instance.plug_type)


def plug_file(name: str, plugs_dir: Path | None = None) -> Path:
    """Where plug *name* lives: ``PLUGS_DIR/<name>/<name>.py``."""
    return (plugs_dir or Config.PLUGS_DIR) / name / f"{name}.py"


def migrate_flat_plugs(base: Path) -> None:
    """Move flat ``<name>.py`` plugs (an older Fin's layout) into folders.

    A regular file moves to ``<name>/<name>.py``. A symlink whose target is a
    ``<name>/<name>.py`` checkout file is replaced by a symlink to that
    folder (so its README comes along); any other symlink moves into the
    folder as is. A name whose folder already exists is left alone, with a
    warning. Never runs when *base* itself is a symlink (a checkout).
    """
    if not base.is_dir() or base.is_symlink():
        return
    for flat in sorted(base.glob("*.py")):
        if flat.name.startswith((".", "_")):
            continue
        folder = base / flat.stem
        if folder.exists() or folder.is_symlink():
            warning(
                f"Plug file {flat} is in the old flat layout but {folder} "
                "already exists — remove one of them."
            )
            continue
        try:
            target = flat.resolve() if flat.is_symlink() else None
            if target is not None and target == plug_file(
                flat.stem, target.parent.parent
            ):
                flat.unlink()
                folder.symlink_to(target.parent, target_is_directory=True)
            else:
                folder.mkdir()
                flat.rename(folder / flat.name)
        except OSError as exc:
            warning(f"Could not move plug {flat} into {folder}/: {exc}")


def _iter_plug_files(base: Path) -> Iterable[Path]:
    """Yield the ``<name>/<name>.py`` plug candidates under *base*."""
    if not base.is_dir():
        return
    for child in sorted(base.iterdir()):
        if child.name.startswith((".", "_")) or not child.is_dir():
            continue
        py = child / f"{child.name}.py"
        if py.is_file():
            yield py
        else:
            warning(f"Plug folder {child} has no {child.name}.py — skipping.")


def load_all(plugs_dir: Path | None = None) -> list[LoadedPlug]:
    """Discover and load every ``<name>/<name>.py`` plug in the plugs directory."""
    base = plugs_dir or Config.PLUGS_DIR
    migrate_flat_plugs(base)
    loaded: list[LoadedPlug] = []
    for py in _iter_plug_files(base):
        lp = load_plug_file(py)
        if lp is not None:
            loaded.append(lp)
    return loaded


def load_by_name(name: str, plugs_dir: Path | None = None) -> LoadedPlug | None:
    """Load a single plug by name.

    Matches the folder first (``<name>/<name>.py``), then falls back to a
    full scan matching each plug's declared ``.name`` attribute.
    """
    base = plugs_dir or Config.PLUGS_DIR
    migrate_flat_plugs(base)
    candidate = plug_file(name, base)
    if candidate.is_file():
        return load_plug_file(candidate)
    for lp in load_all(base):
        if lp.instance.name == name:
            return lp
    return None
