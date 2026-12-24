"""Plug management commands: ``fin plugs list|info|search|install|update|rollback|uninstall``.

``info`` shows a plug's docs (README, env vars, commands, containers): the
installed version's from disk (offline), any other version's, or a plug that
is not installed, from the registry; plus its install details.
"""

from __future__ import annotations

import re

from fincli.app import EXIT_OK, EXIT_USER
from fincli.commands import reserved
from fincli.plugs.registry import PlugChange, Registry
from fincli.ui.console import console, error, hint, info, success


@reserved(
    "plugs",
    help="Manage plugs: list | info | search | install | update | rollback | uninstall.",
    group="Plugs",
    usage="fin plugs <list|info|search|install|update|rollback|uninstall> [name] [--version=X]",
    subcommands=(
        ("list", "List installed plugs (name, version, type, commands)."),
        (
            "info <name>",
            "Show a plug's docs (env vars, commands, containers) and install "
            "details; offline when installed (--version for another version).",
        ),
        ("search <query>", "Search the plug registry (with available versions)."),
        (
            "install <name|git-url>",
            "Install a plug from the registry (latest, or --version) or a git repo.",
        ),
        (
            "update [name]",
            "Update a plug to the latest (or --version); no name updates all.",
        ),
        (
            "rollback <name>",
            "Restore the plug's previous version (or install --version).",
        ),
        ("uninstall <name>", "Remove an installed plug (its folder)."),
    ),
    options=(
        (
            "--version=X",
            "With info/install/update/rollback: use registry version X.",
        ),
    ),
    examples=(
        "fin plugs list",
        "fin plugs search postgres",
        "fin plugs info postgres",
        "fin plugs info postgres --version=17.12",
        "fin plugs install laravel",
        "fin plugs install postgres --version=17.12",
        "fin plugs update",
        "fin plugs update postgres --version=19.0",
        "fin plugs rollback postgres",
        "fin plugs install https://github.com/acme/fin-plug-django.git",
    ),
)
def plugs(args: list[str]) -> int:
    try:
        positionals, version = _parse_args(args)
    except ValueError as exc:
        error(str(exc), title="Invalid Argument")
        return EXIT_USER
    sub = positionals[0] if positionals else "list"
    target = positionals[1] if len(positionals) > 1 else None

    if version is not None and sub not in _VERSIONED:
        error(
            f"--version only applies to: {', '.join(_VERSIONED)}.",
            title="Invalid Argument",
        )
        return EXIT_USER

    registry = Registry()
    try:
        if sub in ("list", "ls"):
            return _list(registry)
        if sub == "info":
            return _info(registry, target, version)
        if sub == "search":
            return _search(registry, target)
        if sub == "install":
            return _install(registry, target, version)
        if sub in ("update", "upgrade"):
            return _update(registry, target, version)
        if sub == "rollback":
            return _rollback(registry, target, version)
        if sub == "uninstall":
            return _uninstall(registry, target)
        error(f"Unknown 'plugs' subcommand: {sub}.", title="Invalid Argument")
        return EXIT_USER
    finally:
        registry.close()


#: Subcommands that accept --version.
_VERSIONED = ("info", "install", "update", "rollback")


def _parse_args(args: list[str]) -> tuple[list[str], str | None]:
    """Split *args* into positionals and the ``--version`` value.

    Accepts ``--version=X`` and ``--version X``; any other flag is an error.
    """
    positionals: list[str] = []
    version: str | None = None
    rest = iter(args)
    for arg in rest:
        if arg == "--version":
            version = next(rest, None)
            if version is None or version.startswith("-"):
                raise ValueError("--version needs a value, e.g. --version=8.12.2")
        elif arg.startswith("--version="):
            version = arg.partition("=")[2]
            if not version:
                raise ValueError("--version needs a value, e.g. --version=8.12.2")
        elif arg.startswith("-"):
            raise ValueError(f"Unknown option: {arg}")
        else:
            positionals.append(arg)
    return positionals, version


def _list(registry: Registry) -> int:
    from rich.table import Table

    records = registry.all()
    if not records:
        info("No plugs installed.")
        return EXIT_OK
    table = Table(title="Installed Plugs", header_style="bold cyan", expand=False)
    table.add_column("Name", style="bold")
    table.add_column("Version", style="magenta")
    table.add_column("Type")
    table.add_column("Status")
    table.add_column("Commands")
    type_colors = {"APP": "green", "ASSET": "cyan", "GLOBAL": "yellow"}
    for r in records:
        color = type_colors.get(r.plug_type, "white")
        table.add_row(
            r.name,
            r.version,
            f"[{color}]{r.plug_type}[/{color}]",
            "[green]loaded[/green]",
            r.commands or "-",
        )
    console.print(table)
    return EXIT_OK


def _info(registry: Registry, name: str | None, version: str | None) -> int:
    """A plug's install details (when installed) and its docs.

    For the installed version (no *version*, or the installed one) the docs
    come from disk: the README in the plug's folder (written at install
    time, or a dev-linked checkout's own), with the env / commands /
    containers tables built from the installed plug itself, so ``info``
    works offline. A registry plug installed before READMEs were saved has
    its README fetched once and saved. Any other version, or a plug that is
    not installed, is read from the registry.
    """
    from fincli.core.errors import NotFound

    if not name:
        error("Usage: fin plugs info <name> [--version=X]", title="Invalid Argument")
        return EXIT_USER
    try:
        record = registry.get(name)
    except NotFound:
        record = None

    if record is not None and version in (None, record.version):
        _print_installed(registry, record)
        _info_installed(registry, record)
    else:
        _info_registry(name, version, installed=record)
    return EXIT_OK


def _info_installed(registry: Registry, record) -> None:
    """Docs of the installed version, from disk (see :func:`_info`)."""
    from pathlib import Path

    from fincli.core.errors import FinError, NotFound
    from fincli.plugs import catalog, docs
    from fincli.plugs.loader import load_plug_file

    path = Path(record.path)
    lp = load_plug_file(path)
    manifest = docs.describe(lp.instance) if lp is not None else {}
    readme = docs.local(record.name, path)
    kind, location = registry.source(record.name)
    dev = docs.is_dev_link(path)
    published = kind == "catalog" and not dev
    missing = None
    if readme is None:
        if dev:
            missing = f"no README.md beside {path.resolve()}"
        elif kind == "git":
            missing = f"the repo ({location}) has no README.md for it"
        else:
            try:
                remote = catalog.fetch_plug_docs(record.name, record.version)
            except NotFound:
                published = False
                missing = "this version is not in the plug registry"
            except FinError as exc:
                missing = exc.message
            else:
                d = remote["docs"]
                if d is None:
                    missing = "this version was published without docs"
                else:
                    readme = {k: d[k] for k in ("title", "summary", "markdown")}
                    docs.save(
                        path,
                        docs.render_readme(d["title"], d["summary"], d["markdown"]),
                    )
    _print_docs(
        record.name,
        record.version,
        readme,
        manifest,
        installed=record,
        pinned=False,
        docs_url=published,
        missing=missing,
    )


def _info_registry(name: str, version: str | None, *, installed) -> None:
    """Docs of a registry version: not installed, or another version."""
    from fincli.plugs import catalog

    remote = catalog.fetch_plug_docs(name, version)
    d = remote["docs"]
    _print_docs(
        name,
        remote["version"],
        None if d is None else {k: d[k] for k in ("title", "summary", "markdown")},
        {} if d is None else d["manifest"],
        installed=installed,
        pinned=version is not None,
        docs_url=True,
        missing=None if d is not None else "this version was published without docs",
    )


def _print_installed(registry: Registry, r) -> None:
    info(f"[bold]{r.name}[/bold] v{r.version} [dim](installed)[/dim]")
    console.print(f"  type:        {r.plug_type}")
    console.print(f"  description: {r.description or '-'}")
    console.print(f"  commands:    {r.commands or '-'}")
    console.print(f"  path:        [dim]{r.path}[/dim]")
    history = registry.history(r.name)
    if history:
        versions = ", ".join(registry.history_version(p) for p in reversed(history))
        console.print(f"  rollback:    {versions} [dim](newest first)[/dim]")


#: ``> [!TIP] Title`` callouts in plug READMEs (the docs site's syntax).
_CALLOUT_RE = re.compile(
    r"^>\s*\[!(NOTE|INFO|TIP|IMPORTANT|WARNING|WARN|CAUTION)\]\s*(.*)$", re.M | re.I
)
#: A fenced-code opening line with extra info after the language.
_FENCE_INFO_RE = re.compile(r"^(\s*(?:`{3,}|~{3,})[\w+-]*)[ \t]+\S.*$", re.M)


def _terminal_markdown(markdown: str) -> str:
    """The README body with docs-site-only syntax made terminal-friendly.

    Callouts (``> [!TIP] Title``) become a bold ``Tip: Title`` quote line,
    and fenced-code info strings keep only the language (``dotenv
    filename=.env`` → ``dotenv``).
    """
    text = _CALLOUT_RE.sub(
        lambda m: (
            f"> **{m.group(1).capitalize()}"
            + (f": {m.group(2).strip()}**" if m.group(2).strip() else "**")
        ),
        markdown,
    )
    return _FENCE_INFO_RE.sub(r"\1", text)


def _print_docs(
    name: str,
    version: str,
    readme: dict | None,
    manifest: dict,
    *,
    installed,
    pinned: bool,
    docs_url: bool,
    missing: str | None,
) -> None:
    """One version's README, then its env / commands / containers tables."""
    from rich.markdown import Markdown
    from rich.rule import Rule
    from rich.table import Table

    from fincli.plugs import catalog

    console.print()
    title = f"{(readme or {}).get('title') or name} · {version}"
    if installed is not None and installed.version != version:
        title += f" (installed: {installed.version})"
    console.print(Rule(f"[bold]{title}[/bold]", style="cyan"))
    if readme is None:
        info(f"No docs: {missing or 'none published'}.")
    else:
        if readme["summary"]:
            console.print(f"[italic]{readme['summary']}[/italic]")
        if readme["markdown"].strip():
            console.print(Markdown(_terminal_markdown(readme["markdown"])))

    env = [v for v in manifest.get("env") or [] if isinstance(v, dict)]
    if env:
        table = Table(
            title="Environment variables", header_style="bold cyan", expand=False
        )
        table.add_column("Variable", style="bold")
        table.add_column("Required")
        table.add_column("Default")
        table.add_column("Meaning")
        for v in env:
            default = v.get("default")
            choices = v.get("choices")
            cell = "-" if default in (None, "") else str(default)
            if choices:
                cell += f" [dim]({' | '.join(map(str, choices))})[/dim]"
            table.add_row(
                str(v.get("name", "")),
                "yes" if v.get("required") else "no",
                cell,
                str(v.get("description", "")),
            )
        console.print(table)

    commands = [c for c in manifest.get("commands") or [] if isinstance(c, dict)]
    if commands:
        table = Table(title="Commands", header_style="bold cyan", expand=False)
        table.add_column("Command", style="bold")
        table.add_column("Aliases")
        table.add_column("Help")
        for c in commands:
            table.add_row(
                f"fin {c.get('name', '')}",
                ", ".join(map(str, c.get("aliases") or [])) or "-",
                str(c.get("help", "")),
            )
        console.print(table)

    for c in [c for c in manifest.get("containers") or [] if isinstance(c, dict)]:
        table = Table(
            title=f"Container {c.get('container_name') or c.get('service', '')}",
            header_style="bold cyan",
            show_header=False,
            expand=False,
        )
        table.add_column("Property", style="bold")
        table.add_column("Value")
        table.add_row("Image", str(c.get("image", "")))
        table.add_row("Ports", "\n".join(map(str, c.get("ports") or [])) or "-")
        table.add_row("Volumes", "\n".join(map(str, c.get("volumes") or [])) or "-")
        if c.get("workdir_mount"):
            table.add_row("Project mount", f"<project> → {c['workdir_mount']}")
        if c.get("web_port"):
            table.add_row("Web port", str(c["web_port"]))
        console.print(table)

    if installed is None:
        pin = f" --version={version}" if pinned else ""
        hint(f"Install with: fin plugs install {name}{pin}")
    if docs_url:
        hint(f"Docs: {catalog.docs_page_url(name, version)}")


def _search(registry: Registry, query: str | None) -> int:
    from rich.table import Table

    from fincli.plugs import catalog

    if not query:
        error("Usage: fin plugs search <query>", title="Invalid Argument")
        return EXIT_USER
    results = registry.search(query)
    if not results:
        info(f"No plugs matching '{query}' in the catalog.")
        return EXIT_OK
    table = Table(
        title=f"Catalog plugs matching '{query}'",
        header_style="bold cyan",
        expand=False,
    )
    table.add_column("Name", style="bold")
    table.add_column("Latest", style="magenta")
    table.add_column("Versions")
    table.add_column("Type")
    table.add_column("Description")
    table.add_column("Installed")
    type_colors = {"APP": "green", "ASSET": "cyan", "GLOBAL": "yellow"}
    for entry in results:
        plug_type = str(entry.get("type", "-"))
        color = type_colors.get(plug_type, "white")
        latest = catalog.latest_version(entry)
        installed = entry.get("installed_version")
        if not entry.get("installed"):
            installed_cell = "no"
        elif installed == latest:
            installed_cell = f"[green]{installed}[/green]"
        else:
            installed_cell = (
                f"[yellow]{installed}[/yellow] [dim](update available)[/dim]"
            )
        table.add_row(
            str(entry.get("name", "-")),
            latest,
            ", ".join(catalog.available_versions(entry)) or "-",
            f"[{color}]{plug_type}[/{color}]",
            str(entry.get("description", "") or "-"),
            installed_cell,
        )
    console.print(table)
    return EXIT_OK


def _install(registry: Registry, name: str | None, version: str | None) -> int:
    if not name:
        error(
            "Usage: fin plugs install <name|git-url> [--version=X]",
            title="Invalid Argument",
        )
        return EXIT_USER
    dest = registry.install(name, version=version)
    installed = registry.get(dest.stem).version
    success(f"Installed [bold]{dest.stem}[/bold] v{installed} into [bold]{dest}[/bold]")
    return EXIT_OK


def _update(registry: Registry, name: str | None, version: str | None) -> int:
    if name is None:
        if version is not None:
            error(
                "--version needs a plug name: fin plugs update <name> --version=X",
                title="Invalid Argument",
            )
            return EXIT_USER
        return _update_all(registry)
    _report_change(registry.update(name, version=version))
    return EXIT_OK


def _update_all(registry: Registry) -> int:
    from rich.table import Table

    results = registry.update_all()
    if not results:
        info("No plugs installed.")
        return EXIT_OK
    table = Table(title="Plug updates", header_style="bold cyan", expand=False)
    table.add_column("Plug", style="bold")
    table.add_column("From", style="magenta")
    table.add_column("To", style="magenta")
    table.add_column("Result")
    styles = {
        "updated": "green",
        "downgraded": "yellow",
        "unchanged": "dim",
        "skipped": "dim",
        "failed": "red",
    }
    for change in results:
        label = "up to date" if change.status == "unchanged" else change.status
        if change.detail:
            label = f"{label}: {change.detail}"
        style = styles.get(change.status, "white")
        table.add_row(
            change.name,
            change.old_version,
            change.new_version or "-",
            f"[{style}]{label}[/{style}]",
        )
    console.print(table)
    failed = [c for c in results if c.status == "failed"]
    return EXIT_USER if failed else EXIT_OK


def _rollback(registry: Registry, name: str | None, version: str | None) -> int:
    if not name:
        error(
            "Usage: fin plugs rollback <name> [--version=X]", title="Invalid Argument"
        )
        return EXIT_USER
    _report_change(registry.rollback(name, version=version))
    return EXIT_OK


def _report_change(change: PlugChange) -> None:
    """One line for a single-plug update/rollback outcome."""
    if change.status == "unchanged":
        info(f"[bold]{change.name}[/bold] is already at v{change.old_version}.")
        return
    verb = {
        "updated": "Updated",
        "downgraded": "Downgraded",
        "restored": "Rolled back",
    }.get(change.status, change.status.capitalize())
    success(
        f"{verb} [bold]{change.name}[/bold] "
        f"v{change.old_version} → v{change.new_version}"
    )
    if change.status in ("updated", "downgraded"):
        hint(f"Undo with: fin plugs rollback {change.name}")


def _uninstall(registry: Registry, name: str | None) -> int:
    if not name:
        error("Usage: fin plugs uninstall <name>", title="Invalid Argument")
        return EXIT_USER
    path = registry.uninstall(name)
    success(f"Uninstalled [bold]{name}[/bold] (removed {path})")
    return EXIT_OK
