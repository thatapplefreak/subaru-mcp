# Run the server in a container

A second way to run subaru-mcp, next to the systemd user unit in `deploy/`.
The image pins the code and its locked dependencies. The tunnel and reverse
proxy stay on the host, or in a later combined Compose stack. This document
does not switch the live service over.

## Choices

| Topic | Choice |
|---|---|
| Base | `python:3.14.11-slim-trixie`, pinned by digest, matching `.python-version`. |
| Install | Multi-stage build. `uv sync --locked --no-dev --no-editable`. |
| User | Non-root `subaru` (uid 10001). Override with `SUBARU_MCP_UID` / `SUBARU_MCP_GID` when bind-mounting host files owned by you. |
| Root filesystem | Read-only, with `/tmp` as tmpfs. State and config are volumes. |
| Secrets | Runtime only: process environment, Compose `env_file`, a mounted `secrets.env`, or Docker secrets. The 1Password CLI is **not** in the image. Resolve `op://` references on the host (`op inject`) or pass plain values. Shipping `op` would put the service-account token in the container and need 1Password at every start. |
| Settings | Same variable names as the systemd unit, from the environment or `env_file`. Path prefix on `SUBARU_MCP_BASE_URL` is unchanged. |
| State | Named volumes `subaru-mcp-state` and `subaru-mcp-config`, or bind mounts of `~/.local/state/subaru-mcp` and `~/.config/subaru-mcp`. Wake budget, device ID, OAuth key, garage records. |
| Listen | systemd stays on `127.0.0.1`. The container sets `SUBARU_MCP_BIND=0.0.0.0` so Docker can publish the port, or a proxy container can reach `subaru-mcp:8765`. Host publish is `127.0.0.1` only. |
| Health | `POST /mcp` with no token must answer `401`. No tool call, no car, no opener. |
| Image publish | CI builds the image on pull requests to `main`. It does not push. |
| Garage LAN | Default: bridge network, outbound HTTP to the opener. Host networking is an optional override for native Linux only, and it conflicts with a proxy container. See below. |

## Build

```sh
docker compose build
# or: docker build -t subaru-mcp:local .
```

## Settings and secrets

Copy [`deploy/container.server.env.example`](../deploy/container.server.env.example)
and a secrets file outside the repo. Point Compose at them:

```sh
export SUBARU_MCP_SERVER_ENV=$HOME/.config/subaru-mcp/container.server.env
export SUBARU_MCP_SECRETS_ENV=$HOME/.config/subaru-mcp/container.secrets.env
```

`container.secrets.env` holds the same keys as `secrets.env`. Prefer resolved
values in the container. To keep 1Password on the host:

```sh
op inject -i ~/.config/subaru-mcp/secrets.env -o ~/.config/subaru-mcp/container.secrets.env
chmod 600 ~/.config/subaru-mcp/container.secrets.env
```

Docker secrets: mount a Compose secret named `secrets.env`, or one secret per
variable (`SUBARU_USERNAME`, `SUBARU_PASSWORD`, …). The entrypoint copies those
into the environment or a mode `0600` file under `/tmp`. Values already in the
environment win.

`subaru-mcp-login`, `subaru-mcp-garage-setup` and `subaru-mcp-set-home` stay
interactive host commands, or one-off `docker compose run` with a TTY, writing
into the same volumes. Keep the device ID: a new one forces MySubaru 2FA again.

## Volumes

| Volume | Container path | Contents |
|---|---|---|
| `subaru-mcp-state` | `/state/subaru-mcp` | Device ID, signing key, OAuth state, wake and command logs, garage device record and activity. |
| `subaru-mcp-config` | `/config/subaru-mcp` | Optional `secrets.env` and `home.json`. |

`XDG_STATE_HOME=/state` and `XDG_CONFIG_HOME=/config`, so the paths match the
host layout under those roots.

To move existing state across, stop the systemd unit first, then either copy
the directories into the named volumes or bind-mount the host paths (uncomment
the bind mounts in `compose.yaml` and run as your uid). Losing the device ID
means registering again.

The wake budget lives in `wake_log.json` on the state volume, so a container
restart does not reset it.

## Network and the reverse proxy

The process listens on `0.0.0.0:8765` inside the container. Two ways to reach it:

1. **Host proxy (today).** Publish `127.0.0.1:8765` (or another free host port
   while systemd still holds 8765). Host nginx keeps proxying to that loopback
   port. Tailscale Funnel is unchanged.
2. **Proxy container (later combined stack).** Attach the proxy to the
   `subaru-mcp` bridge. Do not publish a host port if nothing on the host needs
   it. `proxy_pass http://subaru-mcp:8765/;` after stripping `/subaru`.

In both cases the proxy must pass the public `Host` header. The server still
answers only the public name, `127.0.0.1:8765` and `localhost:8765`. A request
whose `Host` is `subaru-mcp:8765` is refused. Path prefix and `.well-known`
rules are the same as [Sharing one host name](../README.md#sharing-one-host-name).

`compose.yaml` names the service `subaru-mcp`, the network `subaru-mcp`, and
the volumes `subaru-mcp-state` / `subaru-mcp-config`, so a parent stack can
include this file without renaming.

While the live systemd unit is running, do not publish host port 8765.

## Garage LAN access

The LAN door path is outbound signed HTTP to the opener's address
(`POST http://<opener>/config`). It does not listen for inbound LAN traffic
and does not use mDNS.

| Engine | Default bridge | `network_mode: host` |
|---|---|---|
| Docker Desktop on WSL2 (this machine) | Outbound TCP is NAT'd through the host. This is the supported option. Host networking does **not** join the Windows or WSL LAN. | Not useful for the opener. Also drops the container off the Compose bridge, so a proxy container cannot reach `subaru-mcp:8765`. |
| Docker Engine on Linux | Same outbound LAN path, plus the proxy can use the bridge. | Reaches the LAN like the systemd unit, but published ports are ignored and a proxy container on the bridge cannot use the service name. Host nginx on loopback still can, if the process binds `127.0.0.1`. |

Keep the default bridge for a combined stack with leviton-mcp and a proxy
container. `compose.garage-host.yaml` is the Linux-only override; it resets
the Compose network, so it cannot sit next to a proxy container that expects
`http://subaru-mcp:8765`. If the LAN path cannot connect, reads fall back to
the Meross cloud and a command falls back only when the LAN request provably
never left. That fallback is already in the server.

This LAN path was **not** tested against the real opener. After a switchover,
Byron must run one supervised read-only `garage_status` and confirm `source`.

## Run

```sh
# systemd still owns 8765: pick a free loopback port
SUBARU_MCP_PUBLISH_PORT=18765 docker compose up -d
curl -i -X POST -H "Host: 127.0.0.1:8765" http://127.0.0.1:18765/mcp   # 401
```

The `Host` header uses the container port, not the published host port.

Logs: `docker compose logs -f subaru-mcp`. Health: `docker compose ps`.

## Switch over from systemd, and back

Byron does this himself, later. Stop one before starting the other: both want
the same state files and, after switchover, the same loopback port.

**To the container**

1. `systemctl --user stop subaru-mcp` (leave the unit installed).
2. Copy or bind-mount state and config as above. Resolve secrets for the container.
3. Point `SUBARU_MCP_BASE_URL` at the same public URL, including `/subaru` if the proxy uses it.
4. `SUBARU_MCP_PUBLISH_PORT=8765 docker compose up -d` if host nginx still targets `127.0.0.1:8765`.
5. Check `POST` to `/mcp` answers `401`, then sign in from a client.
6. If the garage is enabled, one supervised `garage_status`.

Host nginx and Tailscale stay as they are when the published port is 8765.

**Back to systemd**

1. `docker compose down` (volumes keep state).
2. If state lived only in named volumes, copy it back to `~/.local/state/subaru-mcp` with mode `0700`/`0600`.
3. `systemctl --user start subaru-mcp`.
4. Same `401` check on `127.0.0.1:8765`.

## What this does not do

- It does not publish the image.
- It does not run the tunnel or the reverse proxy.
- It does not build the combined leviton-mcp + subaru-mcp + proxy stack.
- CI builds the image and does not start it against a real account.
