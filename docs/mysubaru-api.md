# MySubaru API notes (2026 Outback, g4)

What the MySubaru mobile API returns for one 2026 Outback (USA, Companion+),
checked on 2026-12-03 with `subarulink` 0.7.21 against API version `g2v33`.
Subaru publishes no API, so all of this can change without notice, and another
model, year or plan may answer differently.

Sources:

- **Live**: read-only GETs against a real account. No command was sent and the
  car was not woken while the endpoints were surveyed. The account's activity log
  showed zero remote events afterwards.
- **`subarulink`** source and `DEVELOPERS.md`.
- **`alex-savin/go-mysubaru`**: about 100 endpoint paths taken from the MySubaru
  Android app. Its paths are useful; several of its response shapes are guesses
  and did not match what the server returned.
- **`G-Two/homeassistant-subaru` issues** #158, #164, #180 for 2026 Outback reports.

## How the API is laid out

- Base: `https://mobileapi.prod.subarucs.com/g2v33`. g3 and g4 cars use the `g2` paths.
- Session cookie from `login.json`, then `selectVehicle.json` to choose the car.
- Reads of Subaru's servers are GETs. Commands are POSTs to `.../execute.json`
  carrying the PIN, answered with a `serviceRequestId` that is polled until
  `remoteServiceState` is `finished`.
- Two "execute" paths are reads despite the name: `condition/execute.json` and
  `locate/execute.json` return the last values Subaru has stored.

## Sessions expire sooner than subarulink assumes

Measured on 2026-12-08 with sessions that were logged in and then left unused:

| Left unused for | A request on that session |
|---|---|
| 10 and 20 minutes | Answered |
| 35 minutes | `HTTP 401` |
| No cookie at all | `HTTP 500` |

`subarulink` 0.7.21 logs in again only after four hours. In between it relies on
`validate_session`, but `validateSession.json` also answers an expired cookie
with `HTTP 401`, which `subarulink` raises as an error instead of logging in.
So from about half an hour to four hours after the last login, every call
failed. `Controller.remote_start` is worse off: its first request (saving the
quick-start preset) is sent with no session check at all, so it failed even
after four hours.

Dropping the cookie first (`reset_session`) and then calling `validate_session`
logs in cleanly. `MySubaruSession._ensure_session` (`session.py`) does that before any operation whose
session is more than five minutes old. A client that polls every few minutes
never lets a session go unused, which may be why this is not widely reported.

## What the car advertises

`selectVehicle.json` returns 48 feature codes. Those with an established meaning:

| Code | Meaning | Source |
|---|---|---|
| `g4` | Telematics generation | subarulink |
| `RES` | Remote engine start | subarulink |
| `RCC`, `RESCC` | Remote climate control | name, plus presets work |
| `RHSF` | Heated front seats on remote start | subarulink |
| `RVFS` | Ventilated front seats on remote start | subarulink |
| `RPOI` | Send a destination to the navigation | endpoint name `sendPoi` |
| `VALET`, `VALET_SETTINGS` | Valet mode | live valet endpoints answer |
| `WDWSTAT`, `PWAAADWWAP` | Window status | subarulink |
| `MOONSTAT`, `PANPM-TUIRWAOC` | Moonroof status | subarulink |
| `TPMS_MIL` and 18 other `*_MIL` | Warning systems reported (see below) | live |
| `TIF_35`, `TIR_33` | Recommended tire pressure, front and rear | subarulink |

Inferred from the name only, not confirmed: `RTGU` (tailgate unlock), `RHSB`
(rear heated seats), `TLD` (trip log), `RVCCRFSH` (vehicle condition refresh),
`RPOIA`, `ACCS`. Hardware and package markers: `T26DCM`, `CP25HHU`, `SXM360L`,
`CLOUD_NAVI`, `VOICE_ASSIST`, `EYESIGHT`, `PKG_COMPANION`, `PKG_COMPANION_PLUS`,
`PKG_NAVIGATOR`.

`DOOR_LU_STAT` is **absent**, yet lock status is reported. subarulink treats that
as "unofficially supported" and warns it may read `UNKNOWN` after a remote lock
or unlock. Not yet checked: no lock or unlock has been sent from this project.

Plan: `subscriptionFeatures` = `COMPANION`, `Retail4`, `COMPANION_PLUS`.

## Read endpoints

### Used through subarulink (`status` and friends)

| Path | Gives |
|---|---|
| `/vehicleStatus.json` | Odometer, fuel %, range, average mpg, tire pressures, door and lock states, windows, ignition, position, report time |
| `/service/g2/condition/execute.json` | Doors, locks, windows, report time. **Its odometer, range and tire numbers were stale** (the odometer was well behind the true reading), so only its door, lock and window fields are trusted |
| `/service/g2/locate/execute.json` | Last position with its own timestamp |
| `/vehicleHealth.json` | 19 warning systems, each on or off |
| `/service/g2/climatePresetSettings/fetch.json` | Built-in climate presets |
| `/service/g2/remoteEngineStartSettings/fetch.json` | User climate presets (none yet) |

Fuel level: subarulink 0.7.21 on PyPI reads it from the condition reply; upstream
has since moved to `vehicleStatus.json` as more reliable. This server overrides
it from `vehicleStatus.json`.

Warning systems reported: ABS, transmission oil temperature, AWD, blind-spot and
rear cross-traffic, check engine, brake-force distribution, engine oil level,
power steering, parking brake, EyeSight, auto start-stop, oil pressure, reverse
automatic braking, steering-responsive headlights, airbag, telematics, tire
pressure, vehicle dynamics control, washer fluid.

### Added by this server (`extras.py`), verified live

| Path | Tool | Gives |
|---|---|---|
| `/maintenanceSchedule.json` | `maintenance` | Normal and severe schedules, each service with its work list; current mileage |
| `/serviceHistory.json` | `maintenance` | Dealer service records |
| `/otaCampaigns.json` | `software_updates` | Over-the-air update campaigns and install status |
| `/usageReport.json` | `remote_activity` | Remote actions this month by type: lock, unlock, engine start and stop, horn and lights, locate, alerts, valet, trip logs |
| `/vehicle/valet/status.json` | `valet_and_alerts` | `NO_RECORDS` when valet was never used |
| `/service/g2/getValetCustomSettings/fetch.json` | `valet_and_alerts` | Valet speed limit and ignition notification settings |
| `/service/g2/geoFence/fetch.json` | `valet_and_alerts` | Boundary alert (none set) |
| `/service/g2/speedFence/fetch.json` | `valet_and_alerts` | Speed alert (none set) |
| `/service/g2/curfew/fetch.json` | `valet_and_alerts` | Curfew alert (none set) |

The populated shapes of alerts and valet status have not been seen, so those are
passed through with identifiers removed. A populated activity entry has: event,
start and end times, `status` (`Successful` or `Failed`), `initiator`,
`failureReason` (for example `NegativeAcknowledge`) and `serviceMessageName`. It
also carries account IDs, the car's SIM and phone number (`iccId`, `msisdn`) and
event IDs built from the VIN, all of which are removed.

### Answered, not used yet

| Path | Result |
|---|---|
| `/service/g2/remoteEngineQuickStartSettings/fetch.json` | The quick-start climate preset (one preset as a JSON string) |
| `/display/trips.json` | Empty: trip logging has never been started |
| `/retrieve/favorite/pois.json` | Empty favorites list |
| `/maintenanceScheduleIntervals.json` | List of interval mileages |
| `/service/g2/valetCustomSettings/fetch.json` | `null` |

### Did not work as documented elsewhere

| Path | Result |
|---|---|
| `/recallsByVin.json`, `/warninglights.json` | `"may not be empty"`: needs a parameter other than `vin` |
| `/retrieve/tripExpirationDate.json`, `/retrieveAll/journals.json` | `success: false` (no trip data) |
| `/appStatus.json` | 404 |
| `/notificationPreferencesGen2.json` | 500 |

Not probed on purpose: profile, authorized users, emergency contacts, dealer,
appointments, roadside assistance, token and `/micro/` endpoints.

## Not available anywhere checked

- 12V battery voltage
- Oil life percentage (only oil level and oil pressure warnings)
- Trip A / Trip B (open upstream request, HA issue #180)
- Live speed or heading (fields exist, both `null` when parked)

## Commands

The paths and notes below are from source code. All car commands need the PIN
and wake the car.

Run live so far, each once, on 2026-12-03: `refresh_status`, `remote_start` and
`remote_stop`. All three were confirmed by the car (the start after 43 seconds,
the stop after 5). Nothing else in the table has been sent to a car.

### Implemented in `controls.py`, through subarulink

| Tool | Path | Notes |
|---|---|---|
| `lock` | `/service/g2/lock/execute.json` | |
| `unlock` | `/service/g2/unlock/execute.json` | `unlockDoorType`: all doors, driver door, or tailgate. Tailgate support on this car is unconfirmed |
| `horn` | `/service/g2/hornLights/execute.json`, `stop.json` | |
| `lights` | `/service/g2/lightsOnly/execute.json`, `stop.json` | |
| `remote_start` | `/service/g2/engineStart/execute.json` | subarulink first saves the preset as the quick-start preset, then sends the start |
| `remote_stop` | `/service/g2/engineStop/execute.json` | |
| `save_climate_preset`, `delete_climate_preset` | `/service/g2/remoteEngineStartSettings/save.json` | Account write, not a car command. Up to 4 user presets. subarulink's validator rejects seat-cooling values, and cannot save an empty list |
| `refresh_status`, `locate` | `/service/g2/vehicleStatus/execute.json` | Wake only; behind the wake budget |

### Not implemented: request format unverified

subarulink has no code for these. go-mysubaru does, but its valet settings
structure does not match what the server returns (`notifyOnIgnOnAndOff` and
`speedFence.maxSpeedMPS`, against its `enabled`/`speedLimit`/`geoFenceOn`), so
its request bodies cannot be trusted either. Sending a guessed body to a real
car is not acceptable; these need the format confirmed first.

| Action | Path |
|---|---|
| Valet mode on/off, settings | `/service/g2/valetMode/execute.json`, `saveValetCustomSettings/execute.json` |
| Boundary, speed, curfew alerts | `/service/g2/geoFence|speedFence|curfew/save.json` and `execute.json` |
| Send destination to navigation | `/service/g2/sendPoi/execute.json` |
| Trip log start/stop | `/service/g2/triplogCommand/execute.json` |

Ways to confirm a format: read it out of the MySubaru Android app's JavaScript
bundle, or capture the app's own requests through a proxy while using each
feature once.

### Known g4 problem with remote start

HA issue #164 (open): on 2026 Outbacks the engine starts but the API often
reports failure, with `NegativeAcknowledge:ignitionIsOn`, `TimeframePassed:null`
or no completion message. Lock and lights were reported fine. A `remote_start`
tool must therefore treat an unconfirmed result as "unknown, check status", never
retry on its own, and never claim the start failed. The one live start from this
project was reported as a success, so the failure is not seen every time.

Without a PIN, commands fail with `SXM40012` (HA issue #158).
