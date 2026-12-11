# Meross garage door module

Requirements agreed with the owner on 2026-12-11, and how the code meets them.
This is the spec the `subaru_mcp.garage` package is reviewed against.

## Hardware

- One Meross **MSG100**, hardware version 4, controlling **one door**.
- No tool takes a door argument, the same way no Subaru tool takes a VIN.

## Shape

- A separate package, `subaru_mcp.garage`, inside this server. It is loaded only
  when `MEROSS_ENABLE=true`. Same process, OAuth, tunnel and systemd unit as the
  car tools.
- With the flag off, nothing Meross-related is imported, started or listed.

## Tools

| Tool | Flag | Annotations |
|---|---|---|
| `garage_status` | `MEROSS_ENABLE` | read-only |
| `garage_activity` | `MEROSS_ENABLE` | read-only |
| `garage_open` | `MEROSS_ENABLE_CONTROLS` (plus `MEROSS_ENABLE`) | destructive |
| `garage_close` | `MEROSS_ENABLE_CONTROLS` (plus `MEROSS_ENABLE`) | destructive |

The garage flags are independent of the Subaru flags.

### `garage_status`

Reads live every time: no cache and no budget (there is no battery to protect).
Returns:

- `door`: `closed`, `open` or `unknown`. The MSG100 has one sensor, so `open`
  means "not closed": partly open counts as open.
- `online`: whether the opener is connected.
- `checked_at`: when this reading was taken.
- `last_changed`: when the door last moved, only if the device reports it.
- `source`: `local` or `cloud`, whichever answered.

No IP, MAC, UUID or key appears in any tool result.

### `garage_open` / `garage_close`

1. Read the door state first (local, then cloud). If it cannot be read, or the
   opener is offline, nothing is sent.
2. If the door is already in the target state, return `already` without sending.
3. Charge the command budget, then send the command **once**.
4. Watch the sensor for up to 60 seconds. Success only when it reports the
   target state. Otherwise `[UNCONFIRMED]` with the last known state. Never resend.

A command that may have reached the opener but got no acknowledgement still
counts as confirmed if the sensor then reports the target state.

### `garage_activity`

Recent entries, newest first, from a log kept on this machine:

- every `garage_open` / `garage_close` call: pre-check state, whether a command
  was sent, the path (`local`/`cloud`), and the outcome;
- every door movement seen over Meross's MQTT push while connected, whatever
  caused it (wall button, remote, Meross app, this server);
- `monitoring_started` / `monitoring_stopped` markers, so gaps in coverage are
  explicit. Between a stop and the next start the door may have moved unseen.
  After a gap, the first reading says whether the door changed during it.

Kept for 90 days by default.

## Transport: hybrid

- **Local first**: signed HTTP to the opener on the LAN, `POST http://<ip>/config`,
  with the message format, signature and (when the firmware asks for it)
  encryption copied from `meross-iot` and checked against it by contract tests.
- **Cloud**: `meross-iot` over Meross's MQTT broker, always `MQTT_ONLY`. The
  library's own `LAN_HTTP_FIRST` mode is not used: it retries over MQTT after
  *any* local error, including a timeout after the opener may already have
  acted, which would send a command twice.
- **Reads** fall back to the cloud on any local failure.
- **Commands** fall back to the cloud **only** when the local request provably
  never reached the opener (no route, connection refused, connect timeout, or the
  local path was already unusable at the pre-check). Any failure after the
  request was sent is `[UNCONFIRMED]` and nothing is resent.
- Each local response must carry a valid signature for the account key, come
  from the opener's device ID and answer the message that was sent. Otherwise the
  local path is treated as unusable.

## Finding the opener

The opener's LAN IP comes from the cloud (`Appliance.System.All` →
`firmware.innerIp`) at startup and on every cloud read. That includes the read
that follows a local failure. It is cached with the rest of the device record.

## Secrets and state

- `MEROSS_EMAIL` and `MEROSS_PASSWORD` come from the environment or the private
  env file, usually as `op://` references, exactly like the MySubaru secrets.
  The account has no 2FA. If Meross asks for an MFA code, the server reports
  `AUTH_FAILURE` and does not retry.
- The device record (device ID, account key, MAC, LAN IP, encryption flag,
  channel, MQTT host) is cached at mode 0600 in the state directory
  (`~/.local/state/subaru-mcp/meross_device.json`), next to the Subaru device ID.
  Local control keeps working through a cloud outage, including across restarts.
- `uv run subaru-mcp-garage-setup` does the first login, finds the opener, caches
  the record and prints the model and the door state. It never moves the door.
- The email, password, token, key, device ID, MAC and IP are registered with the
  log scrubber. `meross_iot`'s own loggers are capped at CRITICAL: its DEBUG
  output contains the token and login parameters, and its ERROR lines print raw
  device messages.

## Budget

Cooldown of 20 seconds between door commands and 30 commands per rolling 24
hours, both persisted. `MEROSS_COMMAND_COOLDOWN_SECONDS` and
`MEROSS_COMMAND_DAILY_CAP` override them. Status and activity are unlimited.

## Audit

Each command writes one journald line and one `garage_activity` entry. Neither
contains an IP, MAC, device ID, key or account detail.

## Testing

- Unit tests use mocks only. CI has no network.
- Live checks: read-only `garage_status` only, and only after asking the owner.
- `garage_open` and `garage_close` are never run by automation or tests. The
  owner runs them by hand.

## Not yet verified on the real opener

These come from the library and community documentation, not this unit:

- that MSG100 HW v4 answers signed local HTTP, and whether it uses encryption;
- that its local responses carry `from: /appliance/<uuid>/publish` and a valid
  signature (if not, every local read fails closed and `source` is `cloud`);
- that it pushes `Appliance.GarageDoor.State` events over MQTT;
- whether its `System.All` digest includes a last-changed time.

The first live `garage_status` (with the owner's go-ahead) answers the first
three: `source: local` means the local path passed every check.
