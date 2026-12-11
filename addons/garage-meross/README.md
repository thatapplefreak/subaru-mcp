# subaru-mcp-garage-meross

An optional [subaru-mcp](../../README.md) add-on for a Meross smart garage door
opener (MSG100/MSG200), through Meross's cloud with the unofficial
[`meross-iot`](https://github.com/albertogeniola/MerossIot) library. Its tools
appear on the same server and endpoint as the car tools.

| Tool | |
|---|---|
| `garage_status` | Open, closed or unknown, as the opener reports now. |
| `garage_open`, `garage_close` | Move the door and wait for the opener to confirm. Marked destructive. |
| `leave_for_daycare` | Opens the garage, waits until it **reports open**, then remote starts the car once. Needs car controls and `GARAGE_DEPARTURE_PRESET`. |

## Safety

- The car is never started unless the opener reports the door open within 45
  seconds. Any Meross error, an unknown state or a timeout stops first:
  `[GARAGE_NOT_OPEN] ... The car was NOT started.`
- The preset and the car's command budget are checked before the door moves, so
  a bad setup does not leave the garage open for nothing.
- Remote start goes through the core's `Controls`: exact preset match, command
  budget, never retried, `[UNCONFIRMED]` means the engine may be running.
- For 15 minutes after a start from here, `garage_close` refuses unless the
  caller passes `car_is_outside=true`.

## Setup

1. Add the opener in the **Meross app** (pairing only through Apple Home does not
   put it on the Meross cloud).
2. Install: `uv sync --all-packages` in the repository (plain `uv sync` removes
   add-ons).
3. Secrets, in `~/.config/subaru-mcp/secrets.env` (plain values or `op://`
   references): `MEROSS_EMAIL`, `MEROSS_PASSWORD`.
4. Settings, in `~/.config/subaru-mcp/server.env`:
   - `SUBARU_MCP_ADDONS=garage_meross`
   - `GARAGE_DEPARTURE_PRESET=<exact climate preset name>` (from `list_climate_presets`)
   - `SUBARU_ENABLE_CONTROLS=true` (needed for `leave_for_daycare` only)
   - Optional: `MEROSS_API_BASE` (default `https://iotx-us.meross.com`),
     `MEROSS_GARAGE_NAME` if the account has more than one opener.
5. `systemctl --user restart subaru-mcp`.

Unofficial: a change on Meross's side can break it. When it does, the tools fail
with `[SERVICE_UNAVAILABLE]` and `leave_for_daycare` does not start the car.
