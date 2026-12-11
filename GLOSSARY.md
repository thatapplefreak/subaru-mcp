# subaru-mcp

An MCP server that lets the owner's AI assistants read and carefully control one Subaru, and optionally one garage door.

## Car

**MySubaru session**:
The one logged-in connection to MySubaru Connected Services that every read and command goes through. It is trusted for a few minutes at a time.
_Avoid_: connection, controller, login

**Snapshot**:
The car's state as Subaru's servers last cached it: fuel, odometer, tires, doors, windows, locks, location, warning lights, and when the car reported it.
_Avoid_: status data, vehicle info

**Wake**:
A request that makes the car's telematics unit report fresh data. It draws on the 12V battery.
_Avoid_: refresh call, update, poll

**Command**:
A request that makes the car or the garage door do something physical, such as lock, start or open.
_Avoid_: control call, action, execute

**Climate preset**:
A named set of remote-start climate settings stored on the MySubaru account. Built-in presets come from Subaru; user presets are the owner's.
_Avoid_: profile, climate setting

## Limits

**Budget**:
A persisted limit on how often wakes or commands may be sent: a cooldown plus a cap per rolling 24 hours.
_Avoid_: rate limit, quota

**Charge**:
One wake or command counted against a budget when it is sent. It is refunded only when the request provably never left this server.
_Avoid_: reservation, spend

## Garage

**Opener**:
The one Meross garage door opener this server talks to.
_Avoid_: device, garage controller

**Door path**:
One way of reaching the opener: the LAN or the Meross cloud.
_Avoid_: transport, channel, route

**Home**:
The place where the garage is, recorded once from the car's own position while it was parked inside.
_Avoid_: garage location, base

**At home**:
The car's last known position is close enough to home that it could be in the garage. It cannot tell the garage from the driveway. A car whose position is unknown counts as possibly at home.
_Avoid_: in the garage, parked at home

**Engine may be running**:
Any sign that the engine could be on: a recent remote start that no confirmed stop has ended, a snapshot whose ignition is not off, or not being able to tell. It is never proof the engine is off.
_Avoid_: engine on, car running

**Garage safety warning**:
A note added to a remote start or a garage close when the car may be left running behind a closed garage door. It never stops the command.
_Avoid_: interlock, safety block

**Monitoring window**:
A stretch of time during which the server was connected and would have seen the door move.
_Avoid_: watch period, coverage
