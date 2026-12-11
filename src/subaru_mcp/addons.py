"""Optional add-ons: extra tools from separately installed packages.

The core server knows nothing about any add-on. An add-on is a package that
publishes a ``register(context)`` function under the ``subaru_mcp.addons``
entry-point group. Installing it is not enough: it is loaded only when its name
is listed in ``SUBARU_MCP_ADDONS`` (comma-separated). A listed add-on that is
not installed stops the server from starting, so a missing safety tool is never
silently absent.

Add-on tools are registered on the same server, so they share its endpoint, its
sign-in and its error handling (``[CODE] message``, no exception text).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from typing import TYPE_CHECKING, Any

from mcp.types import ToolAnnotations

from subaru_mcp import errors
from subaru_mcp.config import Settings, load_secrets
from subaru_mcp.errors import CarError

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from subaru_mcp.car import Car
    from subaru_mcp.controls import Controls

_LOGGER = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "subaru_mcp.addons"

type Register = Callable[[AddonContext], None]


@dataclass
class AddonContext:
    """What an add-on's ``register`` gets. Everything else in the core is private."""

    mcp: FastMCP
    settings: Settings
    car: Car
    controls: Controls | None  # None unless SUBARU_ENABLE_CONTROLS=true
    guarded: Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]
    read_only: ToolAnnotations
    destructive: ToolAnnotations
    _closers: list[Callable[[], Awaitable[None]]] = field(default_factory=list)

    def load_secrets(
        self, keys: tuple[str, ...], required: tuple[str, ...], env: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        """Read secrets the same way the core does: environment, then the private
        env file, with ``op://`` references resolved. Values are scrubbed from logs."""
        return load_secrets(self.settings, keys, required, env)

    def add_instructions(self, text: str) -> None:
        """Append guidance to what the server tells clients about its tools."""
        self.mcp.instructions = (self.mcp.instructions or "") + text

    def on_shutdown(self, closer: Callable[[], Awaitable[None]]) -> None:
        """Run *closer* when the server stops."""
        self._closers.append(closer)


def load_addons(names: tuple[str, ...]) -> list[tuple[str, Register]]:
    """Resolve each enabled add-on name to its ``register`` function."""
    if not names:
        return []
    available = {ep.name: ep for ep in entry_points(group=ENTRY_POINT_GROUP)}
    missing = [name for name in names if name not in available]
    if missing:
        raise CarError(
            errors.AUTH_NOT_CONFIGURED,
            f"SUBARU_MCP_ADDONS lists {', '.join(missing)}, which is not installed. "
            "Install it (uv sync --all-packages) or remove it from SUBARU_MCP_ADDONS.",
        )
    return [(name, available[name].load()) for name in names]
