"""Fin-specific exceptions and a decorator that renders them cleanly.

Expected failures never surface as a raw Python traceback. Command functions
raise :class:`FinError` (or its subclasses); the :func:`handle_errors`
decorator catches those plus the common Docker SDK exceptions and renders a
friendly Rich panel, then exits with the right code. A genuinely unexpected
exception (a bug) still propagates as a traceback rather than being masked.
"""

from __future__ import annotations

import functools
import sys
from typing import Any, Callable

from fincli.app import EXIT_SYSTEM, EXIT_USER


class FinError(Exception):
    """A user-facing error. *exit_code* defaults to user-error (1)."""

    def __init__(
        self, message: str, *, exit_code: int = EXIT_USER, title: str = "Error"
    ):
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code
        self.title = title


class DockerUnavailable(FinError):
    """Raised when the Docker daemon cannot be reached."""

    def __init__(
        self, message: str = "Could not connect to Docker. Is Docker running?"
    ):
        super().__init__(message, exit_code=EXIT_SYSTEM, title="Docker Unavailable")


class NotFound(FinError):
    """Raised when a container, image, or plug cannot be found."""

    def __init__(self, message: str):
        super().__init__(message, exit_code=EXIT_USER, title="Not Found")


def handle_errors(func: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a command callable so all known errors render as Rich panels.

    Catches, in order: :class:`FinError`, Docker SDK ``NotFound`` /
    ``APIError`` / ``DockerException``, and ``KeyboardInterrupt`` — and only
    those. A genuinely unexpected exception (a bug) still propagates as a
    traceback rather than being masked.
    """

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        # Neither the docker SDK (~60-90 ms, pulls in requests/urllib3) nor
        # Rich is imported up front: commands that never touch Docker
        # (version, help, config, ...) must not pay for them.
        try:
            return func(*args, **kwargs)
        except FinError as exc:
            from fincli.ui.console import error

            error(exc.message, title=exc.title)
            raise SystemExit(exc.exit_code)
        except KeyboardInterrupt:
            from fincli.ui.console import error

            error("Interrupted.", title="Cancelled")
            raise SystemExit(EXIT_USER)
        except Exception as exc:
            _render_docker_error(exc)
            raise

    return wrapper


def _render_docker_error(exc: Exception) -> None:
    """Render *exc* and exit if it is a Docker SDK error; else return.

    A Docker SDK exception can only exist if the SDK was already imported, so
    look it up in ``sys.modules`` rather than importing it here.
    """
    derr = sys.modules.get("docker.errors")
    if derr is None or not isinstance(exc, derr.DockerException):
        return

    from fincli.ui.console import error

    if isinstance(exc, derr.NotFound):
        error(_clean_docker_message(exc), title="Not Found")
        raise SystemExit(EXIT_USER) from None
    if isinstance(exc, derr.APIError):
        error(_clean_docker_message(exc), title="Docker API Error")
        raise SystemExit(EXIT_SYSTEM) from None
    error(
        "Could not connect to Docker. Is Docker running?",
        title="Docker Unavailable",
    )
    raise SystemExit(EXIT_SYSTEM) from None


def _clean_docker_message(exc: Exception) -> str:
    """Extract a human-readable message from a Docker SDK exception."""
    explanation = getattr(exc, "explanation", None)
    if explanation:
        return str(explanation)
    return str(exc)
