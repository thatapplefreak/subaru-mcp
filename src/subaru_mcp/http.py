"""Streamable HTTP with GitHub sign-in, for the Claude apps and other agent platforms.

The server listens on loopback by default; a tunnel (Tailscale Funnel) carries
public HTTPS to it, directly or through a reverse proxy that serves it under a
path prefix. A container may bind every interface so Docker can publish the port
on the host's loopback, or a proxy on the same Docker network can reach it.
Nothing here starts or configures the tunnel or the proxy.

Access model: this server is an OAuth proxy in front of one GitHub OAuth app.
An MCP client is sent to GitHub to sign in, and gets a token from this server
only if the GitHub account is the single allowed one. That check runs again on
every request, so removing the account from the allowlist cuts access at once.
"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import fastmcp
from fastmcp import FastMCP
from fastmcp.server.auth import OAuthProxy
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.providers.github import GitHubTokenVerifier
from pydantic import AnyHttpUrl

from subaru_mcp import errors
from subaru_mcp.config import Settings
from subaru_mcp.errors import CarError
from subaru_mcp.private_files import ensure_private_dir, read_private_file, write_private_file
from subaru_mcp.redact import register_secret
from subaru_mcp.secret_sources import op_read, resolve_secrets

_LOGGER = logging.getLogger(__name__)

MCP_PATH = "/mcp"
GITHUB_AUTHORIZE = "https://github.com/login/oauth/authorize"
GITHUB_TOKEN = "https://github.com/login/oauth/access_token"  # noqa: S105 (a URL)
ENV_GITHUB_CLIENT_ID = "SUBARU_MCP_GITHUB_CLIENT_ID"
ENV_GITHUB_CLIENT_SECRET = "SUBARU_MCP_GITHUB_CLIENT_SECRET"  # noqa: S105 (variable name)
OAUTH_KEYS = (ENV_GITHUB_CLIENT_ID, ENV_GITHUB_CLIENT_SECRET)
# Sign-in only needs to learn who the user is.
GITHUB_SCOPES = ["read:user"]

# Where a signed-in client may be sent back to. Anything else is refused, so a
# crafted sign-in link cannot deliver a token to someone else's server. Every entry
# is on by default; SUBARU_MCP_EXTRA_REDIRECT_URIS adds to the list and nothing removes
# from it. Scheme and host are always exact. A `*` stands for a port on loopback, or for
# the id that a platform puts in the path of one connector's callback; the sign-in
# library lets it cross `/` too, so keep each one after a fixed prefix.
# Dates are when the source was read. Only Claude and Grok Bot have been run against
# this server. The rest come from documentation or operator reports and are untested.
DEFAULT_REDIRECT_URIS = [
    # Claude: claude.com/docs/connectors/building/authentication (2026-12-20).
    "https://claude.ai/api/mcp/auth_callback",  # web, desktop, mobile, Cowork
    "https://claude.com/api/mcp/auth_callback",  # announced future home; no longer on that page
    "http://localhost:*/callback",  # Claude Code, loopback on any port
    "http://127.0.0.1:*/callback",  # (also covers the Grok Build desktop app, port 8787)
    # Grok custom connectors on grok.com. xAI publishes nothing; this is the address
    # operators saw Grok send (github.com/dinglebear-ai/unraid issue 390, and two
    # other servers' reports, read 2026-12-20). Exact, with the final slash.
    "https://grok.com/connectors-oauth-exchange-code/",
    # Grok Bot and Cursor: docs.grok.com/build/agents-window/mcp (2026-12-20) gives the
    # first for the web. Cursor forum threads from September and October 2026 report
    # Grok Bot registering these two and http://localhost:8787/callback (covered by
    # the Claude loopback entry) in one request: forum.cursor.com/t/171877 and
    # forum.cursor.com/t/171867 (read 2026-12-20). The second is the older desktop
    # callback.
    "https://www.cursor.com/agents/mcp/oauth/callback",
    "cursor://anysphere.cursor-mcp/oauth/callback",
    # ChatGPT: developers.openai.com/apps-sdk/build/auth (2026-12-20). The first is the
    # shared callback; the second is one for a single connector, which ends in an id
    # that ChatGPT assigns. OpenAI does not describe the id.
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com/connector/oauth/*",
    # Gemini app. It registers all six of these in one request, and a request with any
    # address that is not on this list is refused, so none can be left out. The hosts and
    # paths are in Google's guide (developers.google.com/connected-apps/mcp/oauth); the
    # prefix is from operator reports only (github.com/BerriAI/litellm issue 46640 and
    # github.com/maximhq/bifrost issue 10624 list the six, read 2026-12-20).
    # Keep the prefix: this is Google's relay for every developer's project, and it hands
    # the code to whoever owns the id. A Google Cloud project ID cannot contain an
    # underscore (docs.cloud.google.com/resource-manager/docs/creating-managing-projects),
    # so no project's id can start with this.
    "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-*",
    "https://oauth-redirect.googleusercontent.com/a/user_bound_custom-mcp-*",
    "https://oauth-redirect-sandbox.googleusercontent.com/r/user_bound_custom-mcp-*",
    "https://oauth-redirect-sandbox.googleusercontent.com/a/user_bound_custom-mcp-*",
    "https://oauth-redirect-test.googleusercontent.com/r/user_bound_custom-mcp-*",
    "https://oauth-redirect-test.googleusercontent.com/a/user_bound_custom-mcp-*",
    # Gemini CLI: geminicli.com/docs/tools/mcp-server and its source (2026-12-20); the
    # source builds localhost only.
    "http://localhost:*/oauth/callback",
    # Muse (Meta). Meta publishes no address. This is the one that at least five
    # servers' issue threads report Muse sends (read 2026-12-20). Not muse.ai: that
    # name belongs to another company and only two reports use it.
    "https://agent.meta.ai/api/hatch/oauth/callback",
]


@dataclass(frozen=True)
class OAuthSecrets:
    """The GitHub OAuth app this server signs users in with."""

    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)

    def __repr__(self) -> str:
        return "OAuthSecrets(***)"


def load_oauth_secrets(
    settings: Settings,
    env: Mapping[str, str] | None = None,
    op_reader: Callable[[str, str | None], str] = op_read,
) -> OAuthSecrets:
    resolved = resolve_secrets(settings, OAUTH_KEYS, OAUTH_KEYS, env, op_reader)
    register_secret(resolved[ENV_GITHUB_CLIENT_SECRET])
    return OAuthSecrets(resolved[ENV_GITHUB_CLIENT_ID], resolved[ENV_GITHUB_CLIENT_SECRET])


def load_or_create_signing_key(settings: Settings) -> str:
    """Key that signs the tokens this server issues and encrypts its OAuth state.

    It only matters on this machine, so it is generated here on first use rather
    than kept in 1Password. Deleting it signs every client out.
    """
    path = settings.signing_key_path
    text = read_private_file(path, "Signing key file")
    if text is not None:
        key = text.strip()
        if len(key) < 32:
            raise CarError(errors.AUTH_NOT_CONFIGURED, f"Signing key file {path} is corrupt.")
    else:
        key = secrets.token_urlsafe(48)
        write_private_file(path, key + "\n")
    register_secret(key)
    return key


def _extra_redirect_problem(uri: str) -> str | None:
    """Why an operator-supplied callback is unacceptable, or None if it is fine."""
    parts = urlsplit(uri)
    if "*" in uri:
        return "wildcards are not allowed"
    if not parts.scheme or not (parts.netloc or parts.path):
        return "it is not a full URL"
    if parts.scheme in ("javascript", "data", "file", "vbscript"):
        return "that scheme can never be a callback"
    if parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1"):
        return "plain http is only allowed for localhost"
    if parts.username or parts.password:
        return "it must not contain credentials"
    return None


def allowed_redirect_uris(settings: Settings) -> list[str]:
    allowed = list(DEFAULT_REDIRECT_URIS)
    allowed += [uri for uri in settings.extra_redirect_uris if uri not in allowed]
    return allowed


class AllowlistedGitHubVerifier(GitHubTokenVerifier):
    """Accept a GitHub token only from one account, matched by ID and login.

    The numeric ID is what identifies the account; a login can be renamed and
    later claimed by someone else. Requiring both fails closed if either changes.
    """

    def __init__(self, *, login: str, user_id: int, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._login = login.casefold()
        self._user_id = str(user_id)

    async def verify_token(self, token: str) -> AccessToken | None:
        verified = await super().verify_token(token)
        if verified is None:
            return None
        claims = verified.claims or {}
        login = str(claims.get("login") or "").casefold()
        if str(claims.get("sub")) != self._user_id or login != self._login:
            _LOGGER.warning("Refused a GitHub sign-in from an account that is not allowed")
            return None
        return verified


# A path on the base URL is a prefix a reverse proxy strips before forwarding, so that
# several servers can share one host name on port 443: plain segments only.
_PREFIX = re.compile(r"(/[A-Za-z0-9][A-Za-z0-9_-]*)+")
# Plain DNS names and IPv4 addresses only. The sign-in library rewrites anything else (a
# name outside ASCII, a number it reads as an address), and the rewritten name would never
# match the host a request names.
_LABEL = r"[a-z0-9]([a-z0-9-]*[a-z0-9])?"
_HOST = re.compile(rf"{_LABEL}(\.{_LABEL})*")
# The server's own addresses. As a prefix, one of them would take the same address away
# from another server sharing the host name.
_OWN_ROUTES = frozenset({"mcp", "authorize", "token", "register", "revoke", "consent", "auth"})


def _public_parts(base_url: str | None) -> tuple[str, str] | None:
    """The public host and the path prefix, or None for an address this server refuses.

    The host is lower case and carries its port unless that is 443, which is how the
    sign-in library writes it into every address it hands to a client.
    """
    if not base_url or "?" in base_url or "#" in base_url:
        return None
    try:
        parts = urlsplit(base_url)
        port = parts.port
        written = AnyHttpUrl(base_url).host  # the host as the sign-in library writes it
    except ValueError:  # a port that is not a number, an unclosed bracket, a host it refuses
        return None
    host = parts.hostname or ""
    if (
        parts.scheme != "https"
        or not _HOST.fullmatch(host)
        or written != host  # "1.2.3" becomes 1.2.0.3, "2130706433" becomes 127.0.0.1
        or parts.username is not None
        or parts.password is not None
        or parts.netloc.endswith(":")
        or (parts.path and not _PREFIX.fullmatch(parts.path))
    ):
        return None
    return (host if port in (None, 443) else f"{host}:{port}"), parts.path


def public_host(settings: Settings) -> str:
    parts = _public_parts(settings.base_url)
    return parts[0] if parts else ""


def public_origin(settings: Settings) -> str:
    """Scheme and host of the public address: what a browser sends as ``Origin``."""
    return f"https://{public_host(settings)}"


def base_url_problem(base_url: str | None) -> str | None:
    """Why the public address is unacceptable, or None if it is fine."""
    if not base_url:
        return "SUBARU_MCP_BASE_URL is not set (the public https URL)"
    parts = _public_parts(base_url)
    if parts is None:
        return (
            "SUBARU_MCP_BASE_URL must look like https://host, https://host:port or "
            "https://host/prefix"
        )
    segments = parts[1].lower().split("/")[1:]
    if segments and segments[-1] == MCP_PATH.strip("/"):
        return (
            f"SUBARU_MCP_BASE_URL must not end in {MCP_PATH}: it is the address clients "
            f"use without its final {MCP_PATH}"
        )
    if segments and segments[0] in _OWN_ROUTES:
        return (
            f"SUBARU_MCP_BASE_URL must not use /{segments[0]} as its prefix: that is one "
            "of the server's own addresses"
        )
    return None


def validate_http_settings(settings: Settings) -> None:
    """Refuse to serve HTTP unless everything that protects it is configured."""
    problems = []
    if problem := base_url_problem(settings.base_url):
        problems.append(problem)
    if not settings.github_login:
        problems.append("SUBARU_MCP_GITHUB_LOGIN is not set")
    if not settings.github_user_id:
        problems.append("SUBARU_MCP_GITHUB_USER_ID is not set (the account's numeric ID)")
    for uri in settings.extra_redirect_uris:
        if reason := _extra_redirect_problem(uri):
            problems.append(f"SUBARU_MCP_EXTRA_REDIRECT_URIS entry {uri!r} is refused: {reason}")
    if problems:
        raise CarError(
            errors.AUTH_NOT_CONFIGURED,
            "HTTP mode is refused because it would not be protected: " + "; ".join(problems) + ".",
        )


def build_auth(settings: Settings, oauth: OAuthSecrets, signing_key: str) -> OAuthProxy:
    validate_http_settings(settings)
    # Keep the proxy's encrypted state (client registrations, upstream tokens)
    # under this app's private state directory instead of FastMCP's default.
    ensure_private_dir(settings.oauth_state_dir)
    fastmcp.settings.home = settings.oauth_state_dir

    return OAuthProxy(
        upstream_authorization_endpoint=GITHUB_AUTHORIZE,
        upstream_token_endpoint=GITHUB_TOKEN,
        upstream_client_id=oauth.client_id,
        upstream_client_secret=oauth.client_secret,
        token_verifier=AllowlistedGitHubVerifier(
            login=settings.github_login or "",
            user_id=settings.github_user_id or 0,
            required_scopes=GITHUB_SCOPES,
            cache_ttl_seconds=300,  # otherwise every MCP request costs two GitHub API calls
        ),
        base_url=settings.base_url,
        issuer_url=settings.base_url,
        allowed_client_redirect_uris=allowed_redirect_uris(settings),
        jwt_signing_key=signing_key,
        require_authorization_consent=True,
    )


def load_auth(settings: Settings) -> OAuthProxy:
    """Read the OAuth secrets and build the provider. Raises if anything is missing."""
    validate_http_settings(settings)
    return build_auth(settings, load_oauth_secrets(settings), load_or_create_signing_key(settings))


def host_rules(settings: Settings) -> dict[str, Any]:
    """Only answer requests addressed to the public name or to loopback itself."""
    return {
        "host_origin_protection": True,
        "allowed_hosts": [
            public_host(settings),
            f"127.0.0.1:{settings.http_port}",
            f"localhost:{settings.http_port}",
        ],
        "allowed_origins": [public_origin(settings)],
    }


def http_app(server: FastMCP, settings: Settings) -> Any:
    """The ASGI app, as served. Used by tests to exercise it without a socket."""
    return server.http_app(path=MCP_PATH, **host_rules(settings))


def run_http(server: FastMCP, settings: Settings) -> None:
    if server.auth is None:
        # Belt and braces: main() never gets here without auth, and must not.
        raise CarError(errors.AUTH_NOT_CONFIGURED, "Refusing to serve HTTP without auth.")
    _LOGGER.info(
        "Serving MCP on http://%s:%d%s for %s",
        settings.http_bind,
        settings.http_port,
        MCP_PATH,
        settings.base_url,
    )
    _LOGGER.info(
        "Sign-in may return to %d built-in callbacks (Claude, Grok, Grok Bot and Cursor, "
        "ChatGPT, Gemini, Muse)%s",
        len(DEFAULT_REDIRECT_URIS),
        f", plus {len(settings.extra_redirect_uris)} extra" if settings.extra_redirect_uris else "",
    )
    server.run(
        transport="http",
        host=settings.http_bind,
        port=settings.http_port,
        path=MCP_PATH,
        show_banner=False,
        **host_rules(settings),
    )
