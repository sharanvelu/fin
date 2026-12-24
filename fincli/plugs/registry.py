"""Plugin registry — SQLite-cached metadata over the installed plugs.

The plugs on disk (``PLUGS_DIR/<name>/<name>.py``) are the source of
truth; this SQLite cache (``~/.fin/registry.db``) lets Fin answer "what plugs
exist and of what type" without importing every plug on every invocation.

The registry also backs the ``fin plugs`` commands:
    list / info / search / install / update / rollback / uninstall

``search``, ``install`` and ``update`` talk to the Fin plug registry API over
plain HTTPS (see :mod:`fincli.plugs.catalog`). Every plug file that ``update``
or ``rollback`` replaces is first copied to ``PLUG_HISTORY_DIR/<name>/`` so
``rollback`` can restore it. Each plug's folder also holds the installed
version's ``README.md`` (see :mod:`fincli.plugs.docs`), written, archived and
restored together with the plug file. A second table records where each plug was
installed from (catalog or git); unlike the plug cache it survives ``sync``.
"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path

from fincli.config import Config
from fincli.core.errors import FinError, NotFound
from fincli.plugs.loader import load_all, plug_file


@dataclass
class PlugRecord:
    """A registry row describing an installed plug."""

    name: str
    version: str
    plug_type: str
    description: str
    commands: str  # comma-separated
    path: str


@dataclass
class PlugChange:
    """The outcome of updating / rolling back one plug.

    *status* is one of ``updated``, ``downgraded``, ``restored``,
    ``unchanged``, ``skipped`` or ``failed``; *detail* explains the last two.
    """

    name: str
    old_version: str
    new_version: str | None = None
    status: str = "unchanged"
    detail: str = ""


#: How many replaced files ``PLUG_HISTORY_DIR`` keeps per plug.
HISTORY_LIMIT = 10

_SCHEMA = """
CREATE TABLE IF NOT EXISTS plugs (
    name        TEXT PRIMARY KEY,
    version     TEXT NOT NULL,
    plug_type   TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    commands    TEXT NOT NULL DEFAULT '',
    path        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS plug_sources (
    name     TEXT PRIMARY KEY,
    source   TEXT NOT NULL,            -- 'catalog' or 'git'
    location TEXT NOT NULL DEFAULT ''  -- the git URL for 'git'
);
"""


class Registry:
    """SQLite-backed registry of installed plugs."""

    def __init__(self, db_path: Path | None = None):
        Config.ensure_dirs()
        self.db_path = db_path or Config.REGISTRY_DB
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # --- sync ---------------------------------------------------------------
    def sync(self) -> int:
        """Re-scan the plugs directory and refresh the cache.

        Returns the number of plugs recorded. Loading is graceful: failed
        plugs are simply absent from the cache.
        """
        loaded = load_all()
        self._conn.execute("DELETE FROM plugs")
        for lp in loaded:
            info = lp.instance.info()
            self._conn.execute(
                "INSERT OR REPLACE INTO plugs "
                "(name, version, plug_type, description, commands, path) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    info["name"] or lp.path.stem,
                    info["version"],
                    info["type"],
                    info["description"],
                    ",".join(info["commands"]),
                    str(lp.path),
                ),
            )
        self._conn.commit()
        return len(loaded)

    # --- queries ------------------------------------------------------------
    def all(self, *, refresh: bool = True) -> list[PlugRecord]:
        if refresh:
            self.sync()
        rows = self._conn.execute(
            "SELECT * FROM plugs ORDER BY plug_type, name"
        ).fetchall()
        return [self._row(r) for r in rows]

    def get(self, name: str, *, refresh: bool = True) -> PlugRecord:
        if refresh:
            self.sync()
        row = self._conn.execute(
            "SELECT * FROM plugs WHERE name = ?", (name,)
        ).fetchone()
        if row is None:
            raise NotFound(f"Plug '{name}' is not installed.")
        return self._row(row)

    def by_type(self, plug_type: str, *, refresh: bool = True) -> list[PlugRecord]:
        if refresh:
            self.sync()
        rows = self._conn.execute(
            "SELECT * FROM plugs WHERE plug_type = ? ORDER BY name",
            (plug_type.upper(),),
        ).fetchall()
        return [self._row(r) for r in rows]

    @staticmethod
    def _row(row: sqlite3.Row) -> PlugRecord:
        return PlugRecord(
            name=row["name"],
            version=row["version"],
            plug_type=row["plug_type"],
            description=row["description"],
            commands=row["commands"],
            path=row["path"],
        )

    # --- catalog operations ---------------------------------------------------
    def search(self, query: str) -> list[dict]:
        """Search the remote plug catalog by name/description.

        Each returned entry is a catalog dict (name, type, version, versions,
        description, commands, file) plus ``installed`` / ``installed_version``
        from the local registry.
        """
        from fincli.plugs import catalog

        results = catalog.search_catalog(query)
        installed = {r.name: r.version for r in self.all()}
        for entry in results:
            entry["installed"] = entry.get("name") in installed
            entry["installed_version"] = installed.get(str(entry.get("name")))
        return results

    def install(
        self, name: str, *, version: str | None = None, repo_url: str | None = None
    ) -> Path:
        """Install a plug into ``PLUGS_DIR/<name>/<name>.py`` (+ its README).

        A plain name fetches the plug from the plug registry — its latest
        version, or *version* when given; a git URL clones the repo and
        installs the one plug folder (``<name>/<name>.py``) it contains.
        """
        url = repo_url or (name if _looks_like_git(name) else None)
        if url is None:
            dest = self._install_from_catalog(name, version)
            self._set_source(dest.stem, "catalog")
            return dest
        if version is not None:
            raise FinError(
                "--version only applies to catalog plugs; a git install takes "
                "the plug as it is in the repo.",
                title="Invalid Argument",
            )
        dest = self._install_from_git(url)
        self._set_source(dest.stem, "git", url)
        return dest

    def _install_from_catalog(self, name: str, version: str | None = None) -> Path:
        """Fetch a catalog plug (latest or *version*) into PLUGS_DIR."""
        from fincli.plugs import catalog

        catalog.validate_name(name)
        if version is not None:
            catalog.validate_version(version)
        self._refuse_if_installed(name)
        source = catalog.fetch_plug_source(name, version)
        lp = self._validate_downloaded(name, version, source)
        dest = self._place(name, source)
        self._save_registry_docs(dest, name, str(lp.instance.version))
        return dest

    @staticmethod
    def _save_registry_docs(dest: Path, name: str, version: str) -> None:
        """Write the registry's README of *name* at *version* beside *dest*.

        Best effort: a failure (offline, an older registry) leaves no README
        and never fails the install; ``fin plugs info`` then fetches it.
        """
        from fincli.plugs import catalog, docs

        docs.clear(dest)
        try:
            remote = catalog.fetch_plug_docs(name, version)
        except (FinError, OSError, ValueError):
            return
        if remote["docs"] is not None:
            d = remote["docs"]
            docs.save(dest, docs.render_readme(d["title"], d["summary"], d["markdown"]))

    # --- update / rollback ------------------------------------------------------
    def update(self, name: str, *, version: str | None = None) -> PlugChange:
        """Replace an installed catalog plug with its latest or *version*.

        Going to a lower version is allowed (a downgrade). The replaced file
        is kept for :meth:`rollback`.
        """
        from fincli.plugs import catalog

        self._refuse_if_dev_checkout()
        catalog.validate_name(name)
        if version is not None:
            catalog.validate_version(version)
        record = self.get(name)
        self._refuse_if_dev_link(record)
        return self._update(record, version, catalog.fetch_catalog_document())

    def update_all(self) -> list[PlugChange]:
        """Update every installed catalog plug to its latest version.

        Plugs installed from git, or absent from the catalog (local plugs),
        are skipped; a failure on one plug is reported, not raised.
        """
        from fincli.plugs import catalog

        self._refuse_if_dev_checkout()
        document = catalog.fetch_catalog_document()
        results = []
        for record in self.all():
            if _is_dev_link(Path(record.path)):
                results.append(
                    PlugChange(
                        record.name,
                        record.version,
                        None,
                        "skipped",
                        "development symlink",
                    )
                )
                continue
            try:
                results.append(self._update(record, None, document))
            except NotFound:
                results.append(
                    PlugChange(
                        record.name,
                        record.version,
                        None,
                        "skipped",
                        "not in the catalog",
                    )
                )
            except FinError as exc:
                results.append(
                    PlugChange(record.name, record.version, None, "failed", exc.message)
                )
        return results

    def _update(
        self, record: PlugRecord, version: str | None, document: dict
    ) -> PlugChange:
        from fincli.plugs import catalog

        source_kind, location = self._source(record.name)
        if source_kind == "git":
            if version is None:
                return PlugChange(
                    record.name,
                    record.version,
                    None,
                    "skipped",
                    f"installed from git ({location})",
                )
            raise FinError(
                f"Plug '{record.name}' was installed from git ({location}); "
                "versions only apply to catalog plugs. Uninstall it and "
                "install it from the catalog instead.",
                title="Invalid Argument",
            )
        entry = catalog.find_entry(record.name, document)
        target = version or catalog.latest_version(entry)
        if target == record.version:
            return PlugChange(record.name, record.version, target, "unchanged")
        source = catalog.fetch_plug_source(record.name, version)
        lp = self._validate_downloaded(record.name, version, source)
        new_version = str(lp.instance.version)
        self._archive(record)
        dest = self._place(record.name, source)
        self._save_registry_docs(dest, record.name, new_version)
        self._set_source(record.name, "catalog")
        return PlugChange(
            record.name,
            record.version,
            new_version,
            _direction(record.version, new_version),
        )

    def rollback(self, name: str, *, version: str | None = None) -> PlugChange:
        """Restore the plug file replaced most recently, or install *version*.

        Without *version*, rollback steps back through the plug's local
        history (newest first) and consumes the entry it restores; it works
        offline and for git plugs. ``update`` returns to the latest again.
        """
        self._refuse_if_dev_checkout()
        if version is not None:
            return self.update(name, version=version)
        record = self.get(name)
        self._refuse_if_dev_link(record)
        history = self.history(name)
        if not history:
            raise FinError(
                f"No previous version of '{name}' to roll back to. Install a "
                f"specific catalog version with 'fin plugs rollback {name} "
                "--version=X'.",
                title="Nothing to Roll Back",
            )
        previous = history[-1]
        source = previous.read_text(encoding="utf-8")
        lp = self._validate_source(name, source)
        dest = self._place(name, source)
        self._restore_docs(dest, previous)
        previous.unlink()
        return PlugChange(name, record.version, str(lp.instance.version), "restored")

    def history(self, name: str) -> list[Path]:
        """Replaced plug files kept for *name*, oldest first."""
        directory = Config.PLUG_HISTORY_DIR / name
        if not directory.is_dir():
            return []
        return sorted(directory.glob("*.py"), key=_history_index)

    @staticmethod
    def history_version(path: Path) -> str:
        """The plug version recorded in a history file's name."""
        return path.stem.partition("-")[2] or "?"

    def _archive(self, record: PlugRecord) -> None:
        """Copy the installed file of *record* into its history (bounded)."""
        current = Path(record.path)
        if not current.is_file():
            return
        directory = Config.PLUG_HISTORY_DIR / record.name
        directory.mkdir(parents=True, exist_ok=True)
        existing = self.history(record.name)
        index = _history_index(existing[-1]) + 1 if existing else 1
        archived = directory / f"{index:04d}-{record.version}.py"
        shutil.copyfile(current, archived)
        from fincli.plugs import docs

        readme = docs.readme_path(current)
        if readme.is_file():
            shutil.copyfile(readme, archived.with_suffix(".md"))
        for stale in self.history(record.name)[:-HISTORY_LIMIT]:
            stale.unlink()
            stale.with_suffix(".md").unlink(missing_ok=True)

    @staticmethod
    def _restore_docs(dest: Path, previous: Path) -> None:
        """Bring back the README archived with *previous* (or drop the README)."""
        from fincli.plugs import docs

        readme = previous.with_suffix(".md")
        if readme.is_file():
            docs.save(dest, readme.read_text(encoding="utf-8"))
            readme.unlink()
        else:
            docs.clear(dest)

    def _validate_downloaded(self, name: str, version: str | None, source: str):
        """Validate a catalog download: a real plug, the right name/version."""
        lp = self._validate_source(name, source)
        if lp.instance.name != name:
            raise FinError(
                f"The downloaded plug declares name '{lp.instance.name}', "
                f"expected '{name}' — refusing to install it.",
                title="Invalid Plug",
            )
        if version is not None and str(lp.instance.version) != version:
            raise FinError(
                f"The downloaded plug '{name}' declares version "
                f"{lp.instance.version}, expected {version} — refusing to "
                "install it.",
                title="Invalid Plug",
            )
        return lp

    @staticmethod
    def _refuse_if_dev_checkout() -> None:
        """Refuse to overwrite plug files when PLUGS_DIR is a dev symlink."""
        if Config.PLUGS_DIR.is_symlink():
            raise FinError(
                f"{Config.PLUGS_DIR} is a symlink to {Config.PLUGS_DIR.resolve()} "
                "(a development checkout); Fin won't overwrite plug files "
                "there. Switch plug versions with git in that checkout instead.",
                title="Development Plugs Directory",
            )

    @staticmethod
    def _refuse_if_dev_link(record: PlugRecord) -> None:
        """Refuse to overwrite a plug linked in from a checkout.

        fin-plugs' ``scripts/dev_link.py`` links each plug folder into
        PLUGS_DIR; writing through the link would change the checkout.
        """
        path = Path(record.path)
        if _is_dev_link(path):
            link = path if path.is_symlink() else path.parent
            raise FinError(
                f"{link} is a symlink to {link.resolve()} (a development "
                "checkout); Fin won't overwrite plug files there. Switch plug "
                "versions with git in that checkout instead.",
                title="Development Plugs Directory",
            )

    # --- install sources --------------------------------------------------------
    def _set_source(self, name: str, source: str, location: str = "") -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO plug_sources (name, source, location) "
            "VALUES (?, ?, ?)",
            (name, source, location),
        )
        self._conn.commit()

    def source(self, name: str) -> tuple[str, str]:
        """Where an installed plug came from: ``(catalog|git, location)``."""
        return self._source(name)

    def _source(self, name: str) -> tuple[str, str]:
        """``(source, location)`` of an installed plug.

        Plugs installed before sources were recorded count as catalog plugs.
        """
        row = self._conn.execute(
            "SELECT source, location FROM plug_sources WHERE name = ?", (name,)
        ).fetchone()
        return (row["source"], row["location"]) if row else ("catalog", "")

    def _install_from_git(self, url: str) -> Path:
        """Clone a plug repo and install the one plug folder in it.

        A plug is a folder holding ``<name>.py`` (and its ``README.md``),
        named after the plug: ``<name>/<name>.py`` at the repo root or
        ``plugs/<name>/<name>.py``. The repo must contain exactly one loadable
        plug, whose declared ``name`` equals its folder. Flat ``<name>.py``
        files (the old layout) are rejected.
        """
        import tempfile

        from fincli.plugs import catalog
        from fincli.plugs.loader import load_plug_file

        if shutil.which("git") is None:
            raise FinError("git is required to install plugs but was not found.")

        with tempfile.TemporaryDirectory(prefix="fin-plug-git-") as tmp:
            clone = Path(tmp) / "repo"
            try:
                subprocess.run(
                    ["git", "clone", "--depth", "1", url, str(clone)],
                    check=True,
                    capture_output=True,
                    text=True,
                )
            except subprocess.CalledProcessError as exc:
                raise FinError(f"git clone failed: {exc.stderr.strip()}") from exc

            bases = [b for b in (clone, clone / "plugs") if b.is_dir()]
            candidates = [
                folder / f"{folder.name}.py"
                for base in bases
                for folder in sorted(base.iterdir())
                if folder.is_dir()
                and not folder.name.startswith((".", "_"))
                and (folder / f"{folder.name}.py").is_file()
            ]
            plugs = [lp for lp in map(load_plug_file, candidates) if lp is not None]
            if not plugs:
                flat = any(
                    not py.name.startswith((".", "_"))
                    for base in bases
                    for py in base.glob("*.py")
                )
                hint = (
                    " Flat <name>.py files are no longer supported: move the "
                    "plug into its own folder, <name>/<name>.py."
                    if flat
                    else ""
                )
                raise FinError(
                    f"No loadable Fin plug found in {url} (looked for "
                    "<name>/<name>.py at the repo root and under plugs/)." + hint,
                    title="Invalid Plug",
                )
            for lp in plugs:
                if lp.instance.name != lp.path.stem:
                    raise FinError(
                        f"The plug in {lp.path.parent.name}/{lp.path.name} "
                        f"declares name '{lp.instance.name}'; its folder and "
                        "file must be named after it.",
                        title="Invalid Plug",
                    )
            if len(plugs) > 1:
                names = ", ".join(sorted(lp.instance.name for lp in plugs))
                raise FinError(
                    f"{url} contains multiple plugs ({names}) — install them "
                    "individually by name from the catalog instead.",
                    title="Invalid Plug",
                )
            lp = plugs[0]
            name = catalog.validate_name(lp.instance.name)
            self._refuse_if_installed(name)
            dest = self._place(name, lp.path.read_text(encoding="utf-8"))
            from fincli.plugs import docs

            readme = docs.readme_path(lp.path)
            docs.clear(dest)
            if readme.is_file():
                docs.save(dest, readme.read_text(encoding="utf-8"))
            return dest

    def _refuse_if_installed(self, name: str) -> None:
        """Raise FinError if *name* already exists on disk or in the cache."""
        dest = plug_file(name)
        existing = str(dest.parent) if dest.parent.exists() else None
        if existing is None:
            try:
                existing = self.get(name).path
            except NotFound:
                return
        raise FinError(
            f"Plug '{name}' is already installed at {existing}. Use "
            f"'fin plugs update {name} [--version=X]' to change its version, "
            f"or 'fin plugs uninstall {name}' first to reinstall."
        )

    @staticmethod
    def _validate_source(name: str, source: str):
        """Load *source* from a scratch dir; raise unless it is a real plug."""
        import tempfile

        from fincli.plugs.loader import load_plug_file

        with tempfile.TemporaryDirectory(prefix="fin-plug-") as tmp:
            staged = Path(tmp) / f"{name}.py"
            staged.write_text(source, encoding="utf-8")
            lp = load_plug_file(staged)
        if lp is None:
            raise FinError(
                f"The downloaded file for '{name}' is not a loadable Fin "
                "plug — refusing to install it.",
                title="Invalid Plug",
            )
        return lp

    def _place(self, name: str, source: str) -> Path:
        """Write the validated plug source to PLUGS_DIR and re-sync."""
        Config.ensure_dirs()
        dest = plug_file(name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(source, encoding="utf-8")
        _drop_bytecode(dest)
        self.sync()
        return dest

    def uninstall(self, name: str) -> Path:
        """Remove an installed plug (its folder) from disk.

        A folder linked in from a checkout loses only the link.
        """
        record = self.get(name)
        path = Path(record.path)
        if not path.is_file():
            raise NotFound(f"Plug '{name}' not found on disk at {path}.")
        folder = path.parent
        if folder.is_symlink():
            folder.unlink()
        elif folder.parent == Config.PLUGS_DIR:
            shutil.rmtree(folder)  # never follows a symlinked plug file
        else:
            path.unlink()
        shutil.rmtree(Config.PLUG_HISTORY_DIR / name, ignore_errors=True)
        self._conn.execute("DELETE FROM plug_sources WHERE name = ?", (name,))
        self._conn.commit()
        self.sync()
        return path


def _drop_bytecode(source_path: Path) -> None:
    """Delete the cached ``.pyc`` of a plug file that was just rewritten.

    The import system trusts a ``.pyc`` whose recorded source size and mtime
    (whole seconds) match. Swapping between versions of equal length within
    the same second (1.0.0 <-> 1.2.0) would otherwise keep loading the old code.
    """
    import importlib.util

    try:
        Path(importlib.util.cache_from_source(str(source_path))).unlink(missing_ok=True)
    except (NotImplementedError, ValueError, OSError):
        pass


def _history_index(path: Path) -> int:
    """The sequence number prefixing a history file (``0003-1.1.0.py``)."""
    prefix = path.stem.partition("-")[0]
    return int(prefix) if prefix.isdigit() else 0


def _direction(old: str, new: str) -> str:
    from fincli.plugs.catalog import version_key

    return "downgraded" if version_key(new) < version_key(old) else "updated"


def _looks_like_git(value: str) -> bool:
    return value.startswith(
        ("http://", "https://", "git@", "ssh://")
    ) or value.endswith(".git")


def _is_dev_link(path: Path) -> bool:
    """Whether the plug file at *path*, or its folder, is a dev symlink."""
    return path.is_symlink() or path.parent.is_symlink()
