"""The single Rich Console instance plus standard message helpers.

Per Fin's output standards, *all* terminal output flows through this module.
Nothing outside ``fincli/ui`` should call ``print()`` directly.

Message conventions:
    success → ``✓`` green      error   → ``✗`` red
    warning → ``⚠`` yellow     info    → ``ℹ`` cyan
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - typing only
    from rich.console import Console


class _LazyConsole:
    """Stands in for a Rich ``Console`` and builds it on first use.

    Importing Rich costs ~15-25 ms; deferring it means commands that print
    nothing through Rich (e.g. plug commands that only stream a container's
    output) never pay for it. Attribute reads and writes go to the real
    console. Code that hands the console to Rich itself (``Live(console=...)``)
    must pass :func:`real_console` so Rich receives a genuine ``Console``.
    """

    __slots__ = ("_kwargs", "_console")

    def __init__(self, **kwargs: Any) -> None:
        object.__setattr__(self, "_kwargs", kwargs)
        object.__setattr__(self, "_console", None)

    def real(self) -> "Console":
        """Return the underlying Rich ``Console``, creating it if needed."""
        if self._console is None:
            from rich.console import Console

            object.__setattr__(self, "_console", Console(**self._kwargs))
        return self._console

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self.real(), name, value)


#: The one shared console for normal output.
console: "Console" = _LazyConsole()  # type: ignore[assignment]
#: A dedicated stderr console for errors/warnings, so output can be piped.
err_console: "Console" = _LazyConsole(stderr=True)  # type: ignore[assignment]


def real_console() -> "Console":
    """Return the genuine Rich ``Console`` behind :data:`console`.

    Use it where Rich itself needs a real ``Console`` (e.g. ``Live(console=...)``).
    """
    return console.real()  # type: ignore[attr-defined]


def success(message: str) -> None:
    """Print a green success line."""
    console.print(f"[green]✓[/green] {message}")


def error(message: str, *, title: str = "Error") -> None:
    """Print a red error panel to stderr (never a raw traceback).

    *message* may contain Rich markup (e.g. ``[bold]name[/bold]``); it is
    parsed and rendered with a red base style.
    """
    from rich.panel import Panel
    from rich.text import Text

    body = Text.from_markup(message)
    body.stylize("red")
    console.print()
    err_console.print(
        Panel(
            body,
            title=f"[red]✗ {title}[/red]",
            border_style="red",
            expand=False,
        )
    )


def warning(message: str) -> None:
    """Print a yellow warning line to stderr."""
    err_console.print(f"[yellow]⚠[/yellow] {message}")


def info(message: str) -> None:
    """Print a cyan informational line."""
    console.print(f"[cyan]ℹ[/cyan] {message}")


def hint(message: str) -> None:
    """Print a dim helper hint."""
    console.print(f"[dim]{message}[/dim]")


def print(*args, **kwargs) -> None:  # noqa: A001 - intentional Rich passthrough
    """Thin passthrough to the shared console's ``print``."""
    console.print(*args, **kwargs)


def confirm(message: str, *, default: bool = False) -> bool:
    """Ask a yes/no question and return the answer.

    Uses Rich's prompt; in non-interactive contexts returns *default*.
    """
    from rich.prompt import Confirm

    try:
        return Confirm.ask(f"[yellow]?[/yellow] {message}", default=default)
    except (EOFError, KeyboardInterrupt):
        return default
