# wp_control

Controls the Weheat Sparrow P60 heat pump through an OTThing OpenTherm gateway. Every 5 minutes it
decides **whether** the heat pump may heat and **at what flow temperature**, and publishes that to
the OTThing over MQTT. The OTThing sits as a man-in-the-middle between the Honeywell room
thermostat and the heat pump. The heat pump still decides on its own when the compressor starts.

## Why it is shaped this way

The heat pump has a fixed **minimum off-time of 60 minutes**: after every compressor stop, whatever
the cause, it waits an hour before it starts again (time-based, not temperature-based). Every
unnecessary stop therefore costs an hour of heating. Much of the design follows from that: a wide
off band, letting the heat pump run on at low flow above the setpoint, and lowering the flow target
gradually rather than in one step.

## How it works

Each cycle:

1. **Setpoint** = the schedule (`WP_SCHEDULE`), unless someone turns the Honeywell above
   `WP_OVERRIDE_THRESHOLD`: that setting then applies (capped at `WP_OVERRIDE_MAX`) for
   `WP_OVERRIDE_HOLD_S` (a "bump"). Turning the knob back ends the bump at once. Turning it lower
   has no other effect on a bump. Turning the knob **down** below what the software wants at that
   moment (schedule and price overlay) applies that setting, absolute and at least
   `WP_UNDERRIDE_MIN`, for `WP_UNDERRIDE_HOLD_S`. A new turn-down restarts the hour, any turn up
   ends it (above the threshold it becomes a bump), and it never makes it warmer than the schedule.
   Only a live MQTT reading of the knob starts or ends a bump; the database
   row lags by up to 5 minutes. Outside a bump the **price overlay** adjusts the schedule: in
   the cheapest `WP_PRICE_CHEAP_HOURS` block between `WP_PRICE_CHEAP_FROM` and `WP_PRICE_CHEAP_TO`
   the setpoint goes to `WP_PRICE_CHEAP_SP` (store heat in the house). From the end of that block
   until `WP_PRICE_COAST_TO` the setpoint stays on the schedule but the heat pump switches off
   from setpoint + `WP_HEAT_OFF_ABOVE_COAST`: the preloaded house coasts through the dear
   afternoon and evening hours, and the pump only comes back if the room falls below
   setpoint − `WP_HEAT_ON_BELOW`. Prices are the quarter-hour prices in `battery_schedule` (latest
   optimizer run per slot). It only applies when the dearest `WP_PRICE_PEAK_HOURS` of the coast
   are at least `WP_PRICE_MIN_SPREAD` dearer than the cheap block, and never raises a night setback
   (schedule below `WP_PRICE_RAISE_FROM`). Until 2026-11-01 the coast also lowered the setpoint to
   21; the afternoon then coasted down exactly when the household wants it warm (13–17), so comfort
   now lives in the schedule and the price only decides *when* the pump runs.
2. **On/off** (`decide_heat`): on below setpoint − `WP_HEAT_ON_BELOW`, off from setpoint +
   `WP_HEAT_OFF_ABOVE`; in between the previous state holds.
3. **Flow target** = weather curve (`WP_FLOW_CURVE`, on the outside temperature) + room
   compensation (damped PI on room − setpoint), clamped to [`WP_FLOW_MIN`, `WP_FLOW_CAP`]. Above
   the setpoint the compensation goes negative, so the heat pump runs on at low flow instead of
   cycling. The target falls by at most `WP_FLOW_MAX_DROP` per cycle and rises immediately.
4. **To the OTThing** (retained): `chMode1` (`heat`/`off`), `chSetTemp1`, `roomSetpoint1`,
   `overrideChOn1=ON`, `roomMode1=heat`, and the outside temperature to `outsideTemp`.
5. **Telemetry**: the intermediate control values go to the `energy` table (`wp_shadow_*`,
   `wp_cmd_*`) and to Home Assistant (`wp_control/state`, sensors `sensor.wp_control_*` via MQTT
   discovery).

### Who decides what

| | decided by |
|---|---|
| heat pump may heat (CH enable) | wp_control (`chMode1`); no longer the Honeywell |
| flow temperature | wp_control (`chSetTemp1`) |
| compressor start/stop, modulation | the heat pump itself |
| temporarily warmer (bump) | Honeywell knob, via wp_control |

### Required OTThing settings

Kept in [otthing_config.json](otthing_config.json), a redacted snapshot. Refresh it with
`python3 otthing_config.py` after every change in the OTThing web UI, and commit the result.

- Mode **Repeater**, `overrideFlow` on for circuit 1.
- Circuit 1 **Room setpoint source = MQTT/HTTP**, so the room suspend uses wp_control's setpoint.
- Room suspend (`enableHyst`, hysteresis 0.5, offset 1): switches off above setpoint + 1.5 on its
  own. This is the safety net if wp_control stops running.

`overrideChOn1=ON` makes the OTThing replace the Honeywell's CH-enable bit with its own decision
(`chMode1`). With `roomMode1=off` that decision is always "off", which is why wp_control sets
`roomMode1=heat`.

### Honeywell clock program

The Honeywell keeps its own clock program (05:00 20.0, 06:00 20.5, 07:00 21.0, 19:00 19.0) and its
display shows that, not the pi5 setpoint. wp_control cannot tell a programmed step from a hand on
the knob, so the program must contain **only one decrease in 24 hours**: 19:00 → 19.0. That one
equals our own evening setback, so it is never "lower than the software wants" and does not count
as a turn-down. A second programmed decrease is not supported: it would be taken as a manual
turn-down. The morning steps up end a running turn-down, like any turn up.

### OT event log

To tell cause from effect when the heat pump stops, wp_control compares every OTThing `state`
message (one per 5 s) with the previous one and logs a `[OTEV]` line whenever a stop-relevant field
changes, with the full snapshot attached: compressor (`flame`, `ch_mode`, `slave_status`), what the
Honeywell asks (`ru_maxmod`, `ru_ch_en`, a jump in `ru_ch_set`) and what the OTThing forwards
(`m_maxmod`, `m_ch_en`). In Repeater mode the OTThing passes max relative modulation (OT ID 14)
through unchanged; its own `maxModulation` setting only applies in Master modes. Log only, no DB.

`grep OTEV logs/debug_YYYY-MM-DD.log`

### State across restarts

`runtime_state.json` (git-ignored) holds the running bump window, the on/off state, the
integrator and the last flow target, so a restart does not change behaviour. The bump window is
restored until its own end time; the rest only if the file is less than 15 minutes old.

## Settings

Every setting is an environment variable with a default in `build_cfg()`. The default is in git
and covered by the tests; change control parameters there, with a commit, not in `.env`.

Where a value comes from (the first one found wins):

1. `docker-compose.yml` → `environment:` — fixed choices for this installation
2. `../.env` — only what is specific to the house or private (git-ignored)
3. the default in the code

After a change to `.env` or the compose file: `docker compose up -d` (a restart does not re-read
them).

### Operation

| variable | default | meaning |
|---|---|---|
| `WP_CONTROL_LIVE` | `0` | `1` = actually control the heat pump; `0` = log only (shadow). Compose: `1` |
| `WP_DRY_RUN` | `1` | old phase-1 flag for `roomSetpoint1`; ignored once `WP_CONTROL_LIVE=1` |
| `WP_OUTSIDE_DRY_RUN` | = `WP_DRY_RUN` | `0` = really publish the outside temperature to `outsideTemp`. Compose: `0` |
| `WP_PUBLISH_OUTSIDE` | `1` | publish the outside temperature at all |
| `WP_CHANNEL` | `1` | OTThing heating circuit |
| `WP_CHECK_INTERVAL` | `300` | seconds per cycle |

### Setpoint

| variable | default | meaning |
|---|---|---|
| `WP_SCHEDULE` | `04:00=20.5,04:30=21.0,09:00=21.5,13:00=22.0,17:00=21.0,19:00=19.0` | breakpoints `HH:MM=temp`, each valid until the next (before the first one, the last one of the previous day applies). The day: 21.0 from early morning, 21.5 from 09:00, 22 from 13 to 17 (the afternoon warmth the household wants), 21 until the 19:00 setback. Since 2026-11-02 the morning warm-up starts at 04:00 so it falls before 07:00, in the cheap 04–07 h, not in the 07–10 h price peak. The first measured morning with a 05:30 start (2026-11-02) missed: its 20.0 step was under the switch-on threshold (room 19.93), the heat pump only started at 06:10, heated mostly at 07–10 h (08–09 h EUR 0.51) and the room reached 21.0 only at 10:00. 04:00 = 20.5 lies above the room after the night (~20.0), so the heat pump starts at once. Heating earlier costs ~1.2 % of stored heat per hour (τ ≈ 87 h); with a 10 ct spread between 04–07 h and 08–09 h that is well worth it |
| `WP_OVERRIDE_THRESHOLD` | `21.5` | Honeywell above this = bump |
| `WP_OVERRIDE_MAX` | `23.0` | upper limit of a bump |
| `WP_OVERRIDE_HOLD_S` | `3600` | how long a bump lasts |
| `WP_UNDERRIDE_MIN` | `19.0` | lowest setpoint a turn-down can ask for |
| `WP_UNDERRIDE_HOLD_S` | `3600` | how long a turn-down lasts |
| `WP_PRICE_OVERLAY` | `1` | price overlay on (`0` = schedule only) |
| `WP_PRICE_CHEAP_SP` | `22.5` | setpoint while storing heat: half a degree above the afternoon setpoint, so the house, falling ~0.15–0.2 °C/h with the pump off, is still ~22 at 17:00 |
| `WP_PRICE_RAISE_FROM` | `21.0` | the overlay only raises a schedule setpoint of at least this (never a night setback) |
| `WP_PRICE_CHEAP_HOURS` | `3` | length of the cheap block |
| `WP_PRICE_CHEAP_FROM` / `WP_PRICE_CHEAP_TO` | `10:00` / `15:00` | the cheap block lies within this range (ends by 15:00, so the afternoon comfort window is preloaded) |
| `WP_PRICE_COAST_TO` | `19:00` | coasting ends here (the evening setback takes over) |
| `WP_PRICE_PEAK_HOURS` / `WP_PRICE_MIN_SPREAD` | `2` / `0.05` | the dearest block of this length in the coast must be at least this much (€/kWh) dearer than the cheap block |

### On/off

| variable | default | meaning |
|---|---|---|
| `WP_HEAT_ON_BELOW` | `0.2` | on when room < setpoint − this |
| `WP_HEAT_OFF_ABOVE` | `0.8` | off when room ≥ setpoint + this. **Keep below 1.5**, or the OTThing room suspend acts before wp_control does |
| `WP_HEAT_OFF_ABOVE_COAST` | `0.1` | the same, but during the price coast (setpoint = the coast setpoint, so not during a bump). The coast exists to keep the pump idle through the evening peak; with 0.8, on 2026-10-29 a room of 21.7 against a coast setpoint of 21.0 kept it heating at €0.73 |

### Flow

| variable | default | meaning |
|---|---|---|
| `WP_FLOW_CURVE` | `20:28,10:38,0:42,-10:48,-25:50,-30:50` | weather curve `outside:flow`, linearly interpolated. The 10 °C point went 35 → 38 on 2026-11-02: on the first day without the I ratchet the room stayed 0.4–0.6 °C under the setpoint around 10 °C outside (the old high I had been hiding that gap) |
| `WP_FLOW_MIN` | `28` | flow floor (also with negative compensation) |
| `WP_FLOW_CAP` | `50` | flow ceiling; with `WP_FLOW_CAP_AUTO=1` the lowest value of the weather-following cap |
| `WP_FLOW_CAP_AUTO` | `0` | `1` = the flow cap follows the weather (2026-11-23): the supply that holds the comfort floor at the outside temperature in steady state (house model: heat loss minus mean internal gains, through the emitters) plus `WP_FLOW_CAP_HEADROOM`, between `WP_FLOW_CAP` and `WP_FLOW_CAP_MAX`. Planner: floor = the highest band floor (outside shift included) in the next hour, not a bump; outside = the colder of now and the 6-h mean. Rules fallback: the setpoint and the current outside temperature. A fixed 42 holds 21.8 only down to about +3 °C (at -1 °C the room settles near 19.7); 50 down to about -4 °C. Logged as `aanvoer-cap X°C (vloer .. bij ..°C)` in `[PLAN]` |
| `WP_FLOW_CAP_HEADROOM` | `3` | K above the steady-state need, so a defrost or a cold spell can be caught up |
| `WP_FLOW_CAP_MAX` | `55` | the cap never goes above this |
| `WP_FLOW_LAND_BELOW` | `37` | soft landing: from this target down, the planner's target falls by `WP_FLOW_LAND_STEP` per cycle |
| `WP_FLOW_LAND_STEP` | `0.5` | °C per cycle during the soft landing |
| `WP_FLOW_LAND_FLOOR` | `32` | lowest planner target while the heat pump runs (a target already below it is not raised) |
| `WP_FLOW_MAX_DROP` | `1.0` | the flow target falls by at most this many °C per cycle (rises immediately); a sudden drop below the return temperature makes the heat pump stop and then sit idle for 60 min |
| `WP_ROOMCOMP_KP` | `4` | P: °C of flow per °C the room is short |
| `WP_ROOMCOMP_MAX` | `10` | maximum positive compensation |
| `WP_ROOMCOMP_NEG_MAX` | `8` | maximum negative compensation (room above setpoint) |
| `WP_ROOMCOMP_KI` | `0.15` | I: build-up per cycle per °C short. The house responds over hours (τ ≈ 87 h), so this is slow on purpose |
| `WP_ROOMCOMP_I_HOLD_MIN` | `90` | the integrator does not grow for this many minutes after a setpoint **increase** (morning steps, price preheat, bump). That shortfall is planned and the P term handles it; integrating it filled I to its ceiling within two hours, and it only drained after an overshoot. On 2026-10-31 I sat at 8 with room = setpoint = 22 and a flow of ~45 °C where the curve alone held the room at 36.5 °C |
| `WP_ROOMCOMP_I_TREND` | `0.05` | nor while the room is still rising faster than this (K/h, over the last hour, at least 45 min of history). I is for a room that is *stuck* below the setpoint, not one on its way. Bleeding off (room above setpoint) is always allowed |
| `WP_ROOMCOMP_I_MAX` | `8` | integrator ceiling. The integrator also stops growing while the compressor stands still (`honeywell_ot_boiler_flame=0`): after a stop the pump stays off for 60 min whatever we ask, so a deficit then says nothing about the curve |
| `WP_ROOMCOMP_DAMP_BAND` | `0.2` | the integrator bleeds off only when the room overshoots, reaching the full bleed at setpoint + this. At and below the setpoint it holds: there it carries what the curve lacks (a bleed at the setpoint emptied it in an hour and made the room swing) |
| `WP_ROOMCOMP_DAMP_LEAK` | `0.2` | fraction of the integrator bled per cycle at full overshoot |

### Outside temperature

| variable | default | meaning |
|---|---|---|
| `WP_OUTSIDE_TOPIC` | *(unset)* | zigbee2mqtt topic of the outdoor sensor, first choice (read straight from the broker, not via Home Assistant). **Set in `.env`** (own device name). Unset = KNMI forecast only |
| `WP_LANDING_TOPIC` | *(unset)* | zigbee2mqtt topic of the first-floor landing sensor → `energy.upstairs_landing_t_c` / `_rh_pct`. **Logging only**, never used for control. Set in `.env` |
| `WP_ATTIC_TOPIC` | *(unset)* | zigbee2mqtt topic of the sensor in the uninsulated attic above the landing → `energy.attic_t_c` / `_rh_pct`. Logging only. Set in `.env` |
| `WP_ZONE_MAX_AGE_S` | `21600` | landing/attic value older than this → NULL (sensors report on change only) |
| `WP_OUTSIDE_MAX_AGE_S` | `21600` | older than this = not used; fall back to the KNMI forecast. 6 h because the sensor only reports on change (gaps up to ~5 h at night) |
| `WP_SCHED_TABLE` | `battery_schedule` | table holding the KNMI forecast (`forecast_temp_c`) for that fallback |
| `WP_OUTSIDE_MIN` / `WP_OUTSIDE_MAX` | `-40` / `50` | values outside this range are ignored |
| `WP_OUTSIDE_FALLBACK` | `15` | assumed when there is no outside temperature at all; without a flow target the heat pump would switch off (and sit idle for 60 min). Not published to the OTThing |

### Buffer valves (read-only)

Both buffer valves hang on one Zigbee 4-relay module (since 2026-12-27): relay l2 = the thermal valve
("R9" on the drawing, a name left from when Resol relay R9 drove it; a Watts 22CX 230NC2 wax actuator, 75 s to open, 3 min to close), relay
l1 = the motorised valve (up to ~20 s). ON = open, OFF = closed.

| l1 motorised | l2 thermal | water |
|---|---|---|
| OFF | OFF | through the radiators only; the tank is bypassed |
| OFF | ON | through the radiators, then the radiator return through the tank |
| ON | ON | as above, plus straight from the hot supply line through the tank |
| ON | OFF | no water through the tank, but the radiators are partly short-circuited: **do not use** |

Both relays fall back to OFF after a power cut (the motorised valve then stays where it is until it
gets power again). wp_control only logs them; it does not switch them yet. The module reports by
itself every ~3 min, so no polling.

| variable | default | meaning |
|---|---|---|
| `WP_VALVE_LOG` | `1` | log both valve states to `energy.buffer_valve_state` / `buffer_charge_valve_state` |
| `WP_VALVE_TOPIC` | the relay module's zigbee2mqtt topic | source |
| `WP_VALVE_RETURN_KEY` | `state_l2` | payload key of the thermal valve "R9" (-> `buffer_valve_state`) |
| `WP_VALVE_CHARGE_KEY` | `state_l1` | payload key of the motorised valve (-> `buffer_charge_valve_state`) |
| `WP_VALVE_STALE_S` | `660` | older than this = not written |

### Buffer control (live since 2026-12-28)

`buffer_control.py` decides every cycle whether to charge the tank with heat-pump heat, use it, or leave
it alone; wp_control logs that as `[BUFFER] [LIVE] ...` (or `[SCHADUW]`) and in `energy.buffer_shadow_mode`
(0 normal, 1 discharge, 2 charge, 3 pre-discharge) and `buffer_shadow_flow_c` (the flow target it sets;
the column names stay from the shadow week). Live, it publishes both relays to `<valve topic>/set` every
cycle (not retained, both keys, so a lost message is corrected 5 min later), raises the flow target sent
to the P60 while charging and lowers it while discharging or pre-discharging.

Why shadow alone was not enough: the decision depends on the tank temperature, and in shadow the tank
never warms, so "tank full" and the whole discharge never show up.

Back to shadow: `WP_BUFFER: "shadow"` in docker-compose.yml, `docker compose up -d`, then switch both
relays OFF by hand -- shadow never touches them, so they stay where live left them. A restart in live
mode starts in NORMAAL and closes both at once. On a power cut both relays drop to OFF (the motorised
valve then stays where it was; turn it by hand).

Why it can pay (December 2026): heat-pump heat costs ~€0.06/kWh, gas heat for the hot water ~€0.19/kWh
(€1.69/m³), and the tank preheats the hot water through its coil. Its loss (~5-7 W/K) goes into an
unheated bedroom, so it is not wasted in winter.

- **Charge** (l2 first, l1 one cycle = 5 min later; the thermal valve is open after 75 s): the current quarter is among the cheapest 16 of the next 24 h
  (or within €0.01 of them: on 2026-12-30 0.143 vs 0.142 cut a flat night in two),
  the cheap and the expensive block differ by at least €0.10/kWh, the heat pump runs, the room is no more
  than 0.3 K below its setpoint, and the tank middle (T3) is at least 5 K below the supply. Stops when the return comes within 3 K of the supply (tank full; judged only from
  10 min after the start, once l1 is open and the water goes through the tank -- on 2026-12-29 the first
  cycle saw warm radiator water and stopped eight tries), and at once when the heat pump stops or the room
  gets too cold. The flow target is raised to 42 °C (capped): on the cold tank water the P60 otherwise overshoots
  its target and stops itself, as in the charge test of 2026-12-11.
- **Discharge** (l2 only; reworked 2026-12-30): the price is at least €0.08/kWh above what the tank was
  charged at (the mean of the 16 cheapest quarters of the last 18 h; without that history, e.g. right after
  a restart: one of the 16 most expensive quarters with enough spread), the pump runs, the room is at least
  0.2 K above the planner's comfort floor, and the tank top (T6) is at least 1 K above the real radiator
  return, measured at the P60 inlet while the valves are closed. The flow target then steps down (1 K per
  cycle) to T6 - 3 °C, not below 28 °C, so the radiator return comes back colder than the tank and the tank
  can deliver even at 33-35 °C. Stops when the room reaches its floor margin, an hour before a worthwhile
  cheap block (the P60 may lock itself out ~60 min after a lowered target), or -- after 30 min -- when the
  price is no longer high enough. Why: on 2026-12-30 the tank was charged to ~39 °C at night, the old rule
  (expensive quarter and a €0.10 spread against tomorrow's prices) switched itself off at 13:00 when
  tomorrow's cheap night turned out dear, and by 17:00 losses and a shower had cooled the top to 34 °C,
  below the 35 °C return of a 37 °C flow: nothing came back. Now the heat is used as soon as it is worth
  using, before it is lost, and at a flow low enough to take it. The return enters the tank at the bottom and leaves at the top, so the
  P60 inlet then reads ~T6 (seen 2026-12-28). T7 sits on the return before the tank but reads ~2.3 K low
  against the P60 inlet with the valves closed (mean of 20-27 Dec, sd 0.6), so `t7_offset` corrects it.
  Further stops: when T6 is less than 0.5 K above the corrected T7, or -- 5 min after opening -- when the P60 inlet
  is less than 0.5 K above it (the tank adds nothing measurable any more). The first rule (T3 vs the raw T7)
  stopped after 15 min twice on 2026-12-28. Lesson of that evening: a tank at ~37 °C is barely warmer than a
  loop at 35-37 °C, so each discharge gave only ~1 kWh; it pays only when the tank is clearly hotter.
- **Pre-discharge** (`VOORONTLADEN`, l2 only, 2026-12-28): between 3 h and 1 h before a cheap block (no
  expensive quarter in between, the spread worth it), while the heat pump runs and T6 is at least 1 K above
  the real return (the lowered target widens the gap itself; 2 K missed the window on 2026-12-29). The flow target is lowered step by step (1 K per cycle) to T6 - 3 °C, not below 28 °C, so
  the radiator return comes back colder and takes the tank's low leftover heat (~30-36 °C) into the house.
  Two gains: the P60 makes less heat in the hours before the cheap block, and charging then starts on a
  cold tank (COP ~4.4 on a 21 °C tank, lower on a 33 °C one). Stops like discharging, when the room falls
  0.3 K below its setpoint, when the circulation pump stands still, and 1 h before the cheap block: a P60
  that stops on the lowered target locks out for ~60 min and must be free again when charging starts.
- **Pump:** heat only moves through the tank while the P60 circulation pump runs, and the P60 sometimes
  stops it in standby. Its control plug (`WP_PUMP_TOPIC`) draws ~48 W with the pump running, ~2 W without;
  above 10 W counts as running. Logged in `energy.wp_pump_power_w`. A discharge or pre-discharge that sees
  the pump stopped 5 min after opening leaves at once.
- A mode is kept at least 30 min (no flapping of the valves around a price threshold); the safety stops above
  do not wait. l1 on with l2 off never comes out of it.
- Inputs: the P60 flow/return from the OTThing (only when under 2 min old), T3/T4/T6/T7 from the newest
  energy row (only when under 15 min old), the quarter prices from `battery_schedule`.

| variable | default | meaning |
|---|---|---|
| `WP_BUFFER` | `shadow` | `live` = switch the valves + raise the flow; `shadow` = decide + log; `off` = skip (compose sets `live`) |
| `WP_PUMP_TOPIC` | *(unset)* | zigbee2mqtt topic of the plug feeding the P60 control unit (its power shows the circulation pump); unset = pump unknown, not checked. Compose sets it |
| `WP_PUMP_STALE_S` | `1800` | an older pump reading counts as unknown (the plug reports on change) |

### Not active: morning preheat (phase 2)

`compute_flow_target` exists but is not in the loop, so these settings currently do nothing:
`WP_FLOW_MILD` (35), `WP_FLOW_MILD_REF` (10), `WP_FLOW_COLD_SLOPE` (0.6), `WP_FLOW_FLOOR` (28),
`WP_FLOW_CEIL` (48), `WP_PREHEAT_START` (05:00), `WP_PREHEAT_END` (08:00), `WP_PREHEAT_BOOST` (4),
`WP_PREHEAT_COLD_REF` (10), `WP_PREHEAT_COLD_SPAN` (12).

### From the shared `.env`

`DB_*`, `MQTT_BROKER/PORT/USERNAME/PASSWORD`, `MQTT_OTTHING_TOPIC`, `HA_URL`, `HA_TOKEN`,
`OTTHING_HOST` (only for `otthing_config.py`).

## Planner (live since 2026-11-03)

The rules above react to the room once it is already too cold; with a house this slow they stay
behind (room 0.4-0.8 °C under the setpoint for hours on 2026-11-03). The planner replaces them by
planning ahead on a model of the house:

- `house_model.py` - two-node model (room air + building mass) plus the heat pump (emitter, COP).
  Pure Python, so wp_control can use it without extra packages.
- `house_model_params.json` - fitted values. 2026-11-03: Cr 9.5 kWh/K, Cm 25 kWh/K, UA 172 W/K,
  ~0.85 kW heat per kW PV, internal gains -0.7 kW at night (bedroom window open) to +0.4 kW in the
  morning. Tested on held-out days: 12 h ahead median error 0.13 K (p90 0.24 K).
- `fit_house_model.py` - refits it (scored as the planner uses it: 24 h ahead from the measured
  room, the mass from an observer). Refit as colder weather brings data: there is none below 6 °C.
- `wp_planner.py` - every quarter, 36 h ahead: on/off and heat per quarter at minimum electricity
  cost, within `WP_COMFORT_MIN` (+ `WP_PLAN_MARGIN`). Includes what the P60 does by itself: minimum
  1.5 kW heat, no restart for ~60 min after any stop, COP falling with supply temperature, and the
  heat lost to defrosts below ~3.6 °C (see "Expected defrost loss").
  `backtest DAY [DAY...]` replays logged days on the model.

Heat pump facts it relies on (measured 2026-11-03): the P60 stops by itself when its supply
overshoots the target (the house asks less than its minimum output) and refuses to restart for
~60 min after every stop, ours or its own; COP ≈ 5.75 + 0.107·T_out − 0.059·T_supply.

First backtest, 2026-10-31..11-02 (perfect foresight of weather and prices, both on the model):
the planner keeps every comfort bound (actual control: 2.7 K·h under) at EUR 13.64 against
EUR 14.89 actual, counting the heat it leaves stored in the house at the end of the day.
Not yet: buffer tank, irradiance (PV stands in), frost.

**Is the heat pump running?** The planner reads it from the OTThing flame bit (local, live), with
the Sparrow fields only as a per-row fallback: HA's Weheat integration freezes after an HA restart
and then repeats its last row (2026-11-03: "heating" for 45 min after the pump had stopped). A
5-min row that has neither yet is skipped: it is the row another service has just opened, and read
as "not running" it once made the planner stop a running pump itself (2026-11-04 13:10).

**Ramped comfort steps and defrosts** (2026-11-14). The bands came from the Honeywell clock in 0.5 K
steps. As a hard floor a step at 09:00 made the plan cram heat into the last cheap quarters before
it, and a defrost just before (15 min without heat) made it worse: 08:15-08:45 the plan went from
3.75 to 6.76 kW at a 50 °C supply, the P60 ran at 98 % for 70 min, and the room ended 0.3 K over.
Now an upward step is a staircase of 0.1 K per quarter centred on the step, half made at the moment
itself: 09:00 20.8 → 21.3 reads 20.9 / 21.0 at 08:30 / 08:45, 21.1 at 09:00, 21.3 at 09:30; 13:00
21.3 → 21.7 is 21.5 at 13:00. A step that would take more than 2 h gets 0.2 K stairs (night 19.5 →
20.8: 19.5 at 06:00, 20.3 at 07:00, 20.8 at 07:45). After a defrost the floor is 0.2 K lower for 4 h,
so the planner makes up the missed heat (~1-1.5 kWh, ~0.1 K of room) in the cheapest hours. Replayed
on that morning with a defrost relax and the first (trailing) ramp, 08:47: 2.99 kW instead of 6.76.
The log shows `ontdooid HH:MM -> grens -0.20K`. The heat-pump chart's blue "Comfortgrens" line is
`wp_plan.tmin_c`, so it shows the stairs and the relax as the planner used them.

The defrost is read from the OTThing, not from the Sparrow status: that comes through the cloud and
freezes now and then, its negative output power with it. During a defrost the flow runs colder than
the return while the compressor runs; two consecutive 5-min rows with return − flow ≥ 2 K found
every defrost 10-20..11-14, plus one the frozen feed reported as "heating" (11-10 11:35), with no
false alarm. If the OTThing rows are missing, the floor is simply not relaxed.

**Honeywell knob too low** (2026-11-15; doubtful since 2026-12-13: the setpoint the Sparrow itself reports
equalled the OTThing room setpoint in 99 % of the rows where the two differed, not the knob, see
`WP_ROOM_SP_ABOVE`). The P60 receives the Honeywell knob as OpenTherm ID16 (the
OTThing in Repeater mode forwards ID16/ID24 unchanged, firmware 2.61 to 2.63-RC3) and stops itself when
the room gets about 0.5 K above it, even while we still ask for heat, followed by an hour of restart
lockout. 11-05 14:50, 11-09 04:10 and 11-12 15:07, each time with the knob below 22.5; all other stops
in that period were flow overshoot. Until the OTThing can replace ID16 (feature request
[OT-Thing #72](https://github.com/Phunkafizer/OT-Thing/issues/72)), the remedy is to leave the knob at
`WP_OVERRIDE_THRESHOLD`; `wp_hw_setpoint_low` asks for it (see `WP_HW_LOW_ALERT`). Not during a manual
lowering: then the user wants it cooler and a stop does no harm.

**Soft restart after a defrost** (2026-11-15, replaces the `[SCHADUW ontdooi-kap]` log line). A
defrost pulls the water down to 26-33 °C; with the planner's 42-47 °C target the P60 then sees a gap
of 10-15 K and goes to full power for up to an hour (11-14 06:25: 5460 rpm, 2.5 kW electric). What
drives that is the gap, as at a restart, so for up to 60 min after a defrost the target is capped at

    max(water at the end of the defrost + 3 + 1 °C per 5 min,  live water + 3)

The second term is needed because the water climbs 2.5-5 °C per 5 min in the first quarter after a
defrost, faster than the ramp: without it the target would drop below the water and the P60 would
stop itself, with an hour of restart lockout. It can only lower the planner's target, never raise it,
so the live water cannot ratchet it up (11-03). Not while the room is under the comfort floor, and
applied after the 1 °C/cycle drop brake (the ramp sits at water + 3 by construction, so the drop is
safe). The log shows `ontdooi-oploop: ...`; `WP_DEFROST_SOFTSTART=0` switches it off.

**Expected defrost loss** (2026-11-25). The plan assumed every planned kW reached the house. Below ~4 °C
it got only 88-91 % (11-22..11-24): each defrost costs ~1.7 kWh (the reverse cycle pulls heat back out of
the water, plus the minutes without output), and on cold days there is one every 2-3 running hours. The
house model itself was fine: replayed with the heat actually delivered it was off by +0.01..+0.02 K on
average after 3 and 6 h. The planner now subtracts the expected loss from the heat that reaches the house
in every quarter it runs (electricity stays on the full Q):

    defrosts per running hour = 0.111 * max(0, 3.6 - T) * (1 + 0.26 * (RH - 85) / 10)     (factor clamped 0.5..1.5)
    loss (kW) = that * 1.7 kWh

Fitted on 11-15..11-25 (28 defrosts, 225 running hours) against the P60's **own** outside sensor, which
is what its defrost control acts on; it fits clearly better than sensor 5 (Poisson nll 115 vs 128). While
running the two sensors agree (mean −0.05 K), so the plan applies it to its bias-corrected forecast. The
humidity term is the fitted value but not yet significant; the humidity of outdoor sensor 5 is now logged
(`wp_shadow_outside_rh_pct`) for a refit, and used for the first `WP_DEFROST_RH_HOURS` of the plan (there
is no humidity forecast). The exact moment of a defrost is not predictable enough to plan on: a frost
accumulator (expected defrosts summed over running time since the last one) hit the next one within
60 min in ~45 % of cases; gaps were never under 100 min (median 185). It is logged so its quality can be
measured: `ontdooi 0.40/u -0.68kW (RH 88) ijs 0.62 -> volgende ~16:40` in `[PLAN]`, and
`wp_plan_defrost_kw`, `wp_plan_frost_ice`, `wp_plan_frost_eta` in `energy`. The post-defrost floor relax
stays: it handles a defrost that came at a bad moment.

**Soft climb during a bump** (2026-11-16). The planner caps a bump's heat (`WP_QMAX`) but sends a
flow target, the steady-state flow for that heat, often the 50 °C cap. The P60 sets its power from the
gap between target and water, so at 11-16 12:52 (target 38.4 → 50 °C, water 37 °C) it ran at 98 % /
5460 rpm and 9.3 kW for 25 min while the plan said 6. Now, while a bump is active, the target is
capped at

    max(previous command + 1 °C,  live water + 3)          (before the start: live water + 3)

so it climbs 1 °C per 5-min cycle from where it was, and never falls below the water (or the P60
stops itself). Same gap and rate as the soft restart (`WP_SOFTSTART_GAP`, `WP_SOFTSTART_RATE`). It can
only lower the planner's target, and it ignores the comfort floor: during a bump that floor is the bump
target itself. The log shows `bump-oploop: ...`; `WP_BUMP_SOFTSTART=0` switches it off.

Not done on purpose: dropping the target faster while the compressor runs high. On 2026-11-04 the
P60 ran at 98 % when the target fell from 50 to 36 °C with water at 52 °C; within 10 min it was at
16 % and stopped, followed by an hour of restart lockout. The 1 °C/cycle limit stays.

**Soft restart.** The planner sends a supply temperature, not a heat output. After a stop the system
is cold, so a high target makes the P60 run flat out until the supply gets there (2026-11-04: plan
4.3 kW, measured 7.8; target 50 °C, 9.6 kW). While the pump starts and for the first
`WP_SOFTSTART_MIN` minutes of a run, the target is therefore at most
`curve(outside) + WP_SOFTSTART_KP × (planned room in 1 h − room)`, at most `WP_SOFTSTART_NEG` °C
below the curve (so it stays above the cooled water and the P60 does start), never below
`WP_FLOW_MIN` and never above the planner's own target. Logged as `[PLAN] zachte herstart ...`;
`energy.wp_shadow_flow_target_c` holds what was sent, `wp_plan` what the planner asked.

**Soft landing.** At minimum compressor speed the P60 stops itself once its target is ~3 °C below the
water. Five self-stops from 2026-11-05 to 11-08 happened that way, at 900 rpm with the water 3.1-4.1 °C
above the target. So from `WP_FLOW_LAND_BELOW` the target falls half as fast, and it stays at or above
`WP_FLOW_LAND_FLOOR` while the pump runs: the planner asks ~30 °C for 1.5 kW, while the water holds at
~32.5 °C at minimum power. Both are fixed values, not the measured supply, so the 11-03 ratchet cannot return.

**Drop limit.** While the pump runs, the planner's target may fall at most `WP_FLOW_MAX_DROP` °C per
cycle below the previous command (rising is immediate), the same brake the rules have. Without it a
smaller planned heat dropped the target below the still-warm supply and the P60 stopped itself for
an hour (2026-11-05 10:06: 38.5 -> 31.2 °C in 20 min at a supply of ~35 °C). It counts from our own
previous command, never from the measured supply. Logged as `[PLAN] aanvoer-rem ...`.

**Start kick.** A 50 L vessel (Weheat WBF50) without sensor sits in series behind the heat pump (heat pump -> vessel
-> pump -> gas boiler -> buffer valve -> radiators). It stays warm after a stop; at a green light the P60
first runs its pump, measures that water, and does not start while our target is below it (2026-11-05
15:48-16:40: no heat for almost two hours at a target of 29.7-31 °C with water at 31-32 °C). While the
planner wants heat and the compressor is not running, the target is therefore at least the water now
(the higher of supply and return in the latest OTThing message) + `WP_SOFTSTART_GAP`, capped at
`WP_FLOW_CAP`. Never while running, so no feedback. Logged as `[PLAN] start-duw ...`.

**Minimum heat in the cold.** The P60's lowest compressor speed gives more heat when it is cold: ~2.4 kW
at 3-5 °C against ~1.4 kW at 6-8 °C (p10 of running output). The planner's lower bound per quarter is
`house_model.q_min_at` (`q_min_cold` at or below `q_min_cold_c`, `q_min` at or above `q_min_warm_c`,
in `house_model_params.json`). Planning 1.5 kW at 3 °C sent a target of 30.8 °C at a supply of 34.6 °C,
and the P60 stopped itself for an hour (2026-11-06 09:36).

**No ramp below the comfort floor.** When the room is under the comfort floor, the soft restart skips
its ramp and only the curve cap applies: a restart with a comfort deficit starts at ~40 °C instead of
water + 3 (2026-11-06 10:39: target 28.5 °C, the room fell to 20.9 at a floor of 21.3).

**Heat cap** (`WP_QMAX`, default 6 kW, 2026-11-15; replaces `WP_BUMP_QMAX`). One cap for every
quarter of the plan, bumps included. Low and long is the better COP (10-30: 3.99 -> 4.41 with longer,
lower runs), and a bump lasts an hour: 10 kW at 50 °C does not reach 23 °C in that hour anyway and
mostly buys a poor COP (2026-11-07: three bumps, 30-60 min at 7-8 kW each, ~EUR 1.50).

Per quarter the cap is lifted to the house's steady heat loss at that quarter's comfort floor and
forecast outside temperature, `ua * (floor - outside)` with `ua` = 0.251 kW/K from the house model
(room->outside plus room->mass->outside in series). So in frost the cap never makes the floor
unreachable: 6 kW holds 21.7 °C down to about -2 °C outside, 19.5 at night down to about -4.4 °C. At
-10 °C a plain 6 kW cap would let the room sag to ~20.5 at a floor of 21.0; the lifted cap (~7.8 kW)
holds it. Internal and solar gains are left out on purpose, so in doubt the cap lifts a little early.

During a bump the cap never goes below the heat the planner was already delivering when the bump
started (`ovr_q`, kept across a restart): on 2026-11-15 the planner ran 5.25 kW during price
charging, the bump capped it to 5.0 and the flow target fell 1 K, so turning the dial up gave less
heat. The `[PLAN]` log shows `bump-cap X.XXkW` while a bump is active and `vorst-cap X.XXkW` when the
frost lift is above `WP_QMAX`.

**Physical cap** (2026-11-27). On top of that policy cap, each quarter is held to what the installation
can really deliver (`wp_planner.physical_cap`): the lower of
- the P60 at full compressor speed, `house_model.q_max_at` = `q_max_c0 + q_max_cto × outside` from
  `house_model_params.json` (measured 11-20..11-27, defrosts excluded: ~5.8 kW at -3 °C, 6.7 at 0,
  7.3 at +2; it never reached the 8 kW `WP_QMAX` was set to), and
- what the radiators give off at the flow cap that will apply in that quarter (`house_model.q_emitter`
  at the comfort floor, with the same auto flow cap wp_control enforces). With `WP_FLOW_CAP_MAX=46` and a
  floor of 22.2 °C that is ~4.9 kW, so in frost the radiators are the limit, not the compressor.

Unlike the policy cap this one may leave the floor unreachable, and that is the point: on 11-27 the plan
counted on 8 kW at -3 °C while the P60 made ~5.8, so it pre-heated too late and the room sat below 21 °C
until 12:30. Knowing the real limit, the planner starts pre-heating earlier.

**Bump during the restart lockout.** A bump that leaves less than `WP_BUMP_MIN_USABLE_MIN` (default 30)
after the ~60 min restart lockout is left out of the plan: normal comfort floor, no heat cap, and
`bump genegeerd` in the `[PLAN]` log. On 2026-11-08 a bump at 16:09 until 17:09, just after a stop at
16:00, made the plan buy 5 kW at EUR 0.50 in the one quarter it could still act on, for a floor it could
not reach. The knob and the setpoint shown stay as they are; only the plan ignores it.

**Smooth plan** (`WP_DQ_PENALTY`, 2026-11-18, trial). The electricity cost per quarter is a set of
tangent lines 0.5 kW apart, so the cheapest heat sits on their kinks and hops between them from quarter
to quarter and from one 5-min re-plan to the next (11-17 05:46-06:41: 4.25 -> 3.75 -> 3.25 -> 3.75 ->
3.25 -> 2.75 kW). Each hop is ~2.3 °C of flow target; the drop brake caught 110-140 of them a day. The
penalty charges every kW of change, including the step to and from 0 at a start or stop, so a stop is
never a cheaper way around it; the first quarter is charged against the heat the previous cycle planned
(our own plan, never a measurement). It removes the zigzag, not the size of a single step: the drop brake
still shapes a real step down. Backtest 11-12/14/15/17 at EUR 0.02: zigzag (sum of |dQ|) 72.5 -> 26.3 kW,
hops of 0.4 kW or more 99 -> 27, same comfort (0 K·h under) and starts (2), cost on the model +1.3 %
(EUR 26.14 -> 26.49 net of stored heat); an earlier version with starts exempt kept heat in the cheap
third of the quarters (120 vs 124 kWh).
What the model cannot see (power spikes of the P60 after each hop, the brake) is what the trial measures.

**House model refit 2026-11-06** (UA 172 -> 262 W/K): fitted on 10-18..11-06, held out 11-06..11-07:
RMSE 0.48 -> 0.31 K, 24 h ahead 0.40 -> 0.04 K. The old night term (-0.7 kW) was compensating a too-low
UA. The model still has no water node (the 50 L vessel and the radiators), so after a long stop the
room keeps falling for a while longer than predicted.

| Setting | Default | Meaning |
|---|---|---|
| `WP_PLANNER` | `off` | `off` = rules only; `shadow` = the planner plans every cycle and logs (`energy.wp_plan_*`, table `wp_plan`, `[PLAN]` in the log) while the rules drive the heat pump; `live` = the plan drives it and the rules take over on any planner error (logged as mode 2). In live the OTThing room setpoint follows the planned room (its own suspend at setpoint+1.5 must not fight a deliberately warm house) |
| `WP_SOFTSTART_MIN` | `60` | soft restart: minutes from the start of a run during which the target is capped (0 = off) |
| `WP_SOFTSTART_KP` | `4` | soft restart: °C supply above the curve per K the room is below the planned room in 1 h |
| `WP_SOFTSTART_NEG` | `3` | soft restart: at most this many °C below the curve |
| `WP_SOFTSTART_RATE_COLD` | `5` | in frost the flow ramps (soft restart, after a defrost, bump) climb up to this many °C per 5 min instead of `WP_SOFTSTART_RATE`. No overshoot risk there: the house needs far more than the P60's minimum heat (2026-11-27, after three ice stops the room took until 12:30 to recover). ≤ `WP_SOFTSTART_RATE` = off |
| `WP_SOFTSTART_COLD_LO` / `_HI` | `1.8` / `2.4` | the band, as house need at the floor ÷ P60 minimum heat: normal rate at or below LO, the cold rate at or above HI, linear in between. With floor 21.8: +3 °C ≈ 1.7, 0 °C ≈ 2.0, −2 °C ≈ 2.2 |
| `WP_WARM_FLOW` | `0` (off) | warm radiators: while the heat pump heats, the flow target is at least this (°C) from `WP_WARM_FROM` to `WP_WARM_UNTIL`, then fades linearly to `WP_FLOW_MIN` over `WP_WARM_RAMP_MIN` minutes. Below ~37 °C a radiator feels lukewarm even with the room on target; the low-and-slow plan had 32-36 °C water late on 2026-12-01 and the house "felt cold early". Never above the flow cap, never starts the heat pump by itself, and the restart/defrost ramps can still lower it. The plan does not know about it: the extra heat shows up as a warmer room and the next plan heats less. Live: 36 °C, 09:00-18:00 (38 °C until 2026-12-19: it kept the heat pump well above the plan all afternoon) |
| `WP_WARM_FROM` / `_UNTIL` / `_RAMP_MIN` | `09:00` / `17:00` / `120` | the window and the fade after it |
| `WP_STOP_GUARD` | `off` | `off` / `shadow` / `live`. While the planner wants the heat pump running, the target is raised to the water + `WP_STOP_GUARD_MARGIN`, so the P60 never sees "target reached" and does not stop itself: every stop costs ~60 min restart lockout. On mild days the house needs less than the P60's minimum modulation and the water climbs over the target (2026-11-27 16:20 44.1/46.6, 2026-12-01 05:40 38.7/40.6). Feeds the measured water back into the command, so bounded to `WP_STOP_GUARD_MAX_ABOVE` K over the planner's target and to the flow cap; `shadow` logs `[SCHADUW stop-bewaker] zou: …` only. Live value: `live` since 2026-12-03 (shadow from 2026-12-01). That morning the P60 stopped itself at 08:01 on a 34.5 °C target with 37.8 °C water while the plan wanted it running, and the restart lockout left the radiators cold until 09:06; the shadow had logged `34.5 -> 37.5°C` |
| `WP_STOP_GUARD_MARGIN` / `_MAX_ABOVE` | `-1` / `3` | K relative to the water (negative = the target may sit that far below it); maximum K above the planner's target, warm-radiator floor included, before the drop brake. Until 2026-12-04 the margin was `+0.5` and the bound counted from the braked flow (anchored on the previous command): the target never went below the water, the water followed the target, and it held the 42 °C cap for 16 hours against a 38 °C plan, the heat pump delivering 3.8 kW where 1.5 kW was planned, until it stopped itself at 16:07. The P60 self-stops seen so far came at water 1.9-3.3 K over the target |
| `WP_COMFORT_MIN` | `07:00-09:00=20.8,09:00-13:00=21.3,13:00-16:00=21.7,16:00-01:00=20.5,01:00-07:00=19.5` | floor for the room per time band (`HH:MM-HH:MM=temp`, may cross midnight; no band = no requirement); upward steps become staircases, see the next three. Night 19.5 (was 18.0, 11-14): the room never got near 18, and the morning staircase is shorter from 19.5 |
| `WP_COMFORT_STEP_K` | `0.1` | an upward step becomes stairs of this height per quarter, centred on the step: at the moment of the step half of it is made (rounded up), the rest after. Downward steps apply at once. 0 = hard steps |
| `WP_COMFORT_STEP_MAX_K` | `0.2` | stair height when `WP_COMFORT_STEP_K` would take longer than `WP_COMFORT_RAMP_MAX_MIN` |
| `WP_COMFORT_RAMP_MAX_MIN` | `120` | longest staircase; if even `WP_COMFORT_STEP_MAX_K` takes longer, the staircase starts higher (18.0 → 20.8 would start at 19.2) |
| `WP_COMFORT_SLOPE` | `0` | the comfort floor follows the outside temperature: + this many K per K that the outside is below `WP_COMFORT_TREF` (minus when above), clamped by the next two. At the same air temperature a frosty day feels colder: cold windows and outside walls radiate less back, cold air falls off the glass (2026-11-23: 21.4 felt cold at ~0 °C outside, fine the days before). `0` = off. Live: `0.08` |
| `WP_COMFORT_TREF` | `5.0` | outside temperature (°C) at which the bands apply as written |
| `WP_COMFORT_ADJ_UP` / `WP_COMFORT_ADJ_DOWN` | `0.5` / `0.3` | most the floor is raised in frost / lowered on mild days (K) |
| `WP_COMFORT_OUT_AVG_H` | `6` | "outside" = the mean of the last this many hours (sensor history, then the corrected forecast): walls follow the weather slowly, one cold hour does not move the floor. The defrost relax and a manual lowering still apply on top; a bump does not get the shift |
| `WP_PLAN_MARGIN` | `0.2` | K the plan keeps above the comfort floor. Was the model's p90 error; part of that was defrosts, so it can go lower now |
| `WP_ROOM_SP_ABOVE` | `0.5` | while the plan heats, the room setpoint sent to the P60 is at least this many K above the measured room, rounded up to half degrees. The P60 sometimes stops itself once the room has reached that setpoint (an hour of restart lockout), and rounding the planned room to the nearest half sent 21.5 in a 21.7 room (2026-12-13 14:30). 2026-11-10..12-13 above 2 °C outside: 1 self-stop in 398 h with the room below it, 7 in 200 h at or above it. No extra heat: flow target and on/off stay the plan's. The OTThing room suspend (setpoint + 1.5) acts up to ~1 K later. On trial since 2026-12-13; does not address the stops in frost. `0` = off |
| `WP_DEFROST_RATE` / `WP_DEFROST_T0` | `0.111` / `3.6` | expected defrosts per running hour = RATE * max(0, T0 − T_out) |
| `WP_DEFROST_RH_COEF` / `WP_DEFROST_RH_REF` | `0.26` / `85` | humidity factor 1 + COEF * (RH − REF) / 10, clamped 0.5..1.5 |
| `WP_DEFROST_KWH` | `1.7` | heat lost per defrost; `0` switches the expected defrost loss off |
| `WP_DEFROST_RH_HOURS` | `6` | the measured humidity is used this far into the plan, then `WP_DEFROST_RH_REF` |
| `WP_DEFROST_RELAX_K` | `0.2` | after a defrost the floor is this much lower, so the missed heat is made up in cheap hours (0 = off) |
| `WP_DEFROST_RELAX_H` | `4` | ... for this many hours after the defrost ended, then back by `WP_COMFORT_STEP_K` per quarter; a new defrost extends it, it never adds up |
| `WP_DEFROST_SOFTSTART` | `1` | after a defrost the target ramps up from the water like a soft restart (`ontdooi-oploop` in the log); `0` = off |
| `WP_BUMP_SOFTSTART` | `1` | during a bump the target climbs 1 °C per cycle from the previous command, never below water + 3 (`bump-oploop` in the log); `0` = off |
| `WP_QMAX` | `6.0` | heat cap (kW) for every quarter of the plan, bumps included; lifted per quarter to the steady heat loss in frost, and during a bump never below the heat already delivered. Replaces `WP_BUMP_QMAX` (2026-11-15) |
| `WP_DQ_PENALTY` | `0` | EUR per kW that the planned heat changes from one quarter to the next, starts and stops included (`0` = off). See *Smooth plan* above |
| `WP_HW_LOW_ALERT` | `1` | alert `wp_hw_setpoint_low` (WordPress banner + HA push via `battery/alert`) when the Honeywell knob is below `WP_OVERRIDE_THRESHOLD` and the room is at least `WP_HW_LOW_MARGIN` above it for `WP_HW_LOW_HOLD_S`, outside a manual lowering; cleared once the knob is back. `0` = off |
| `WP_HW_LOW_MARGIN` / `WP_HW_LOW_HOLD_S` | `0.2` / `600` | see above; the P60 stops itself at about knob + 0.5 |

The planner needs numpy/scipy (in the wp_control image since 2026-11-03); wp_control imports it only
when `WP_PLANNER` is shadow or live, so the rules run without it. Fitting and backtests also run in
the battery_optimizer image (see the module docstrings).

## Running

```
docker compose restart      # code change (bind mount .:/app)
docker compose up -d        # change to .env or docker-compose.yml
```

Logs: `logs/debug_YYYY-MM-DD.log`. Tests: `test_wp_control_pub.py` (via `../test-all.sh`).

Measuring and replaying (read-only, inside the container):

```
docker compose exec wp_control python3 wp_tools.py report 2026-10-28 2026-11-01
docker compose exec wp_control python3 wp_tools.py replay "2026-10-31 00:00" "2026-11-01 00:00"
```

`report` is the fixed yardstick per day (kWh, COP, flow, starts, heat-pump-weighted price vs the day
average, hours with I at its ceiling) plus COP per outside-temperature bin. `replay` runs the logged
room/setpoint/outside/compressor rows through the real `room_comp_pi` / `decide_heat` twice, old rule
vs current defaults. It is open-loop: the room does not respond to the new flow, so it shows how I and
the flow target would have moved, not the comfort that would have followed. `I_log` vs `I_oud` checks
that the replay reproduces what actually ran.
