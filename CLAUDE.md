# subaru-mcp

An MCP server that lets the owner's AI assistants read and (carefully) control one Subaru through MySubaru Connected Services. It runs as a service on an always-on Linux or WSL host and is reachable by MCP clients over stdio (locally) and over HTTPS through a tunnel.

This file is the standing brief for AI coding assistants working in this repository. The rules below are not suggestions.

## Vehicle and account facts

- Developed against a 2026 Subaru Outback = **g4 telematics**. MySubaru Connected Services (formerly STARLINK), USA.
- Remote engine start and climate need **Companion+**. Detect what the account supports and return a clean `UNSUPPORTED` instead of failing.
- One vehicle on the account. Tools never take or return a VIN.
- Assume the car is driven irregularly. Protecting the 12V battery matters more than fresh data.

## Stack

- Python **3.14+** managed with `uv` (`subarulink` 0.7.21+ requires 3.14).
- `subarulink` >= 0.7.21 (G-Two). First g4 support; some g4 functions are still being characterized, so read its changelog and `DEVELOPERS.md` before relying on a call.
- FastMCP, **streamable HTTP** transport, with a stdio entry point for local use.
- Verify current versions and APIs against the docs before writing code; don't trust memory for library details.

## Remote access and auth (non-negotiable)

- Remote MCP clients reach the server from the internet, so it needs a public **HTTPS** URL from a tunnel (Tailscale Funnel by default).
- **Never expose the server without auth.** It can unlock a car.
- OAuth 2.1 for MCP clients, through an OAuth proxy to GitHub that allows only the one configured GitHub account, matched by numeric ID and login.
- Bind the app to localhost; only the tunnel faces the internet. A container may set `SUBARU_MCP_BIND=0.0.0.0` so Docker can publish that port on the host's loopback, or a proxy on the same Docker network can reach it.
- The base URL may carry a path prefix, for a reverse proxy that shares one host name between servers and strips the prefix before forwarding (README, "Sharing one host name"). The address clients use is the base URL plus `/mcp`.

## Secrets

- MySubaru username, password and PIN come from the **1Password CLI** (`op run` / `op read`) at process start. Fallback: an env file outside the repo with mode 0600.
- Never put secrets, the VIN, tokens or cookies in the repo, argv, logs, tool arguments, tool results or error messages. Scrub them from exceptions.
- Never put anything that identifies the owner's deployment in the repo: hostnames, tunnel URLs, account IDs, locations, real vehicle data. Test data is made up.
- Persist the generated device ID outside the repo (mode 0600).
- First-run 2FA happens in a separate interactive login script, never inside a tool call.

## Tools

Reads:
- `status`: cached snapshot from Subaru's servers. Does **not** wake the car. Default for every question.
- `refresh_status` and `locate`: wake the telematics unit. **Drain the 12V battery.** Enforce a wake budget (a cooldown plus a daily cap) and say when data was last updated.
- `fuel`, `tire_pressure`, `odometer`, `lock_status` (g4), `list_climate_presets`, `capabilities`, `maintenance`, `software_updates`, `remote_activity`, `valet_and_alerts`.

Controls (disabled unless `SUBARU_ENABLE_CONTROLS=true`; unlock behind its own flag):
- `lock`, `unlock`, `remote_start(preset_name)`, `remote_stop`, `horn`, `lights`, `save_climate_preset`, `delete_climate_preset`.
- Mark them destructive in tool annotations so clients prompt before running.
- `remote_start` requires an exact (case-insensitive) preset name match; on a mismatch, stop and list real names. Never substitute.
- Report success only when `subarulink` confirms it. Never retry a command.
- No generic "execute" or raw API tool.
- Do not add a command whose request format has not been verified. Sending a guessed body to a real car is not acceptable.

## Garage door (optional module)

- `subaru_mcp.garage`: one Meross MSG100 opener, one door. Loaded only when `MEROSS_ENABLE=true`; `garage_open` and `garage_close` need `MEROSS_ENABLE_CONTROLS=true` too. Spec: `docs/meross-garage.md`.
- LAN first, Meross cloud second. A command may fall back to the cloud only when the LAN request provably never reached the opener. Never use `meross-iot`'s `LAN_HTTP_FIRST`: it resends over MQTT after any error.
- Check the door state first and send nothing if it is already there. Success only when the door sensor confirms. Never resend.
- The LAN message format is copied from `meross-iot` and pinned by `tests/test_garage_contract.py`. Do not add another request namespace without verifying it the same way.
- Never open or close the real door from automation or tests. Live checks: read-only `garage_status`, only when the owner asks.

## Testing

- Unit tests use mocks only. No live network in CI.
- **Never** run live lock, unlock, remote start, horn or lights from automation or tests. The owner runs those manually.
- Live smoke tests: read-only, cached `status` only, unless the owner asks.

## Deployment

- Runs as a systemd user service (`deploy/subaru-mcp.service`). Restart on failure; logs to journald with secrets scrubbed.
- A container image (`Dockerfile`, `compose.yaml`, `docs/container.md`) is an alternative. Same settings names, state on a volume, secrets at runtime, port published on localhost only unless a proxy container shares the Compose network.
- The tunnel runs separately from the service.
- Machine-specific settings live in `~/.config/subaru-mcp/`, never in the repo.

## References

- G-Two/subarulink: https://github.com/G-Two/subarulink
- elderibeiro/subaru-starlink-mcp-grokbot (MIT, g2-only): safety patterns. https://github.com/elderibeiro/subaru-starlink-mcp-grokbot
- Home Assistant Subaru docs (12V drain notes): https://www.home-assistant.io/integrations/subaru/
- `docs/mysubaru-api.md`: what the API returns for this car.

## Working with the owner

- Direct, short answers; bulleted lists; no long preambles.
- Ask questions one at a time.
- Ask before anything that touches the real car.

## Agent skills

### Issue tracker

Issues live in this repo's GitHub Issues, managed with the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

The five default triage labels: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: one `GLOSSARY.md` at the repo root, and decision records in `docs/adr/`. See `docs/agents/domain.md`.
