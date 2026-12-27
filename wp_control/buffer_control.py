"""buffer_control.py — when to store heat-pump heat in the 1000 L tank, and when to use it (2026-12-27).

PURE decision logic: no database, no MQTT. wp_control gathers the inputs every cycle, calls decide() and
valve_targets(), and (for now) only logs what it would do -- the valves are not switched (shadow mode).

The hydraulics (see the wp_control README, "Buffer valves"): relay l1 = the motorised valve (~20 s),
relay l2 = the thermal valve "R9" (Watts 22CX 230NC2: opens in 75 s, closes in 3 min).

    mode       l1  l2  water
    NORMAAL     0   0  through the radiators only; the tank is bypassed
    ONTLADEN    0   1  through the radiators, then the radiator return through the tank
    LADEN       1   1  as ONTLADEN, plus straight from the hot supply line through the tank
    (l1 on with l2 off short-circuits the radiators without using the tank: never produced here)

Why it pays (numbers of December 2026): heat-pump heat costs ~EUR 0.06/kWh (price / COP ~4); gas heat for
the hot water costs ~EUR 0.19/kWh (EUR 1.69/m3), and the tank preheats the hot water through its coil.
The tank loses ~5-7 W/K into an unheated bedroom, i.e. not wasted in winter. So: charge in cheap
quarters, use the heat in expensive ones, and keep enough in it for the shower.

The lesson of the charge test of 2026-12-11: with the tank open the P60 runs at full power on the cold
tank water, its outlet overshoots the target and it stops itself (1 h lockout). While charging, the flow
target must therefore be raised (charge_flow)."""
from datetime import timedelta

NORMAAL, ONTLADEN, LADEN = "NORMAAL", "ONTLADEN", "LADEN"
MODE_CODE = {NORMAAL: 0, ONTLADEN: 1, LADEN: 2}            # energy.buffer_shadow_mode

DEFAULTS = {
    "window_h": 24,          # price horizon to rank the current quarter in
    "cheap_q": 16,           # the cheapest 16 quarters (4 h) of that window count as cheap
    "exp_q": 16,             # the most expensive 16 quarters count as expensive
    "min_spread": 0.10,      # EUR/kWh between the cheap and the expensive block, else not worth it
    "store_gap": 5.0,        # charge only while the tank middle (T3) is this far below the supply
    "full_gap": 3.0,         # the tank is full when the return comes within this of the supply
    "room_margin": 0.3,      # no charging when the room is this far below its setpoint
    "dis_on_gap": 3.0,       # discharge when T3 is this much warmer than the radiator return (T7)
    "dis_off_gap": 1.5,      # ... and stop below this
    "min_dwell_min": 30,     # the thermal valve is slow: keep a mode at least this long
    "thermal_open_min": 5,   # open l2 this long before l1 (spec 75 s; 5 min = the next cycle)
    "charge_flow": 42.0,     # flow target while charging (the P60 stops itself on the old target)
}


def quarter(now):
    """The start of the quarter hour `now` falls in."""
    return now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)


def price_view(prices, now, cfg=DEFAULTS):
    """PURE: rank the current quarter among the prices of the next window_h hours.
    prices = {slot_start (naive local datetime): EUR/kWh}. Returns None when the window holds too few
    slots to rank in (less than cheap_q + exp_q), else a dict:
      now        the current quarter's price
      cheap_max  the highest price that still counts as cheap
      exp_min    the lowest price that still counts as expensive
      spread     mean of the expensive block minus mean of the cheap block
      cheap, expensive  whether the current quarter is in that block"""
    q = quarter(now)
    end = q + timedelta(hours=cfg["window_h"])
    win = sorted(p for s, p in prices.items() if q <= s < end)
    if q not in prices or len(win) < cfg["cheap_q"] + cfg["exp_q"]:
        return None
    lo, hi = win[:cfg["cheap_q"]], win[-cfg["exp_q"]:]
    p = prices[q]
    return {"now": p, "cheap_max": lo[-1], "exp_min": hi[0],
            "spread": round(sum(hi) / len(hi) - sum(lo) / len(lo), 4),
            "cheap": p <= lo[-1], "expensive": p >= hi[0]}


def decide(state, now, x, cfg=DEFAULTS):
    """PURE: the buffer mode for this cycle -> (mode, reason).

    state: {"mode": previous mode, "since": when it started} (missing = NORMAAL since ever).
    x: the inputs, any may be None:
      pv       price_view() result        running  the heat pump is running (bool)
      supply   P60 flow temperature       ret      P60 return temperature
      t3       tank lower-middle (T3)     t7       radiator return (T7)
      room     room temperature           sp       room setpoint
    Safety exits (tank full, room too cold, heat pump stopped, no data) leave a mode at once; a price
    change only after min_dwell_min, because each switch of the valves disturbs the flow (thermal valve: 75 s open, 3 min closed)."""
    prev = state.get("mode", NORMAAL)
    since = state.get("since")
    dwell_ok = since is None or now - since >= timedelta(minutes=cfg["min_dwell_min"])
    pv, t3 = x.get("pv"), x.get("t3")
    if pv is None or t3 is None:
        return NORMAAL, "geen prijs- of vatdata"
    worth = pv["spread"] >= cfg["min_spread"]
    supply, ret, t7 = x.get("supply"), x.get("ret"), x.get("t7")
    room, sp, running = x.get("room"), x.get("sp"), x.get("running")
    room_ok = room is None or sp is None or room >= sp - cfg["room_margin"]

    if prev == LADEN:
        if not running:
            return NORMAAL, "laden gestopt: warmtepomp draait niet"
        if supply is not None and ret is not None and ret >= supply - cfg["full_gap"]:
            return NORMAAL, f"vat vol: retour {ret} binnen {cfg['full_gap']:g} K van aanvoer {supply}"
        if not room_ok:
            return NORMAAL, f"laden gestopt: kamer {room} < {sp} - {cfg['room_margin']:g}"
        if (not pv["cheap"] or not worth) and dwell_ok:
            return NORMAAL, f"laden klaar: prijs {pv['now']:.3f} niet meer goedkoop"
        return LADEN, "laden loopt"

    if prev == ONTLADEN:
        if t7 is None or t3 < t7 + cfg["dis_off_gap"]:
            return NORMAAL, f"vat leeg: T3 {t3} < T7 {t7} + {cfg['dis_off_gap']:g}"
        if (not pv["expensive"] or not worth) and dwell_ok:
            return NORMAAL, f"ontladen klaar: prijs {pv['now']:.3f} niet meer duur"
        return ONTLADEN, "ontladen loopt"

    if not dwell_ok:
        return NORMAAL, "wacht: minimale tijd per stand"
    if pv["cheap"] and worth and running and room_ok and supply is not None and t3 <= supply - cfg["store_gap"]:
        return LADEN, (f"goedkoop {pv['now']:.3f} <= {pv['cheap_max']:.3f}, spreiding {pv['spread']:.3f}, "
                       f"T3 {t3} <= aanvoer {supply} - {cfg['store_gap']:g}")
    if pv["expensive"] and worth and t7 is not None and t3 >= t7 + cfg["dis_on_gap"]:
        return ONTLADEN, (f"duur {pv['now']:.3f} >= {pv['exp_min']:.3f}, spreiding {pv['spread']:.3f}, "
                          f"T3 {t3} >= T7 {t7} + {cfg['dis_on_gap']:g}")
    return NORMAAL, "geen reden om te laden of te ontladen"


def step(state, mode, now):
    """Update state for the chosen mode (since = start of the mode; l2_since = when l2 went on)."""
    if mode != state.get("mode", NORMAAL):
        state["mode"], state["since"] = mode, now
    if mode in (LADEN, ONTLADEN):
        if state.get("l2_since") is None:
            state["l2_since"] = now
    else:
        state["l2_since"] = None
    return state


def valve_targets(state, now, cfg=DEFAULTS):
    """PURE: (l1, l2) for the current state. l2 follows the mode at once; l1 only after l2 has been on
    thermal_open_min, so charging never starts as l1-without-l2 (radiators short-circuited)."""
    mode = state.get("mode", NORMAAL)
    l2 = 1 if mode in (LADEN, ONTLADEN) else 0
    l2_since = state.get("l2_since")
    l1 = 1 if (mode == LADEN and l2_since is not None
               and now - l2_since >= timedelta(minutes=cfg["thermal_open_min"])) else 0
    return l1, l2


def charge_flow(planned_flow, cap, cfg=DEFAULTS):
    """The flow target while charging: at least charge_flow, never above the cap."""
    base = planned_flow if planned_flow is not None else 0.0
    return round(min(cap, max(base, cfg["charge_flow"])), 1)
