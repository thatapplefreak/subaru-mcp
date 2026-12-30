"""HTTP mode and GitHub sign-in, exercised in-process. No socket is opened."""

import base64
import dataclasses
import hashlib
import re
import stat
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.providers.github import GitHubTokenVerifier
from fastmcp.server.auth.redirect_validation import validate_redirect_uri

from subaru_mcp import errors, http
from subaru_mcp.config import CONTAINER_HTTP_HOST, HTTP_HOST, Settings
from subaru_mcp.errors import CarError
from subaru_mcp.http import OAuthSecrets, load_oauth_secrets, load_or_create_signing_key
from subaru_mcp.redact import redact
from subaru_mcp.server import build_server, main

BASE_URL = "https://car.example.ts.net"
ALLOWED_LOGIN = "octo-owner"
ALLOWED_ID = 4242
FAKE_CLIENT_SECRET = "gh-oauth-secret-not-real"


@pytest.fixture
def http_settings(tmp_path) -> Settings:
    return Settings(
        config_dir=tmp_path / "config",
        state_dir=tmp_path / "state",
        base_url=BASE_URL,
        github_login=ALLOWED_LOGIN,
        github_user_id=ALLOWED_ID,
    )


@pytest.fixture
def app(car, http_settings):
    auth = http.build_auth(http_settings, OAuthSecrets("Ov23liFAKE", FAKE_CLIENT_SECRET), "k" * 64)
    return http.http_app(build_server(car, None, auth), http_settings)


@asynccontextmanager
async def serving(app, base_url=BASE_URL):
    """A client talking to the ASGI app directly. Opened inside the test's own task,
    because the app's lifespan cannot be entered and left from different tasks."""
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url=base_url) as client:
            yield client


# --- the allowlist ---------------------------------------------------------------------


def github_identity(login: str, user_id: int) -> AccessToken:
    return AccessToken(
        token="gho_upstream",
        client_id=str(user_id),
        scopes=["read:user"],
        claims={"sub": str(user_id), "login": login},
    )


@pytest.mark.parametrize(
    ("login", "user_id", "allowed"),
    [
        (ALLOWED_LOGIN, ALLOWED_ID, True),
        (ALLOWED_LOGIN.upper(), ALLOWED_ID, True),  # GitHub logins are case-insensitive
        ("someone-else", 999, False),
        (ALLOWED_LOGIN, 999, False),  # the login was renamed away and claimed by another account
        ("renamed-owner", ALLOWED_ID, False),  # fail closed until the config is updated
        ("", ALLOWED_ID, False),
    ],
)
async def test_only_the_one_github_account_is_accepted(monkeypatch, login, user_id, allowed):
    async def upstream(self, token):
        return github_identity(login, user_id)

    monkeypatch.setattr(GitHubTokenVerifier, "verify_token", upstream)
    verifier = http.AllowlistedGitHubVerifier(login=ALLOWED_LOGIN, user_id=ALLOWED_ID)
    result = await verifier.verify_token("gho_upstream")
    assert (result is not None) is allowed


async def test_a_token_github_rejects_stays_rejected(monkeypatch):
    async def upstream(self, token):
        return None

    monkeypatch.setattr(GitHubTokenVerifier, "verify_token", upstream)
    verifier = http.AllowlistedGitHubVerifier(login=ALLOWED_LOGIN, user_id=ALLOWED_ID)
    assert await verifier.verify_token("garbage") is None


# --- refusing to run unprotected -----------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"base_url": None}, "SUBARU_MCP_BASE_URL is not set"),
        ({"base_url": "http://car.example.ts.net"}, "must look like https://host"),
        # The address clients are given is not the base URL: the server adds /mcp itself.
        ({"base_url": "https://car.example.ts.net/mcp"}, "must not end in /mcp"),
        ({"base_url": "https://car.example.ts.net:8443/mcp"}, "must not end in /mcp"),
        ({"base_url": "https://car.example.ts.net/car/mcp"}, "must not end in /mcp"),
        ({"base_url": "https://car.example.ts.net/car?x=1"}, "must look like https://host"),
        ({"base_url": "https://car.example.ts.net/car#top"}, "must look like https://host"),
        ({"base_url": "https://car.example.ts.net//car"}, "must look like https://host"),
        ({"base_url": "https://car.example.ts.net/a/../b"}, "must look like https://host"),
        ({"base_url": "https://car.example.ts.net/.well-known"}, "must look like https://host"),
        ({"base_url": "https://owner:pw@car.example.ts.net"}, "must look like https://host"),
        ({"base_url": "https://car.example.ts.net:abc"}, "must look like https://host"),
        ({"base_url": "https://car.example.ts.net:99999"}, "must look like https://host"),
        ({"base_url": "https://car.example.ts.net:/car"}, "must look like https://host"),
        ({"base_url": "https://c ar.example.ts.net/car"}, "must look like https://host"),
        ({"base_url": "https://c\u00e4r.example.ts.net"}, "must look like https://host"),
        ({"base_url": "https://[::1"}, "must look like https://host"),
        ({"base_url": "https://[::1]:8443"}, "must look like https://host"),
        ({"base_url": "https://car.example.ts.net/MCP"}, "must not end in /mcp"),
        ({"base_url": "https://car.example.ts.net/car/Mcp"}, "must not end in /mcp"),
        # A prefix that is one of the server's own addresses would take that address
        # away from another server on the same host name.
        ({"base_url": "https://car.example.ts.net/auth"}, "must not use /auth"),
        ({"base_url": "https://car.example.ts.net/Token/car"}, "must not use /token"),
        ({"base_url": "https://car.example.ts.net/consent"}, "must not use /consent"),
        ({"base_url": "https://car.example.ts.net/mcp/car"}, "must not use /mcp"),
        ({"base_url": "https://car.example.ts.net/authorize"}, "must not use /authorize"),
        ({"base_url": "https://car.example.ts.net/register"}, "must not use /register"),
        ({"base_url": "https://car.example.ts.net/revoke"}, "must not use /revoke"),
        # Hosts the sign-in library refuses, or rewrites into a different address.
        ({"base_url": "https://car.example.5"}, "must look like https://host"),
        ({"base_url": "https://1.2.3.256"}, "must look like https://host"),
        ({"base_url": "https://xn--a.example"}, "must look like https://host"),
        ({"base_url": "https://2130706433"}, "must look like https://host"),
        ({"base_url": "https://1.2.3"}, "must look like https://host"),
        ({"base_url": "https://1.2.3.04"}, "must look like https://host"),
        ({"github_login": None}, "SUBARU_MCP_GITHUB_LOGIN"),
        ({"github_user_id": None}, "SUBARU_MCP_GITHUB_USER_ID"),
    ],
)
def test_http_mode_is_refused_when_not_fully_configured(tmp_path, overrides, expected):
    values = {
        "config_dir": tmp_path / "c",
        "state_dir": tmp_path / "s",
        "base_url": BASE_URL,
        "github_login": ALLOWED_LOGIN,
        "github_user_id": ALLOWED_ID,
    } | overrides
    with pytest.raises(CarError) as raised:
        http.validate_http_settings(Settings(**values))
    assert raised.value.code == errors.AUTH_NOT_CONFIGURED
    assert expected in raised.value.message


def test_run_http_refuses_a_server_without_auth(car, http_settings):
    with pytest.raises(CarError) as raised:
        http.run_http(build_server(car), http_settings)
    assert "without auth" in raised.value.message


def test_main_exits_instead_of_serving_http_unprotected(monkeypatch, tmp_path):
    for name in ("SUBARU_MCP_BASE_URL", "SUBARU_MCP_GITHUB_LOGIN", "SUBARU_MCP_GITHUB_USER_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "c"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "s"))
    monkeypatch.setattr(http, "run_http", lambda *a, **k: pytest.fail("must not serve"))
    with pytest.raises(SystemExit) as raised:
        main(["--transport", "http"])
    assert raised.value.code == 2


def test_missing_oauth_secrets_are_a_clean_error(http_settings):
    with pytest.raises(CarError) as raised:
        load_oauth_secrets(http_settings, {}, lambda ref, token=None: pytest.fail("no op"))
    assert "SUBARU_MCP_GITHUB_CLIENT_ID" in raised.value.message


def test_oauth_secrets_resolve_like_the_others_and_are_scrubbed(http_settings):
    env = {
        "SUBARU_MCP_GITHUB_CLIENT_ID": "Ov23liFAKE",
        "SUBARU_MCP_GITHUB_CLIENT_SECRET": "op://automation/subaru-mcp/client secret",
    }
    secrets = load_oauth_secrets(http_settings, env, lambda ref, token=None: FAKE_CLIENT_SECRET)
    assert secrets.client_secret == FAKE_CLIENT_SECRET
    assert repr(secrets) == "OAuthSecrets(***)"
    assert FAKE_CLIENT_SECRET not in redact(f"exchange failed with {FAKE_CLIENT_SECRET}")


def test_the_listen_address_defaults_to_loopback():
    assert HTTP_HOST == "127.0.0.1"
    settings = Settings.from_env({"SUBARU_MCP_HOST": "0.0.0.0", "HOST": "0.0.0.0"})  # noqa: S104
    assert settings.http_bind == HTTP_HOST
    assert settings.http_port == 8765


def test_a_container_may_bind_every_interface():
    settings = Settings.from_env({"SUBARU_MCP_BIND": CONTAINER_HTTP_HOST})
    assert settings.http_bind == CONTAINER_HTTP_HOST


def test_any_other_bind_address_is_refused():
    with pytest.raises(CarError) as raised:
        Settings.from_env({"SUBARU_MCP_BIND": "192.0.2.7"})
    assert "SUBARU_MCP_BIND" in raised.value.message


def test_signing_key_is_created_once_private_and_reused(http_settings):
    first = load_or_create_signing_key(http_settings)
    assert len(first) >= 48
    assert stat.S_IMODE(http_settings.signing_key_path.stat().st_mode) == 0o600
    assert load_or_create_signing_key(http_settings) == first
    http_settings.signing_key_path.chmod(0o644)
    with pytest.raises(CarError):
        load_or_create_signing_key(http_settings)


def test_oauth_state_lives_in_the_private_state_dir(app, http_settings):
    assert stat.S_IMODE(http_settings.oauth_state_dir.stat().st_mode) == 0o700
    assert any(http_settings.oauth_state_dir.rglob("*"))


# --- what an outside caller sees -------------------------------------------------------------


async def test_no_token_gets_401_and_a_pointer_to_the_sign_in_metadata(app, controller):
    async with serving(app) as web:
        reply = await web.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert reply.status_code == 401
        challenge = reply.headers["www-authenticate"]
        assert challenge.startswith("Bearer")
        assert (
            f'resource_metadata="{BASE_URL}/.well-known/oauth-protected-resource/mcp"' in challenge
        )
        assert controller.calls == []  # nothing reached the car layer


@pytest.mark.parametrize("token", ["nope", "gho_looks_like_github", "a.b.c"])
async def test_a_made_up_token_gets_401(app, controller, token):
    async with serving(app) as web:
        reply = await web.post("/mcp", json={}, headers={"Authorization": f"Bearer {token}"})
        assert reply.status_code == 401
        assert controller.calls == []


async def test_get_and_delete_on_the_mcp_endpoint_also_need_a_token(app):
    async with serving(app) as web:
        assert (await web.get("/mcp")).status_code == 401
        assert (await web.delete("/mcp")).status_code == 401


async def test_discovery_documents_match_what_claude_requires(app):
    async with serving(app) as web:
        resource = (await web.get("/.well-known/oauth-protected-resource/mcp")).json()
        assert resource["resource"] == f"{BASE_URL}/mcp"  # must equal the MCP URL exactly
        assert resource["authorization_servers"] == [f"{BASE_URL}/"]

        server = (await web.get("/.well-known/oauth-authorization-server")).json()
        assert server["code_challenge_methods_supported"] == ["S256"]
        assert server["registration_endpoint"] == f"{BASE_URL}/register"
        assert server["token_endpoint"] == f"{BASE_URL}/token"
        assert FAKE_CLIENT_SECRET not in str(server) + str(resource)


def registration(redirect_uri: str) -> dict:
    return {
        "client_name": "Claude",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }


# --- the built-in callbacks, one array for every platform -----------------------------------

# One real-looking address for each entry of the default list. A `*` becomes a port or an id.
DEFAULT_CALLBACKS = [
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    "http://localhost:3118/callback",
    "http://127.0.0.1:51234/callback",
    "https://grok.com/connectors-oauth-exchange-code/",
    "https://www.cursor.com/agents/mcp/oauth/callback",
    "cursor://anysphere.cursor-mcp/oauth/callback",
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com/connector/oauth/abc123",
    "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-100000000000000000001-mcp_example_com",
    "https://oauth-redirect.googleusercontent.com/a/user_bound_custom-mcp-0123456789abcdef01234567",
    "https://oauth-redirect-sandbox.googleusercontent.com/r/user_bound_custom-mcp-0123456789abcdef01234567",
    "https://oauth-redirect-sandbox.googleusercontent.com/a/user_bound_custom-mcp-0123456789abcdef01234567",
    "https://oauth-redirect-test.googleusercontent.com/r/user_bound_custom-mcp-0123456789abcdef01234567",
    "https://oauth-redirect-test.googleusercontent.com/a/user_bound_custom-mcp-0123456789abcdef01234567",
    "http://localhost:40123/oauth/callback",
    "https://agent.meta.ai/api/hatch/oauth/callback",
]

NEAR_MISSES = [
    # another host, a look-alike, a suffix, a sub-domain, the sandbox and test relays
    "https://evil.example/api/mcp/auth_callback",
    "https://claude.ai.evil.example/api/mcp/auth_callback",
    "https://evilclaude.ai/api/mcp/auth_callback",
    "https://grok.com.evil.example/connectors-oauth-exchange-code/",
    "https://x.grok.com/connectors-oauth-exchange-code/",
    "https://cursor.com/agents/mcp/oauth/callback",
    "https://www.cursor.com.evil.example/agents/mcp/oauth/callback",
    "https://evil.chatgpt.com/connector/oauth/abc123",
    "https://chatgpt.com.evil.example/connector/oauth/abc123",
    "https://oauth-redirect-staging.googleusercontent.com/r/user_bound_custom-mcp-100000000000000000001-mcp_example_com",
    "https://googleusercontent.com/r/user_bound_custom-mcp-100000000000000000001-mcp_example_com",
    "https://other.googleusercontent.com/r/user_bound_custom-mcp-100000000000000000001-mcp_example_com",
    "https://muse.ai/api/hatch/oauth/callback",
    "https://meta.ai/api/hatch/oauth/callback",
    "https://evil.agent.meta.ai/api/hatch/oauth/callback",
    "https://agent.meta.ai.evil.example/api/hatch/oauth/callback",
    "cursor://evil/oauth/callback",
    "cursor://anysphere.cursor-mcp.evil/oauth/callback",
    "grokbot://mcp/oauth/callback",  # the retired callback stays refused
    # credentials in front of the host, either way round
    "https://evil.example@chatgpt.com/connector/oauth/abc123",
    "https://chatgpt.com@evil.example/connector/oauth/abc123",
    "https://grok.com:pw@evil.example/connectors-oauth-exchange-code/",
    "http://localhost@evil.example/oauth/callback",
    "http://127.0.0.1:3000@evil.example/callback",
    "https://chatgpt.com\\@evil.example/connector/oauth/abc123",
    # the wrong scheme or port
    "http://chatgpt.com/connector_platform_oauth_redirect",
    "http://grok.com/connectors-oauth-exchange-code/",
    "http://agent.meta.ai/api/hatch/oauth/callback",
    "http://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-100000000000000000001-mcp_example_com",
    "https://localhost:3000/callback",
    "https://127.0.0.1:3000/oauth/callback",
    "https://chatgpt.com:8443/connector_platform_oauth_redirect",
    "https://agent.meta.ai:8443/api/hatch/oauth/callback",
    # extra or missing path
    "https://claude.ai/api/mcp/auth_callback/x",
    "https://grok.com/connectors-oauth-exchange-code",
    "https://grok.com/connectors-oauth-exchange-code/x",
    "https://chatgpt.com/connector_platform_oauth_redirect/",
    "https://chatgpt.com/connector_platform_oauth_redirect/x",
    "https://chatgpt.com/connector/oauth",
    "https://chatgpt.com/connector/oauthx/abc123",
    "https://chatgpt.com/connector/abc123",
    "https://chatgpt.com/other/oauth/abc123",
    "https://oauth-redirect.googleusercontent.com/r",
    "https://oauth-redirect.googleusercontent.com/rx/user_bound_custom-mcp-100000000000000000001-mcp_example_com",
    "https://oauth-redirect.googleusercontent.com/b/user_bound_custom-mcp-100000000000000000001-mcp_example_com",
    "https://oauth-redirect.googleusercontent.com/user_bound_custom-mcp-100000000000000000001-mcp_example_com",
    # the relay is Google's for every developer's project; only the connector prefix is allowed
    "https://oauth-redirect.googleusercontent.com/r/any-developers-project",
    "https://oauth-redirect.googleusercontent.com/r/",
    "https://oauth-redirect.googleusercontent.com/a/com.example.app",
    "https://oauth-redirect-sandbox.googleusercontent.com/r/any-developers-project",
    "https://oauth-redirect-test.googleusercontent.com/r/any-developers-project",
    "https://oauth-redirect-sandbox.googleusercontent.com/a/com.example.app",
    "https://oauth-redirect-test.googleusercontent.com/a/com.example.app",
    # without the final hyphen
    "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp",
    "https://oauth-redirect.googleusercontent.com/r/user_bound_customXmcp-abc",
    "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-abc/../../evil",
    # Gemini CLI builds localhost only
    "http://127.0.0.1:40123/oauth/callback",
    # an exact entry takes no query
    "https://claude.ai/api/mcp/auth_callback?x=1",
    "https://grok.com/connectors-oauth-exchange-code/?x=1",
    "https://agent.meta.ai/api/hatch/oauth/callback/x",
    "https://agent.meta.ai/api/hatch/oauth",
    "cursor://anysphere.cursor-mcp/oauth/callback/x",
    "http://localhost:3000/oauth/callback/x",
    "http://localhost:3000/oauth/callbackx",
    "http://localhost:3000/oauth",
    "http://localhost:3000/",
    # climbing out of a prefix, spelled every way
    "https://chatgpt.com/connector/oauth/../../evil",
    "https://chatgpt.com/connector/oauth/%2e%2e/%2e%2e/evil",
    "https://chatgpt.com/connector/oauth/.%2E/evil",
    "https://chatgpt.com/connector/oauth/abc123/%2e%2e%2f%2e%2e%2fevil",
    "https://chatgpt.com/connector/oauth/abc123\\..\\..\\evil",
    "https://oauth-redirect.googleusercontent.com/r/../evil",
    "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-%2e%2e/%2e%2e/evil",
    "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-abc\\..\\..\\evil",
    "http://localhost:3000/oauth/../oauth/callback/../../evil",
    # a fragment is never part of a callback
    "https://chatgpt.com/connector/oauth/abc123#frag",
    "https://chatgpt.com/connector_platform_oauth_redirect#frag",
    "http://localhost:3000/oauth/callback#frag",
    # the unsafe schemes
    "javascript:alert(1)",
    "data:text/html,x",
    "file:///etc/passwd",
]


async def start_authorize(web, client_id, callback):
    challenge = base64.urlsafe_b64encode(hashlib.sha256(b"v" * 43).digest()).rstrip(b"=")
    return await web.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": callback,
            "code_challenge": challenge.decode(),
            "code_challenge_method": "S256",
            "state": "made-up-state",
        },
    )


# A dot-segment that resolves to an allowed address is resolved by the sign-in library
# before it checks. What is stored, and what sign-in then returns to, is the resolved
# address: still the allowed one.
REWRITTEN = {
    "http://localhost:3000/x/../callback": "http://localhost:3000/callback",
    "https://claude.ai/api/mcp/../mcp/auth_callback": "https://claude.ai/api/mcp/auth_callback",
    "https://chatgpt.com/connector/oauth/abc123/..": "https://chatgpt.com/connector/oauth/",
    "https://chatgpt.com/connector/oauth/abc123/%2e%2e": "https://chatgpt.com/connector/oauth/",
}


def app_for(car, settings):
    auth = http.build_auth(settings, OAuthSecrets("Ov23liFAKE", FAKE_CLIENT_SECRET), "k" * 64)
    return http.http_app(build_server(car, None, auth), settings)


def test_every_default_callback_has_a_test_address():
    for pattern in http.DEFAULT_REDIRECT_URIS:
        assert any(validate_redirect_uri(address, [pattern]) for address in DEFAULT_CALLBACKS), (
            pattern
        )


def test_no_default_callback_has_a_wildcard_in_its_host_or_scheme():
    for uri in http.DEFAULT_REDIRECT_URIS:
        scheme, _, rest = uri.partition("://")
        host = rest.split("/")[0]
        assert "*" not in scheme, uri
        assert "*" not in host.rsplit(":", 1)[0], uri  # only a port may be a wildcard
        if "*" in host:
            assert host.endswith(":*") and host.split(":")[0] in ("localhost", "127.0.0.1"), uri
        assert scheme != "http" or host.startswith(("localhost:", "127.0.0.1:")), uri


@pytest.mark.parametrize("redirect_uri", DEFAULT_CALLBACKS)
async def test_every_default_callback_can_register(app, redirect_uri):
    async with serving(app) as web:
        assert (await web.post("/register", json=registration(redirect_uri))).status_code == 201


@pytest.mark.parametrize("redirect_uri", NEAR_MISSES)
async def test_a_near_miss_cannot_register(app, redirect_uri):
    async with serving(app) as web:
        reply = await web.post("/register", json=registration(redirect_uri))
    assert reply.status_code == 400, redirect_uri
    assert reply.json()["error"] == "invalid_redirect_uri"


@pytest.mark.parametrize(("spelled", "stored"), REWRITTEN.items())
async def test_a_dot_segment_is_resolved_before_it_is_stored(app, spelled, stored):
    async with serving(app) as web:
        reply = await web.post("/register", json=registration(spelled))
        assert reply.status_code == 201
        assert [str(uri) for uri in reply.json()["redirect_uris"]] == [stored]
        assert validate_redirect_uri(stored, http.DEFAULT_REDIRECT_URIS)


@pytest.mark.parametrize("redirect_uri", NEAR_MISSES)
async def test_a_near_miss_is_refused_when_sign_in_starts_too(app, redirect_uri):
    """The library checks again at /authorize. With an allow-list set it checks the whole
    list, not the client's own registration."""
    async with serving(app) as web:
        client_id = (await web.post("/register", json=registration(DEFAULT_CALLBACKS[0]))).json()[
            "client_id"
        ]
        started = await start_authorize(web, client_id, redirect_uri)
    assert started.status_code == 400, redirect_uri
    assert "/consent" not in started.headers.get("location", "")


GEMINI_CALLBACKS = [uri for uri in DEFAULT_CALLBACKS if "googleusercontent" in uri]


async def test_geminis_six_callbacks_register_in_one_request(app):
    """The library refuses the whole request for one address that is not on the list."""
    assert len(GEMINI_CALLBACKS) == 6
    async with serving(app) as web:
        body = registration("x") | {"redirect_uris": GEMINI_CALLBACKS}
        reply = await web.post("/register", json=body)
        assert reply.status_code == 201, reply.text
        started = await start_authorize(web, reply.json()["client_id"], GEMINI_CALLBACKS[0])
        assert started.status_code == 302

        body["redirect_uris"] = [
            *GEMINI_CALLBACKS,
            "https://oauth-redirect.googleusercontent.com/r/any-developers-project",
        ]
        assert (await web.post("/register", json=body)).status_code == 400


async def test_grok_bots_three_callbacks_register_in_one_request(app):
    body = registration("x") | {
        "redirect_uris": [
            "cursor://anysphere.cursor-mcp/oauth/callback",
            "https://www.cursor.com/agents/mcp/oauth/callback",
            "http://localhost:8787/callback",
        ]
    }
    async with serving(app) as web:
        reply = await web.post("/register", json=body)
    assert reply.status_code == 201, reply.text


@pytest.mark.parametrize("redirect_uri", DEFAULT_CALLBACKS)
async def test_sign_in_starts_for_every_default_callback(app, redirect_uri):
    async with serving(app) as web:
        client_id = (await web.post("/register", json=registration(redirect_uri))).json()[
            "client_id"
        ]
        started = await start_authorize(web, client_id, redirect_uri)
    assert started.status_code == 302, redirect_uri
    assert started.headers["location"].startswith(f"{BASE_URL}/consent?")


async def test_the_old_grok_bot_setting_is_ignored_and_the_server_still_starts(car, http_settings):
    """Live env files may still set it: it must not stop the server or change the list."""
    env = {"SUBARU_MCP_ALLOW_GROKBOT": "true", "SUBARU_MCP_EXTRA_REDIRECT_URIS": ""}
    parsed = Settings.from_env(env)
    assert not hasattr(parsed, "allow_grokbot")
    settings = dataclasses.replace(http_settings, extra_redirect_uris=parsed.extra_redirect_uris)
    http.validate_http_settings(settings)
    assert http.allowed_redirect_uris(settings) == http.DEFAULT_REDIRECT_URIS
    async with serving(app_for(car, settings)) as web:
        for uri in DEFAULT_CALLBACKS:
            assert (await web.post("/register", json=registration(uri))).status_code == 201, uri
        assert (await web.post("/mcp", json={})).status_code == 401


async def test_the_built_in_callbacks_do_not_change_who_may_sign_in(app):
    async with serving(app) as web:
        for uri in DEFAULT_CALLBACKS:
            assert (await web.post("/register", json=registration(uri))).status_code == 201
        assert (await web.post("/mcp", json={})).status_code == 401


async def test_an_extra_callback_adds_to_the_defaults(car, http_settings):
    extra = "https://assistant.example/mcp/oauth/callback"
    settings = dataclasses.replace(http_settings, extra_redirect_uris=(extra,))
    assert http.allowed_redirect_uris(settings) == [*http.DEFAULT_REDIRECT_URIS, extra]
    async with serving(app_for(car, settings)) as web:
        assert (await web.post("/register", json=registration(extra))).status_code == 201
        for uri in ("https://assistant.example/somewhere/else", *DEFAULT_CALLBACKS):
            expected = 201 if uri in DEFAULT_CALLBACKS else 400
            assert (await web.post("/register", json=registration(uri))).status_code == expected


@pytest.mark.parametrize(
    ("uri", "reason"),
    [
        ("https://*.example/cb", "wildcards"),
        ("https://assistant.example/*", "wildcards"),
        ("http://assistant.example/cb", "plain http"),
        ("javascript:alert(1)", "scheme"),
        ("https://user:pw@assistant.example/cb", "credentials"),
        ("not a url", "not a full URL"),
    ],
)
def test_unsafe_extra_callbacks_stop_the_server_from_starting(http_settings, uri, reason):
    settings = dataclasses.replace(http_settings, extra_redirect_uris=(uri,))
    with pytest.raises(CarError) as raised:
        http.validate_http_settings(settings)
    assert reason in raised.value.message


def test_extra_callbacks_are_read_from_a_comma_separated_setting():
    settings = Settings.from_env(
        {"SUBARU_MCP_EXTRA_REDIRECT_URIS": " https://a.example/cb , myapp://oauth/cb ,"}
    )
    assert settings.extra_redirect_uris == ("https://a.example/cb", "myapp://oauth/cb")


def test_a_base_url_with_a_port_is_accepted(http_settings):
    settings = dataclasses.replace(http_settings, base_url="https://car.example.ts.net:8443")
    http.validate_http_settings(settings)
    assert http.host_rules(settings)["allowed_hosts"][0] == "car.example.ts.net:8443"


# --- behind a reverse proxy that shares one host name between servers -------------------------

PREFIXED_URL = f"{BASE_URL}/car"


@pytest.fixture
def prefixed_settings(http_settings) -> Settings:
    return dataclasses.replace(http_settings, base_url=PREFIXED_URL)


def test_a_base_url_with_a_path_prefix_is_accepted(prefixed_settings):
    http.validate_http_settings(prefixed_settings)
    rules = http.host_rules(prefixed_settings)
    assert rules["allowed_hosts"][0] == "car.example.ts.net"
    # A browser's Origin header never carries a path.
    assert rules["allowed_origins"] == [BASE_URL]


def test_a_trailing_slash_on_the_base_url_is_dropped():
    settings = Settings.from_env({"SUBARU_MCP_BASE_URL": f"{PREFIXED_URL}/"})
    assert settings.base_url == PREFIXED_URL


async def test_under_a_prefix_every_advertised_address_carries_it(car, prefixed_settings):
    """The proxy strips the prefix before forwarding, so the app's own routes stay at the
    root, but every address it hands to a client must be the public one."""
    async with serving(app_for(car, prefixed_settings)) as web:
        reply = await web.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert reply.status_code == 401
        # RFC 9728 puts the well-known part before the path, so this one address is
        # outside the prefix and the proxy must route it here by itself.
        metadata_path = "/.well-known/oauth-protected-resource/car/mcp"
        assert f'resource_metadata="{BASE_URL}{metadata_path}"' in reply.headers["www-authenticate"]

        resource = (await web.get(metadata_path)).json()
        assert resource["resource"] == f"{PREFIXED_URL}/mcp"
        assert resource["authorization_servers"] == [PREFIXED_URL]

        server = (await web.get("/.well-known/oauth-authorization-server")).json()
        assert server["issuer"] == PREFIXED_URL
        assert server["authorization_endpoint"] == f"{PREFIXED_URL}/authorize"
        assert server["token_endpoint"] == f"{PREFIXED_URL}/token"
        assert server["registration_endpoint"] == f"{PREFIXED_URL}/register"


async def test_the_addresses_a_reverse_proxy_must_route_by_name(car, prefixed_settings):
    """Clients look up three sign-in addresses outside the prefix (RFC 9728, RFC 8414 and
    its OpenID alias). The README tells a proxy where to send each. If a library upgrade
    moved one, nothing else would notice until sign-in failed."""
    async with serving(app_for(car, prefixed_settings)) as web:
        # Forwarded unchanged.
        assert (await web.get("/.well-known/oauth-protected-resource/car/mcp")).status_code == 200
        # Forwarded to the address without the prefix: the app does not answer with it.
        for name in ("oauth-authorization-server", "openid-configuration"):
            assert (await web.get(f"/.well-known/{name}/car")).status_code == 404, name
        document = await web.get("/.well-known/oauth-authorization-server")
        assert document.json()["issuer"] == PREFIXED_URL
        # Everything else a client is sent to is under the prefix, which the proxy strips.
        addresses = [v for v in document.json().values() if isinstance(v, str) and "://" in v]
        ours = [a for a in addresses if urlsplit(a).netloc == "car.example.ts.net"]
        assert ours and all(a == PREFIXED_URL or a.startswith(f"{PREFIXED_URL}/") for a in ours)


PUBLIC_HOST = {"Host": "car.example.ts.net"}


@pytest.mark.parametrize(
    ("headers", "allowed"),
    [
        (PUBLIC_HOST, True),  # a client that is a server sends no Origin
        (PUBLIC_HOST | {"Origin": BASE_URL}, True),
        (PUBLIC_HOST | {"Origin": PREFIXED_URL}, False),  # not an origin: it has a path
        (PUBLIC_HOST | {"Origin": "https://evil.example"}, False),
        ({"Host": "evil.example"}, False),
    ],
)
async def test_under_a_prefix_the_host_rules_still_hold(
    car, controller, prefixed_settings, headers, allowed
):
    # As the reverse proxy delivers a request: plain http on loopback, with the public
    # name in Host. Over https the library would also admit any Origin equal to the
    # request's own, and the list of allowed origins would never be consulted.
    async with serving(app_for(car, prefixed_settings), "http://127.0.0.1:8765") as web:
        reply = await web.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers
        )
    if allowed:
        assert reply.status_code == 401  # past the host rules, stopped at sign-in
    else:
        assert reply.status_code in (400, 403, 421), reply.status_code
    assert controller.calls == []


def test_the_public_host_is_compared_the_way_the_sign_in_library_writes_it(http_settings):
    """The library lower-cases the host and drops port 443 in every address it hands out."""
    settings = dataclasses.replace(http_settings, base_url="https://CAR.Example.ts.net:443/car")
    http.validate_http_settings(settings)
    rules = http.host_rules(settings)
    assert rules["allowed_hosts"][0] == "car.example.ts.net"
    assert rules["allowed_origins"] == [BASE_URL]


@pytest.mark.parametrize(
    ("base_url", "accepted"),
    [
        (BASE_URL, True),
        (f"{BASE_URL}:8443", True),
        (PREFIXED_URL, True),
        (f"{BASE_URL}/a/b-c_d", True),
        ("https://CAR.Example.ts.net:443/car", True),
        ("https://192.0.2.7", True),
        ("https://car-2.example.ts.net", True),
        ("https://localhost", True),
        # The sign-in library refuses these, or rewrites them into a different address.
        ("https://car.example.5", False),
        ("https://car.1", False),
        ("https://example.0x10", False),
        ("https://999.1.1.1", False),
        ("https://1.2.3.256", False),
        ("https://1.2.3.4.5", False),
        ("https://4294967296", False),
        ("https://4294967295", False),
        ("https://xn--a.example", False),
        ("https://xn--zz.example", False),
        ("https://2130706433", False),
        ("https://0x7f000001", False),
        ("https://017700000001", False),
        ("https://127.1", False),
        ("https://1.2.3", False),
        ("https://1.2.3.04", False),
        ("https://0", False),
    ],
)
def test_an_accepted_base_url_is_one_the_sign_in_library_takes_and_writes_the_same_way(
    http_settings, base_url, accepted
):
    """Otherwise the server would die with a traceback instead of a clean refusal, or
    hand out addresses on a host its own host rule then refuses."""
    settings = dataclasses.replace(http_settings, base_url=base_url)
    assert (http.base_url_problem(base_url) is None) is accepted
    if accepted:
        auth = http.build_auth(settings, OAuthSecrets("Ov23liFAKE", FAKE_CLIENT_SECRET), "k" * 64)
        assert urlsplit(str(auth.base_url)).netloc == http.public_host(settings)
    else:
        with pytest.raises(CarError):
            http.validate_http_settings(settings)


async def test_under_a_prefix_sign_in_keeps_the_prefix_all_the_way_to_github(
    car, prefixed_settings
):
    """The browser's steps: each redirect stays under the prefix, and GitHub is told to
    come back to the callback under it."""
    callback = "https://claude.ai/api/mcp/auth_callback"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(b"v" * 64).digest()).rstrip(b"=")
    async with serving(app_for(car, prefixed_settings)) as web:
        client = (await web.post("/register", json=registration(callback))).json()
        started = await web.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": callback,
                "code_challenge": challenge.decode(),
                "code_challenge_method": "S256",
                "state": "made-up-state",
            },
        )
        assert started.status_code == 302
        assert started.headers["location"].startswith(f"{PREFIXED_URL}/consent?")

        # The proxy strips the prefix, so the app is asked for /consent.
        query = parse_qs(urlsplit(started.headers["location"]).query)
        page = await web.get("/consent", params=query)
        assert page.status_code == 200
        fields = dict(re.findall(r'name="(txn_id|csrf_token)" value="([^"]*)"', page.text))
        approved = await web.post("/consent", data=fields | {"action": "approve"})
        assert approved.status_code == 302
        github = urlsplit(approved.headers["location"])
        assert github.netloc == "github.com"
        assert parse_qs(github.query)["redirect_uri"] == [f"{PREFIXED_URL}/auth/callback"]


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "evil.example"},
        {"Host": "car.example.ts.net.evil.example"},
        {"Host": "192.0.2.7"},  # FastMCP matches host names only, and always admits loopback
        {"Origin": "https://evil.example"},
    ],
)
async def test_a_request_with_a_foreign_host_or_origin_is_refused(app, controller, headers):
    async with serving(app) as web:
        reply = await web.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers
        )
    assert reply.status_code in (400, 403, 421), reply.status_code
    assert controller.calls == []


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Host": "127.0.0.1:8765"},
        {"Host": "localhost:8765"},
        {"Origin": "https://car.example.ts.net"},
    ],
)
async def test_the_public_host_loopback_and_own_origin_reach_sign_in(app, headers):
    async with serving(app) as web:
        reply = await web.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers
        )
    assert reply.status_code == 401  # past the host rules, stopped at sign-in
