# subaru-mcp

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant read,
and carefully control, one Subaru through MySubaru Connected Services. It is
built on [`subarulink`](https://github.com/G-Two/subarulink) and
[FastMCP](https://gofastmcp.com).

- **Reads by default.** Fuel, odometer, tires, doors, locks, location,
  maintenance and more, from the copy cached on Subaru's servers. The car is
  not woken.
- **Wakes are rationed.** Asking the car for fresh data drains its 12V battery,
  so it sits behind a budget.
- **Controls are opt-in.** Lock, unlock, remote start and the rest do not exist
  until you turn them on, and unlock needs a second flag.
- **Never open to the internet without sign-in.** Over HTTP, one GitHub account
  is allowed and nothing else.
- **Optional garage door.** One Meross MSG100 opener can be added behind its own
  flags. See [Garage door](#garage-door-optional).

> **Unofficial, and it acts on a real car.** This project is not affiliated
> with or endorsed by Subaru. Subaru publishes no API, so it can break without
> notice, and using it may be against the MySubaru terms. It can unlock doors
> and start an engine: read [Controls](#controls-off-by-default) before
> enabling them. You use it at your own risk.

## Status

Built for and run against one car: a 2026 Outback (g4 telematics, USA,
Companion+ plan).

| | |
|---|---|
| Run live | Every read tool, `refresh_status`, `remote_start` and `remote_stop` (both confirmed by the car). HTTP mode through Tailscale Funnel, from the Claude apps and from Grok Bot (the only two platforms run against this server), alone on its host name and under a path prefix behind a reverse proxy. |
| Mocks only so far | `lock`, `unlock`, `horn`, `lights`, `save_climate_preset`, `delete_climate_preset`. `locate` uses the same wake as `refresh_status` but has not been called live. |
| Untested | Any other model, year or country. Other cars `subarulink` supports should work for reads. Electric-vehicle charging is not exposed. |

An account with more than one vehicle is refused: no tool takes or returns a VIN.

## Requirements

- Linux (or WSL) with Python 3.14 and [`uv`](https://docs.astral.sh/uv/).
- A MySubaru account with one vehicle. Remote commands and waking the car need
  a plan with remote services (Companion+) and the account PIN.
- Optional: the [1Password CLI](https://developer.1password.com/docs/cli/) for
  secrets. For HTTP mode: a GitHub account and a tunnel that provides public
  HTTPS, such as Tailscale Funnel.

## Setup

```sh
git clone https://github.com/thatapplefreak/subaru-mcp
cd subaru-mcp
uv sync
```

### 1. Secrets

The server needs `SUBARU_USERNAME`, `SUBARU_PASSWORD` and `SUBARU_PIN` when it
first connects. The recommended home for them is 1Password, fetched with
`op read` through a **service account** so the server can start unattended.

Copy [`deploy/secrets.env.example`](deploy/secrets.env.example) to
`~/.config/subaru-mcp/secrets.env` (or the path in `SUBARU_MCP_ENV_FILE`). It
holds the service account token and references, never the MySubaru values:

```sh
OP_SERVICE_ACCOUNT_TOKEN=ops_...
SUBARU_USERNAME=op://Automation/MySubaru/username
SUBARU_PASSWORD=op://Automation/MySubaru/password
SUBARU_PIN=op://Automation/MySubaru/pin
```

The file must be mode `0600`, owned by you, and outside any git repository, or
the server refuses to read it. The token is passed to `op` through its
environment, never on the command line.

One-time 1Password setup:

1. Put the MySubaru login in a vault a service account can read. Service
   accounts cannot read Private/Personal vaults, so use a dedicated one.
2. Create a service account at 1password.com (Developer > Service Accounts)
   with **read-only** access to that vault only.
3. Paste its token into `secrets.env` and fix the references if your names differ.

Other ways to supply the values:

- Variables already in the process environment win over the file, so
  `op run --env-file <refs> -- uv run subaru-mcp` also works.
- Plain values instead of `op://` references work too, without 1Password.

`SUBARU_PIN` is optional. Without it cached reads work; waking the car and
commands do not.

### 2. Log in once (2FA)

```sh
uv run subaru-mcp-login
```

Interactive. It creates a device ID in `~/.local/state/subaru-mcp/device_id`
(mode `0600`), logs in, walks through MySubaru's emailed or texted code, and
prints what the account supports (telematics generation, remote services,
remote engine start). It sends nothing to the car and does not test the PIN,
because Subaru's PIN check is a locate command that wakes the car.

Keep the device ID file. A new one forces 2FA again.

### 3. Use it locally (stdio)

`.mcp.json` registers the stdio server as `subaru` for Claude Code: start
Claude Code in this directory and approve the server. Any other MCP client
that launches a command can run `uv run subaru-mcp` the same way.

### 4. Use it remotely (HTTP mode)

```
MCP client ──https──> tunnel (Tailscale Funnel) ──http──> 127.0.0.1:8765 (this server)
                                                            └─ sign-in ──> GitHub OAuth app
```

On the host the server always listens on `127.0.0.1`. A container sets
`SUBARU_MCP_BIND=0.0.0.0` so the published port, kept on the host's loopback,
or a proxy on the same Docker network, can reach it. Any other bind address is
refused. It refuses to start in HTTP mode unless the public URL, the allowed
GitHub account and the OAuth app secrets are all present.

**Who gets in.** One GitHub account, matched by numeric ID *and* login, checked
at sign-in and again on every request. A signed-in client can only be sent back
to an address on a fixed list: the built-in callbacks of the major agent platforms
(see [Clients](#clients)), plus any you add. A crafted sign-in link cannot deliver a
token elsewhere.

**Only approve a sign-in you started.** Anyone on the internet can start a sign-in:
the host name is public, MCP clients register themselves, and the callback addresses
on the list are shared by every user of that platform (ChatGPT's and Gemini's carry an
id the platform assigns). The list covers many platforms, so a
link can come from any of them. If someone sends you a link to this server's consent
page and you approve it, their client gets every tool this server has enabled, which
can include the car's controls and the garage door. The page is on your own host, shows
the client's real callback address, and shows whatever client name the sender chose, so
it looks genuine. Approve one only when you opened it yourself, from your own client,
moments before. Nothing in the server enforces this. If you approved one you are unsure
of, stop the service, delete `~/.local/state/subaru-mcp/oauth_signing_key` and the
`oauth` directory beside it, and start it again: every client then has to sign in again.

Settings go in `~/.config/subaru-mcp/server.env`, copied from
[`deploy/server.env.example`](deploy/server.env.example). No secrets belong there.

| Variable | |
|---|---|
| `SUBARU_MCP_BASE_URL` | The public URL without the final `/mcp`: `https://<machine>.<tailnet>.ts.net`, or with a path prefix when a reverse proxy shares the name with other servers, `https://<machine>.<tailnet>.ts.net/subaru`. A prefix is plain segments of letters, digits, `-` and `_`. Refused at start: a URL ending in `/mcp`, a prefix whose first segment is a name the server keeps for its own addresses (`mcp`, `auth`, `token`, `authorize`, `register`, `consent`, `revoke`), a query, a fragment, credentials, and a host that is not a plain DNS name or IPv4 address written the usual way. A port is accepted, but Claude connects on port 443 only. |
| `SUBARU_MCP_PORT` | Loopback port. Default `8765`. |
| `SUBARU_MCP_GITHUB_LOGIN`, `SUBARU_MCP_GITHUB_USER_ID` | The allowed account. `gh api user --jq .id` prints the ID. |

Secrets (in `secrets.env`, as `op://` references or plain values):
`SUBARU_MCP_GITHUB_CLIENT_ID`, `SUBARU_MCP_GITHUB_CLIENT_SECRET`. The key that
signs this server's own tokens is generated on first start in
`~/.local/state/subaru-mcp/oauth_signing_key`.

Steps:

1. **GitHub OAuth app.** github.com > Settings > Developer settings > OAuth Apps >
   New. Homepage URL: the base URL. Authorization callback URL:
   `<base URL>/auth/callback`, with the path prefix if the base URL has one.
   Store the client ID and a new client secret where the two references point.
2. **Service.** [`deploy/subaru-mcp.service`](deploy/subaru-mcp.service) is a
   systemd user unit. It assumes the repository is at `~/code/subaru-mcp` and
   that `op` is on the `PATH` it sets; edit both if yours differ. Link it, so
   the copy in the repository stays the one in use, and start it:

   ```sh
   systemctl --user link ~/code/subaru-mcp/deploy/subaru-mcp.service
   systemctl --user enable --now subaru-mcp
   curl -i -X POST http://127.0.0.1:8765/mcp    # must answer 401
   ```

   After editing the unit file: `systemctl --user daemon-reload && systemctl --user restart subaru-mcp`.
   After changing the code or `server.env`: `systemctl --user restart subaru-mcp`.
   Logs: `journalctl --user -u subaru-mcp -f`.
3. **Tunnel.** With Tailscale: enable HTTPS certificates and Funnel for the
   machine in the admin console, then run `tailscale funnel --bg 8765` (on
   Windows itself if the server runs in WSL with mirrored networking).
   Do this last: it is the step that makes the server reachable from the internet.
   When other servers use the same host name, follow
   [Sharing one host name](#sharing-one-host-name) instead.
4. **Client.** In Claude: Settings > Connectors > Add custom connector, URL
   `<base URL>/mcp`. Sign in with GitHub when prompted.

To cut off access at once: `tailscale funnel reset`, or stop the service.

A container is an alternative to the systemd unit: [docs/container.md](docs/container.md).
The tunnel and reverse proxy stay outside the image.

Expect internet scanners to probe the public URL within hours. They get `401`
or `404`.

#### Sharing one host name

Claude connects to a custom connector on port 443 only, and a Tailscale machine
has one public name. To run several MCP servers on one machine, put a reverse
proxy on loopback behind the tunnel and give each server a path prefix, which
the proxy strips before forwarding:

```
MCP client ──https, 443──> tunnel ──> 127.0.0.1:8764 (proxy) ── /subaru/... ──> 127.0.0.1:8765 (this server)
```

Set `SUBARU_MCP_BASE_URL=https://<machine>.<tailnet>.ts.net/subaru` and restart.
The address clients use becomes `<base URL>/mcp`, and the GitHub OAuth app's
callback `<base URL>/auth/callback`, both with the prefix. Changing the base URL
signs every client out: each has to be added again at the new address.

Clients look up three sign-in addresses *outside* the prefix, because the
standards (RFC 9728, RFC 8414) put `.well-known` first. The proxy needs a rule
for each, and has to refuse the addresses that would otherwise redirect a client
out of the prefix. For nginx:

```nginx
location /subaru/ {                 # the trailing slash on proxy_pass strips the prefix
    proxy_pass http://127.0.0.1:8765/;
}
location ~ "[\x00-\x1f\x7f]" {      # no address holds a control character; keep this rule first
    return 404;
}
location ~ ^/subaru/.+/$ {          # the server would redirect to a path without the prefix
    return 404;
}
location = /subaru {                # nginx would redirect to its own loopback port
    return 404;
}
location = /.well-known/oauth-protected-resource/subaru/mcp {    # served at this same path
    proxy_pass http://127.0.0.1:8765/.well-known/oauth-protected-resource/subaru/mcp;
}
location = /.well-known/oauth-authorization-server/subaru {      # served without the suffix
    proxy_pass http://127.0.0.1:8765/.well-known/oauth-authorization-server;
}
location = /.well-known/openid-configuration/subaru {            # alias of the one above
    proxy_pass http://127.0.0.1:8765/.well-known/oauth-authorization-server;
}
```

The proxy must pass the public host name through (`proxy_set_header Host $http_host;`):
the server refuses a request addressed to any other name. Turn response
buffering off (`proxy_buffering off;`), since MCP answers can be long streams.

Check it through the proxy with the public host name in the `Host` header
before pointing the tunnel at it. The first three answers must carry the prefix:

```sh
H=<machine>.<tailnet>.ts.net; P=http://127.0.0.1:8764
curl -si -X POST -H "Host: $H" $P/subaru/mcp | grep -i www-authenticate
curl -s -H "Host: $H" $P/.well-known/oauth-protected-resource/subaru/mcp
curl -s -H "Host: $H" $P/.well-known/oauth-authorization-server/subaru
curl -si -X POST -H "Host: $H" $P/subaru/mcp/ | head -1           # 404
```

Then point the tunnel at the proxy instead of at this server. With Tailscale this
replaces what port 443 forwarded to before:

```sh
tailscale funnel --bg --https=443 8764
```

> **Run on 2026-12-20**, on the owner's machine, with nginx and a second MCP server
> under a prefix of its own. Through the public address: `401` with sign-in details
> that carry the prefix, the three discovery addresses, and `404` at the root, for the
> bare prefix and for a final slash. Claude and Grok Bot were then added again at the
> new address and signed in: the log shows the GitHub sign-in and approval, a token
> issued, and their requests accepted.

#### Clients

Who may sign in never changes: the one GitHub account. What differs per client is the
address sign-in returns to. These are on by default, with no setting:

| Client | Callback addresses built in | Source | Run against this server |
|---|---|---|---|
| Claude (apps, Cowork) | `https://claude.ai/api/mcp/auth_callback`, and `https://claude.com/api/mcp/auth_callback` (announced, no longer on Claude's page) | Claude's connector documentation | Yes |
| Claude Code | `http://localhost:<port>/callback`, `http://127.0.0.1:<port>/callback`, any port | Claude's connector documentation | No |
| Grok Bot | `https://www.cursor.com/agents/mcp/oauth/callback`, `cursor://anysphere.cursor-mcp/oauth/callback` | Grok Build documentation; Grok Bot forum threads | Yes |
| Cursor, Grok Build desktop | The same two, and `http://localhost:8787/callback` (covered by the loopback entry above) | Grok Build documentation. Cursor forum threads from September and October 2026 report Grok Bot registering all three in one request ([171877](https://forum.cursor.com/t/grok-bot-custom-mcp-oauth-fails-before-sign-in-redirect-uri-not-allowed/171877), [171867](https://forum.cursor.com/t/mcp-oauth-redirect-uri-mismatch-in-cursor-desktop/171867)) | No |
| Grok (grok.com custom connector) | `https://grok.com/connectors-oauth-exchange-code/` | Operator reports only: xAI documents none | No |
| ChatGPT | `https://chatgpt.com/connector_platform_oauth_redirect`, and `https://chatgpt.com/connector/oauth/<id>`, one id per connector (ChatGPT assigns the id; OpenAI does not describe it) | OpenAI's Apps SDK authentication documentation | No |
| Gemini app | `https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-<id>`, the same under `/a/`, and both again on Google's `oauth-redirect-sandbox` and `oauth-redirect-test` hosts. Gemini registers all six at once | Google's [guide](https://developers.google.com/connected-apps/mcp/oauth) for the hosts and paths; operator reports only for the prefix ([LiteLLM](https://github.com/BerriAI/litellm/issues/46640), [Bifrost](https://github.com/maximhq/bifrost/issues/10624)) | No |
| Gemini CLI | `http://localhost:<port>/oauth/callback`, any port (its source builds `localhost` only) | Gemini CLI documentation and source | No |
| Muse (Meta) | `https://agent.meta.ai/api/hatch/oauth/callback` | Operator reports only: Meta publishes none | No |

"Run against this server: No" means the address is built in from documentation or
reports and nobody has signed in with that client here yet. If one fails, the sign-in
page says which callback it sent: put it in `SUBARU_MCP_EXTRA_REDIRECT_URIS` and open an issue.

Left out on purpose: Gemini Enterprise and Gemini Team (their address,
`https://vertexaisearch.cloud.google.com/oauth-redirect`, is for a client the
administrator registers by hand, and this server only registers clients itself);
`https://muse.ai/...` (another company's host, named by two reports only);
`https://console.x.ai/connectors-oauth-exchange-code/` ([a single report](https://developer.squareup.com/forums/t/mcp-allow-request-grok/28038)); and the rest
of Google's relay, `/r/<any project>` and `/a/<id>` (Google's general account-linking
relay, which hands the code to whichever project owns the id, so allowing it would let
any developer receive it). Only the `user_bound_custom-mcp-` prefix is allowed: a Google
Cloud project ID cannot contain an underscore
([Google's rules](https://docs.cloud.google.com/resource-manager/docs/creating-managing-projects)),
so no developer's project can start with it.

Some of these are shared by every user of that platform, and the ones with an id are
per connector (the platform assigns the id, not the user). That is why the "Only
approve a sign-in you started" rule above matters more with this list than with Claude alone.

| Setting (in `server.env`) | Effect |
|---|---|
| `SUBARU_MCP_EXTRA_REDIRECT_URIS=` | Exact callback URLs, comma-separated, added to the built-in ones (nothing removes a built-in one). Wildcards, credentials and non-local `http` are refused at start. |

An old `SUBARU_MCP_ALLOW_GROKBOT` line in `server.env` is ignored: Grok Bot's callbacks
are always on now. Restart the service after changing `server.env`.

Grok Bot: add a custom MCP server with the same URL, `<base URL>/mcp`, then sign
in with GitHub when it asks. Three things to know:

- xAI's documentation names the web callback for Grok Bot's relatives (Grok Build);
  the other comes from Grok Bot forum threads. If sign-in is refused with a "redirect
  URI is not allowed" message, put the address from that message in
  `SUBARU_MCP_EXTRA_REDIRECT_URIS`.
- Finish the sign-in within about 15 minutes of starting it, or Grok Bot rejects
  the result as expired.
- Whether Grok Bot asks for confirmation before running a tool marked
  destructive has not been checked. Find out before enabling controls on a
  server Grok Bot can reach; the flags apply to every connected client.

## Tools

| Tool | Wakes the car? | Notes |
|---|---|---|
| `status` | No | Full cached snapshot. The default for every question. |
| `fuel`, `tire_pressure`, `odometer`, `lock_status` | No | Slices of the same snapshot. |
| `list_climate_presets` | No | `UNSUPPORTED` without remote engine start. |
| `capabilities` | No | What the car and plan support. |
| `maintenance` | No | Next services with miles remaining, and dealer service history. |
| `software_updates` | No | Over-the-air update campaigns and install status. |
| `remote_activity` | No | This month's remote actions on the car, from any device. |
| `valet_and_alerts` | No | Valet mode, boundary, speed and curfew alert settings. |
| `refresh_status`, `locate` | **Yes** | Drain the 12V battery. Share one wake budget. |

Every snapshot carries `data_freshness`: when the car last reported and how old
that is. Errors are `[CODE] message`, for example `[UNSUPPORTED]`,
`[WAKE_BUDGET]`, `[DEVICE_2FA_REQUIRED]`, `[AUTH_FAILURE]`.

No tool takes or returns a VIN.

### Controls (off by default)

| Flag | Effect |
|---|---|
| `SUBARU_ENABLE_CONTROLS=true` | Adds `lock`, `remote_start`, `remote_stop`, `horn`, `lights`, `save_climate_preset`, `delete_climate_preset`. |
| `SUBARU_ENABLE_UNLOCK=true` | With the flag above, also adds `unlock` (all doors, driver's door, or tailgate). Does nothing alone. |

Only the literal word `true` enables a flag. Without it the tools are not
registered at all, so clients cannot see or call them. The flags apply to every
client connected to the server.

- Every control is marked destructive, which asks clients to confirm before
  running it. Whether a client does is up to that client: check yours.
- Success is reported only when the car confirms. Otherwise the result is
  `[UNCONFIRMED]` and the command is never retried.
- `remote_start(preset_name)` needs an exact preset name (case ignored). On a
  mismatch nothing is sent and the real names are listed.
- **2026 Outback quirk:** remote start can start the engine while MySubaru
  reports failure. The error says so and tells the client not to resend. Treat
  `[UNCONFIRMED]` as "the engine may be running".
- **Never remote start in an enclosed space.** If you automate it, do not let
  the automation close a garage door after a start it could not confirm. With the
  garage module and a recorded home, the server warns about this; see
  [Garage safety warning](#garage-safety-warning).
- Commands have their own budget: `SUBARU_COMMAND_COOLDOWN_SECONDS` (default 30,
  minimum 10) and `SUBARU_COMMAND_DAILY_CAP` (default 20), logged in
  `~/.local/state/subaru-mcp/command_log.json`.
- Preset edits change the MySubaru account only. They do not wake the car. Seat
  cooling can only be set in the MySubaru app.
- Not implemented: valet mode, boundary/speed/curfew alerts, send-destination and
  trip logging. `subarulink` has no code for them and their request formats are
  unverified. See [`docs/mysubaru-api.md`](docs/mysubaru-api.md).

## Garage door (optional)

One Meross MSG100 garage door opener, controlled over the LAN first and Meross's
cloud second. The full requirements are in
[`docs/meross-garage.md`](docs/meross-garage.md).

| Flag | Effect |
|---|---|
| `MEROSS_ENABLE=true` | Adds `garage_status` and `garage_activity`. |
| `MEROSS_ENABLE_CONTROLS=true` | With the flag above, also adds `garage_open` and `garage_close`. Independent of the Subaru flags. |

| Tool | Notes |
|---|---|
| `garage_status` | Live: `door` (`closed`, `open` meaning "not closed", or `unknown`), `online`, `checked_at`, `last_changed` when reported, and `source` (`local` or `cloud`). |
| `garage_activity` | Commands sent through this server, door movements seen from any source, and when monitoring started and stopped. Says whether the opener has been seen pushing door events. Kept 90 days. |
| `garage_open`, `garage_close` | Check the door first and send nothing if it is already there. Send once, then wait up to a minute for the sensor. `[UNCONFIRMED]` otherwise, never resent. |

- A command falls back from the LAN to the cloud only when the LAN request
  provably never reached the opener. `meross-iot`'s own LAN mode is not used,
  because it resends over MQTT after any error.
- Budget: `MEROSS_COMMAND_COOLDOWN_SECONDS` (default 20, minimum 10) and
  `MEROSS_COMMAND_DAILY_CAP` (default 30).
- Secrets: `MEROSS_EMAIL` and `MEROSS_PASSWORD`, like the MySubaru ones. Accounts
  with two-factor authentication are not supported.
- Once, after adding the secrets: `uv run subaru-mcp-garage-setup`. It logs in,
  finds the opener, caches what the LAN path needs in
  `~/.local/state/subaru-mcp/meross_device.json` (mode 0600) and reads the door.
  It never moves the door. The server also does this by itself when it can reach
  Meross.

### Garage safety warning

A running engine in a closed garage is deadly, and nothing here can tell the
garage from the driveway. So the server warns and never blocks.

`remote_start` and `garage_close` add a `safety_warning` to their result when:

- **`remote_start`**: the car is at home and the door reads closed or cannot be read.
- **`garage_close`**: the car is at home and the engine may be running. That is
  any of: a remote start through this server in the last 15 minutes with no
  confirmed `remote_stop` since, a remote start in Subaru's activity log in the
  last 15 minutes, or a cached ignition state that is not off. It warns even when
  the door was already closed.

"At home" means the car's last known position, cached on Subaru's servers, is
within 50 m of home. An unknown position counts as at home, and a read that
fails or takes over 10 seconds counts as the unsafe answer. On an `[UNCONFIRMED]`
error the warning is added to the error message instead.

It is on only with `MEROSS_ENABLE=true` and a recorded home. To record home, park
in the garage, turn the car off, and run once:

```sh
uv run subaru-mcp-set-home
```

It reads the cached position (it does not wake the car), shows it, and asks before
saving `~/.config/subaru-mcp/home.json` (mode 0600). Edit `radius_m` there to
change the radius. Restart the server afterwards. A home file that cannot be read
stops the server from starting, so the warning is never silently off.

### Wake budget

Defaults: at most one wake every 2 hours and 3 per rolling 24 hours, stored in
`~/.local/state/subaru-mcp/wake_log.json` so restarts do not reset it. An attempt
is charged when it is sent, even if the car never answers. The charge is
refunded only when subarulink refused the request before sending it (a PIN
already rejected once, or no plan for the feature). The command budget works the
same way.

| Variable | Default | |
|---|---|---|
| `SUBARU_WAKE_COOLDOWN_MINUTES` | `120` | Minimum 5. |
| `SUBARU_WAKE_DAILY_CAP` | `3` | `0` disables waking. |

## Safety properties

- Exception text from `subarulink` is never forwarded: it can contain raw API
  responses, the VIN and the PIN. Clients get a fixed message per error code.
- Every log record is scrubbed (VIN, PIN, credentials, tokens, cookies), and
  `subarulink` logging is held at WARNING because its DEBUG output prints the PIN.
- Each tool call and its outcome is logged, without arguments, as an audit trail.
- A rejected password is not retried until restart, to avoid locking the account.
- 2FA only happens in `subaru-mcp-login`, never inside a tool call.
- There is no generic "send this request" tool, and extra reads go through a
  fixed allowlist of GET paths.
- `meross-iot` logging is held at CRITICAL: its DEBUG output prints the Meross
  token and login parameters, and its errors print raw device messages.

To report a security problem, see [`SECURITY.md`](SECURITY.md).

## Development

```sh
uv run subaru-mcp                     # stdio
uv run subaru-mcp --transport http    # loopback HTTP; needs the settings above
uv run pytest        # mocks only; a fixture blocks real network connections
uv run ruff check . && uv run ruff format --check .
docker build -t subaru-mcp:local .    # image only; see docs/container.md
```

`tests/test_subarulink_contract.py` runs the real `subarulink` package against
canned JSON and asserts that a cached `status` read requests read endpoints only.
`subarulink` is pinned below 0.8 because the extra reads use its private
connection object; that test fails if an upgrade changes it.

Never run live lock, unlock, remote start, horn or lights from tests or
automation. Live smoke tests are cached `status` only. In tests the fake
controller fails any test that reaches a command without opting in.

Never put a VIN, a login, a PIN, a token or a cookie in an issue, a pull
request or a test. Test data uses made-up values.

## API notes

[`docs/mysubaru-api.md`](docs/mysubaru-api.md) records what the MySubaru API
returns for a 2026 Outback: feature codes, every endpoint checked, what is not
available, and the command paths.

## g4 caveats

`subarulink` 0.7.21 is the first release with g4 support and upstream says some
g4 behaviour is still being characterized. If Subaru's reply is missing a field
`subarulink` expects, `status` returns what it could read and sets
`data_freshness.partial`.

## Acknowledgements

- [`G-Two/subarulink`](https://github.com/G-Two/subarulink), which does the
  real work of talking to MySubaru, and the
  [Home Assistant Subaru integration](https://github.com/G-Two/homeassistant-subaru)
  issue tracker for 2026 Outback reports.
- [`alex-savin/go-mysubaru`](https://github.com/alex-savin/go-mysubaru) for
  endpoint paths.
- [`elderibeiro/subaru-starlink-mcp-grokbot`](https://github.com/elderibeiro/subaru-starlink-mcp-grokbot)
  for safety patterns.
- [`albertogeniola/MerossIot`](https://github.com/albertogeniola/MerossIot) for
  the Meross cloud and message format.

Subaru, MySubaru and STARLINK are trademarks of Subaru Corporation.

## License

[MIT](LICENSE).
