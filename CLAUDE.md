# subaru-mcp

A personal MCP server that lets Byron's AI assistants read and (carefully) control his 2026 Subaru Outback Touring through MySubaru Connected Services. It runs on **cleveland** (always-on Windows PC, WSL) and is reachable by the Claude app on phone and desktop, as well as Claude Code.

## Vehicle and account facts

- 2026 Subaru Outback Touring = **g4 telematics**. MySubaru Connected Services (formerly STARLINK), USA.
- Plan tier is not confirmed yet. Remote engine start and climate need **Companion+**. Detect what the account supports and return a clean `UNSUPPORTED` instead of failing.
- One vehicle on the account. Tools never take or return a VIN.
- The car is driven irregularly (low mileage). Protecting the 12V battery matters more than fresh data.

## Stack

- Python **3.14+** managed with `uv` (`subarulink` 0.7.21+ requires 3.14).
- `subarulink` >= 0.7.21 (G-Two). First g4 support; some g4 functions are still being characterized, so read its changelog and `DEVELOPERS.md` before relying on a call.
- MCP Python SDK or FastMCP, **streamable HTTP** transport. Keep a stdio entry point for local testing in Claude Code.
- Verify current versions and APIs against the docs before writing code; don't trust memory for library details.

## Remote access and auth (non-negotiable)

- Claude app connectors reach the server from the internet, so it needs a public **HTTPS** URL. Default: **Tailscale Funnel** (no domain needed). Alternative: Cloudflare Tunnel. Confirm with Byron before picking.
- **Never expose the server without auth.** It can unlock a car.
- OAuth 2.1 for MCP clients. Preferred approach: an OAuth proxy to GitHub (for example FastMCP's GitHub provider) that allows only GitHub user `thatapplefreak`. Check the current MCP auth spec and library docs first.
- Bind the app to localhost; only the tunnel faces the internet.

## Secrets

- MySubaru username, password and PIN come from the **1Password CLI** (`op run` / `op read`) at process start. Fallback: an env file outside the repo with mode 0600.
- Never put secrets, the VIN, tokens or cookies in the repo, argv, logs, tool arguments, tool results or error messages. Scrub them from exceptions.
- Persist the generated device ID outside the repo (mode 0600).
- First-run 2FA happens in a separate interactive login script, never inside a tool call.

## Tools

Reads:
- `status`: cached snapshot from Subaru's servers. Does **not** wake the car. Default for every question.
- `refresh_status` and `locate`: wake the telematics unit. **Drain the 12V battery.** Enforce a wake budget (for example a cooldown plus a daily cap) and say when data was last updated.
- `fuel`, `tire_pressure`, `odometer`, `lock_status` (g4), `list_climate_presets`.

Controls (disabled unless `SUBARU_ENABLE_CONTROLS=true`; unlock behind its own flag):
- `lock`, `unlock`, `remote_start(preset_name)`, `remote_stop`, `horn`, `lights`.
- Mark them destructive in tool annotations so clients prompt before running.
- `remote_start` requires an exact (case-insensitive) preset name match; on a mismatch, stop and list real names. Never substitute.
- Report success only when `subarulink` confirms it.
- No generic "execute" or raw API tool.

## Testing

- Unit tests use mocks only. No live network in CI.
- **Never** run live lock, unlock, remote start, horn or lights from automation or tests. Byron runs those manually.
- Live smoke tests: read-only, cached `status` only, unless Byron asks.

## Running on cleveland

- Runs inside WSL as a systemd service (enable systemd in `/etc/wsl.conf` if needed). Restart on failure; logs to journald with secrets scrubbed.
- The tunnel runs as its own service.

## Milestones

1. Scaffold, login/2FA script, read-only tools over stdio; test in Claude Code on cleveland.
2. Streamable HTTP + OAuth + tunnel; add as a custom connector in the Claude app.
3. Controls behind flags.
4. Hardening: wake budget, scrubbed logging, service restart, a short runbook in README.

## References

- G-Two/subarulink: https://github.com/G-Two/subarulink
- elderibeiro/subaru-starlink-mcp-grokbot (MIT, g2-only): borrow its safety patterns, not its Grok wrapper. https://github.com/elderibeiro/subaru-starlink-mcp-grokbot
- toyota-mcp: example of a remote MCP with its own OAuth over HTTPS. https://pypi.org/project/toyota-mcp/
- Home Assistant Subaru docs (12V drain notes): https://www.home-assistant.io/integrations/subaru/

## Working with Byron

- Direct, short answers; bulleted lists; no long preambles.
- Ask questions one at a time.
- Ask before anything that touches the real car.
