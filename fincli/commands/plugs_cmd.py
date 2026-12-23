"""Plug management commands: ``fin plugs list|info|search|install|update|rollback|uninstall``."""

from __future__ import annotations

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
        ("info <name>", "Show detailed info for an installed plug."),
        ("search <query>", "Search the remote plug catalog (with available versions)."),
        (
            "install <name|git-url>",
            "Install a plug from the catalog (latest, or --version) or a git repo.",
        ),
        (
            "update [name]",
            "Update a plug to the latest (or --version); no name updates all.",
        ),
        (
            "rollback <name>",
            "Restore the plug's previous version (or install --version).",
        ),
        ("uninstall <name>", "Remove an installed plug."),
    ),
    options=(("--version=X", "With install/update/rollback: use registry version X."),),
    examples=(
        "fin plugs list",
        "fin plugs search postgres",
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
            return _info(registry, target)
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
_VERSIONED = ("install", "update", "rollback")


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


def _info(registry: Registry, name: str | None) -> int:
    if not name:
        error("Usage: fin plugs info <name>", title="Invalid Argument")
        return EXIT_USER
    r = registry.get(name)
    info(f"[bold]{r.name}[/bold] v{r.version}")
    console.print(f"  type:        {r.plug_type}")
    console.print(f"  description: {r.description or '-'}")
    console.print(f"  commands:    {r.commands or '-'}")
    console.print(f"  path:        [dim]{r.path}[/dim]")
    history = registry.history(r.name)
    if history:
        versions = ", ".join(registry.history_version(p) for p in reversed(history))
        console.print(f"  rollback:    {versions} [dim](newest first)[/dim]")
    return EXIT_OK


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
