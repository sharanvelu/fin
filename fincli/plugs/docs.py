"""Plug READMEs on disk, and the facts ``fin plugs info`` reads from a plug.

A plug's docs are its ``README.md``: frontmatter ``title`` + ``summary``, then
Markdown prose. Installed plugs keep it in their own folder, the same shape as
the fin-plugs repo::

    PLUGS_DIR/<name>/<name>.py
    PLUGS_DIR/<name>/README.md     the installed version's README

The registry publishes the README with every version, immutable, and Fin
always writes the two together (install, update, rollback), so the README in
the folder is the installed version's and ``fin plugs info`` reads it without
the network. A replaced README is archived next to the replaced plug file
(``PLUG_HISTORY_DIR/<name>/<n>-<version>.md``, see
:mod:`fincli.plugs.registry`), so an offline rollback restores it too.

A plug linked in for development (fin-plugs' ``scripts/dev_link.py``) is never
written to: its README is the checkout's, read live.

The env / commands / containers tables of an installed plug are not stored:
:func:`describe` builds them from the plug itself, in the registry manifest's
shape, so they always match the code that runs.
"""

from __future__ import annotations

import re
from pathlib import Path

_FRONTMATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", re.DOTALL)
_KEY_RE = re.compile(r"^([A-Za-z][\w-]*)\s*:\s*(.*)$")

#: Stand-in project directory for :func:`describe`, shown as ``<project>``.
_PROJECT_DIR = Path("/__fin_project__")


# --------------------------------------------------------------------------- #
# README text
# --------------------------------------------------------------------------- #
def parse_readme(text: str, *, default_title: str = "") -> dict:
    """``{title, summary, markdown}`` of a README (the body without frontmatter).

    Mirrors the registry's frontmatter parser: ``key: value`` lines, matching
    outer quotes stripped. A README without frontmatter is all body.
    """
    data: dict[str, str] = {}
    body = text
    match = _FRONTMATTER_RE.match(text)
    if match:
        body = text[match.end() :]
        for line in match.group(1).splitlines():
            kv = _KEY_RE.match(line)
            if not kv:
                continue
            value = kv.group(2).strip()
            if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
                value = value[1:-1]
            data[kv.group(1)] = value
    return {
        "title": data.get("title") or default_title,
        "summary": data.get("summary", ""),
        "markdown": body,
    }


def render_readme(title: str, summary: str, markdown: str) -> str:
    """A README with frontmatter, from the registry's ``/docs`` fields."""

    def scalar(value: str) -> str:
        value = " ".join(value.split())
        return f'"{value}"' if value[:1] in "\"'" else value

    body = markdown if markdown.endswith("\n") or not markdown else markdown + "\n"
    return f"---\ntitle: {scalar(title)}\nsummary: {scalar(summary)}\n---\n{body}"


# --------------------------------------------------------------------------- #
# the README beside a plug file
# --------------------------------------------------------------------------- #
def readme_path(plug_path: Path) -> Path:
    """Where the README of the plug at *plug_path* lives."""
    return plug_path.parent / "README.md"


def is_dev_link(plug_path: Path) -> bool:
    """Whether the plug file, or its folder, is a symlink into a checkout."""
    return plug_path.is_symlink() or plug_path.parent.is_symlink()


def local(name: str, plug_path: Path) -> dict | None:
    """``{title, summary, markdown}`` of the README beside *plug_path*, or None.

    A plug file linked on its own reads the README beside its target.
    """
    candidates = [readme_path(plug_path)]
    if plug_path.is_symlink():
        candidates.append(readme_path(plug_path.resolve()))
    for readme in candidates:
        try:
            text = readme.read_text(encoding="utf-8")
        except OSError:
            continue
        return parse_readme(text, default_title=name)
    return None


def save(plug_path: Path, readme: str) -> None:
    """Write *readme* beside the plug at *plug_path* (replacing any)."""
    readme_path(plug_path).write_text(readme, encoding="utf-8")


def clear(plug_path: Path) -> None:
    """Remove the README beside the plug at *plug_path*, if any."""
    readme_path(plug_path).unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
# facts from the plug itself (the registry manifest's shape, schema 1)
# --------------------------------------------------------------------------- #
def _portable(path: str) -> str:
    home, project = str(Path.home()), str(_PROJECT_DIR)
    if path == project or path.startswith(project + "/"):
        return "<project>" + path[len(project) :]
    if path == home or path.startswith(home + "/"):
        return "~" + path[len(home) :]
    return path


def _example_env(spec) -> dict[str, str]:
    """Values an APP's primary container is described with."""
    values: dict[str, str] = {}
    for var in spec.variables:
        if var.default is not None:
            values[var.name] = str(var.default)
        elif var.choices:
            values[var.name] = str(var.choices[0])
        elif var.required:
            values[var.name] = f"<{var.name}>"
    return values


def _container(spec) -> dict:
    ports = []
    for port in spec.ports:
        target = f"{port.container}/{port.protocol}"
        ports.append(target if port.host is None else f"{port.host}:{target}")
    return {
        "service": spec.service,
        "container_name": spec.container_name or f"<project>-{spec.name_suffix}",
        "image": spec.image,
        "ports": ports,
        "volumes": [
            f"{_portable(v.host)}:{_portable(v.container)}:{v.mode}"
            for v in spec.volumes
        ],
        "web_port": spec.web_port,
        "workdir_mount": spec.workdir_mount,
    }


def describe(plug) -> dict:
    """The env vars, commands and containers of a loaded *plug*.

    Same shape as the manifest fin-plugs publishes. ASSET containers come
    from ``asset_specs`` (they ignore project values); an APP's primary
    container is described with an example env (each variable's default,
    else its first choice, else ``<NAME>`` for required ones). A plug that
    fails while being described simply contributes nothing for that part.
    """
    from fincli.core.env import ProjectEnv
    from fincli.plugs.base import PlugType

    try:
        env_spec = plug.env_spec()
        variables = list(env_spec.variables)
    except Exception:  # noqa: BLE001 - a broken plug must not break `info`
        env_spec, variables = None, []
    try:
        commands = [
            {"name": name, "help": cmd.help or "", "aliases": list(cmd.aliases)}
            for name, cmd in plug.commands().items()
        ]
    except Exception:  # noqa: BLE001
        commands = []
    try:
        if plug.plug_type == PlugType.ASSET:
            specs = plug.asset_specs(ProjectEnv(cwd=_PROJECT_DIR, values={}))
        elif env_spec is not None:
            env = ProjectEnv(cwd=_PROJECT_DIR, values=_example_env(env_spec))
            primary = plug.primary_spec(env)
            specs = [primary] if primary is not None else []
        else:
            specs = []
        containers = [_container(spec) for spec in specs]
    except Exception:  # noqa: BLE001 - an example env may not satisfy a plug
        containers = []
    return {
        "env": [
            {
                "name": var.name,
                "required": bool(var.required),
                "default": None if var.default is None else str(var.default),
                "choices": None
                if var.choices is None
                else [str(c) for c in var.choices],
                "type": getattr(var.value_type, "__name__", "str"),
                "description": var.description or "",
            }
            for var in variables
        ],
        "commands": commands,
        "containers": containers,
    }
