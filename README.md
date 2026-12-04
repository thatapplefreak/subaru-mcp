# subaru-mcp

Personal MCP server for a 2026 Subaru Outback (g4 telematics) through MySubaru
Connected Services, built on [`subarulink`](https://github.com/G-Two/subarulink)
and [FastMCP](https://gofastmcp.com).

**Status:** read tools and flag-gated controls, over stdio or over HTTP with
GitHub sign-in. Controls are off by default and **have never been run against
the car**: they are tested with mocks only, and the first live run of each is a
manual step. HTTP mode has been run on loopback only; it has not yet been
reached through a tunnel or added to the Claude app.

## Setup

```sh
uv sync
```

### 1. Secrets

The server needs `SUBARU_USERNAME`, `SUBARU_PASSWORD` and `SUBARU_PIN` when it
first connects. They live in 1Password and are fetched with `op read`, using a
**service account** so the server can start unattended.

`~/.config/subaru-mcp/secrets.env` (or the path in `SUBARU_MCP_ENV_FILE`) holds
the service account token and three references, never the MySubaru values:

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
- Plain values instead of `op://` references work too, as a fallback without
  1Password.

`SUBARU_PIN` is optional. Without it cached reads work and waking the car does not.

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

### 3. Use it from Claude Code

`.mcp.json` registers the stdio server as `subaru`. Start Claude Code in this
directory and approve the server. With `op run`, change the command in
`.mcp.json` accordingly.

### 4. Use it from the Claude apps (HTTP mode)

```
Claude app ──https──> Tailscale Funnel ──http──> 127.0.0.1:8765 (this server, in WSL)
                                                   └─ sign-in ──> GitHub OAuth app
```

The server always listens on `127.0.0.1`; that is not configurable. It refuses
to start in HTTP mode unless the public URL, the allowed GitHub account and the
OAuth app secrets are all present.

**Who gets in.** One GitHub account, matched by numeric ID *and* login, checked
at sign-in and again on every request. A signed-in client can only be sent back
to Claude's own callback URLs or to a loopback port (Claude Code), so a crafted
sign-in link cannot deliver a token elsewhere.

Settings (`~/.config/subaru-mcp/server.env`, no secrets):

| Variable | |
|---|---|
| `SUBARU_MCP_BASE_URL` | The Funnel URL, `https://<machine>.<tailnet>.ts.net`. No path. |
| `SUBARU_MCP_PORT` | Loopback port. Default `8765`. |
| `SUBARU_MCP_GITHUB_LOGIN`, `SUBARU_MCP_GITHUB_USER_ID` | The allowed account. `gh api user --jq .id` prints the ID. |

Secrets (`secrets.env`, as `op://` references): `SUBARU_MCP_GITHUB_CLIENT_ID`,
`SUBARU_MCP_GITHUB_CLIENT_SECRET`. The key that signs this server's own tokens
is generated on first start in `~/.local/state/subaru-mcp/oauth_signing_key`.

Setup:

1. **GitHub OAuth app.** github.com > Settings > Developer settings > OAuth Apps >
   New. Homepage URL: the base URL. Authorization callback URL:
   `<base URL>/auth/callback`. Store the client ID and a new client secret in
   1Password where the two references point.
2. **Service.** Link and start the unit. It is a symlink, so the copy in the repo
   stays the one in use:

   ```sh
   systemctl --user link ~/code/subaru-mcp/deploy/subaru-mcp.service
   systemctl --user enable --now subaru-mcp
   curl -i -X POST http://127.0.0.1:8765/mcp    # must answer 401
   ```

   After editing the unit file: `systemctl --user daemon-reload && systemctl --user restart subaru-mcp`.
   After changing the code: `systemctl --user restart subaru-mcp`.
3. **Tunnel.** In the Tailscale admin console enable HTTPS certificates and
   Funnel for this machine, then on Windows: `tailscale funnel --bg 8765`.
   Do this last: it is the step that makes the server reachable from the internet.
4. **Claude.** Settings > Connectors > Add custom connector, URL
   `<base URL>/mcp`. Sign in with GitHub when prompted.

To cut off access at once: `tailscale funnel reset`, or stop the service.

#### Other clients (Grok Bot and others)

Who may sign in never changes: the one GitHub account. What differs per client
is the address sign-in returns to, and only listed addresses are accepted.

| Setting (in `server.env`) | Effect |
|---|---|
| `SUBARU_MCP_ALLOW_GROKBOT=true` | Accepts Grok Bot's two callback addresses. |
| `SUBARU_MCP_EXTRA_REDIRECT_URIS=` | Exact callback URLs for any other client, comma-separated. Wildcards, credentials and non-local `http` are refused at start. |

Restart the service after changing either.

Grok Bot: add a custom MCP server with the same URL, `<base URL>/mcp`, then sign
in with GitHub when it asks. Three things to know:

- xAI publishes no list of Grok Bot's callback addresses. The two used here come
  from Grok Bot forum threads. If sign-in is refused with a "redirect URI is not
  allowed" message, put the address from that message in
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

Every result carries `data_freshness`: when the car last reported and how old
that is. Errors are `[CODE] message`, for example `[UNSUPPORTED]`,
`[WAKE_BUDGET]`, `[DEVICE_2FA_REQUIRED]`, `[AUTH_FAILURE]`.

No tool takes or returns a VIN.

### Controls (off by default)

| Flag | Effect |
|---|---|
| `SUBARU_ENABLE_CONTROLS=true` | Adds `lock`, `remote_start`, `remote_stop`, `horn`, `lights`, `save_climate_preset`, `delete_climate_preset`. |
| `SUBARU_ENABLE_UNLOCK=true` | With the flag above, also adds `unlock` (all doors, driver's door, or tailgate). Does nothing alone. |

Only the literal word `true` enables a flag. Without it the tools are not
registered at all, so clients cannot see or call them.

- Every control is marked destructive, so clients ask before running it.
- Success is reported only when the car confirms. Otherwise the result is
  `[UNCONFIRMED]` and the command is never retried.
- `remote_start(preset_name)` needs an exact preset name (case ignored). On a
  mismatch nothing is sent and the real names are listed.
- **2026 Outback quirk:** remote start often starts the engine while MySubaru
  reports failure. The error says so and tells the client not to resend.
- Commands have their own budget: `SUBARU_COMMAND_COOLDOWN_SECONDS` (default 30,
  minimum 10) and `SUBARU_COMMAND_DAILY_CAP` (default 20), logged in
  `~/.local/state/subaru-mcp/command_log.json`.
- Preset edits change the MySubaru account only. They do not wake the car. Seat
  cooling can only be set in the MySubaru app.
- Not implemented: valet mode, boundary/speed/curfew alerts, send-destination and
  trip logging. `subarulink` has no code for them and their request formats are
  unverified. See `docs/mysubaru-api.md`.

### Wake budget

Defaults: at most one wake every 2 hours and 3 per rolling 24 hours, stored in
`~/.local/state/subaru-mcp/wake_log.json` so restarts do not reset it. An attempt
is charged when it is sent, even if the car never answers.

| Variable | Default | |
|---|---|---|
| `SUBARU_WAKE_COOLDOWN_MINUTES` | `120` | Minimum 5. |
| `SUBARU_WAKE_DAILY_CAP` | `3` | `0` disables waking. |

## Safety properties

- Exception text from `subarulink` is never forwarded: it can contain raw API
  responses, the VIN and the PIN. Clients get a fixed message per error code.
- Every log record is scrubbed (VIN, PIN, credentials, tokens, cookies), and
  `subarulink` logging is held at WARNING because its DEBUG output prints the PIN.
- A rejected password is not retried until restart, to avoid locking the account.
- 2FA only happens in `subaru-mcp-login`, never inside a tool call.

## Development

```sh
uv run subaru-mcp                     # stdio
uv run subaru-mcp --transport http    # loopback HTTP; needs the settings above
uv run pytest        # mocks only; a fixture blocks real network connections
uv run ruff check . && uv run ruff format --check .
```

`tests/test_subarulink_contract.py` runs the real `subarulink` package against
canned JSON and asserts that a cached `status` read requests read endpoints only.

Never run live lock, unlock, remote start, horn or lights from tests or
automation. Live smoke tests are cached `status` only. In tests the fake
controller fails any test that reaches a command without opting in.

## API notes

[`docs/mysubaru-api.md`](docs/mysubaru-api.md) records what the MySubaru API
returns for this car: feature codes, every endpoint checked, what is not
available, and the command paths for milestone 3.

## g4 caveats

`subarulink` 0.7.21 is the first release with g4 support and upstream says some
g4 behaviour is still being characterized. If Subaru's reply is missing a field
`subarulink` expects, `status` returns what it could read and sets
`data_freshness.partial`.
