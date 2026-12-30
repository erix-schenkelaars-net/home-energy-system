"""buffer_control.py — when to store heat-pump heat in the 1000 L tank, and when to use it (2026-12-27).

PURE decision logic: no database, no MQTT. wp_control gathers the inputs every cycle, calls decide() and
valve_targets(), then switches the valves and adjusts the flow target (WP_BUFFER=live, since 2026-12-28)
or only logs what it would do (shadow).

The hydraulics (see the wp_control README, "Buffer valves"): relay l1 = the motorised valve (~20 s),
relay l2 = the thermal valve "R9" (Watts 22CX 230NC2: opens in 75 s, closes in 3 min).

    mode       l1  l2  water
    NORMAAL     0   0  through the radiators only; the tank is bypassed
    ONTLADEN    0   1  through the radiators, then the radiator return through the tank, with a lowered
                       flow target so the return comes back colder than the tank top
    LADEN       1   1  as ONTLADEN, plus straight from the hot supply line through the tank
    VOORONTLADEN 0  1  as ONTLADEN, in the hours before a cheap block, with a lowered flow target
    (l1 on with l2 off short-circuits the radiators without using the tank: never produced here)

Why it pays (numbers of December 2026): heat-pump heat costs ~EUR 0.06/kWh (price / COP ~4); gas heat for
the hot water costs ~EUR 0.19/kWh (EUR 1.69/m3), and the tank preheats the hot water through its coil.
The tank loses ~5-7 W/K into an unheated bedroom, i.e. not wasted in winter. So: charge in cheap
quarters, use the heat in expensive ones, and keep enough in it for the shower.

The lesson of the charge test of 2026-12-11: with the tank open the P60 runs at full power on the cold
tank water, its outlet overshoots the target and it stops itself (1 h lockout). While charging, the flow
target must therefore be raised (charge_flow).

The lesson of 2026-12-30: the tank was charged to ~39 °C at night and the expensive block at 17:00 got
nothing from it. The spread rule had switched discharging off once tomorrow's prices came in (irrelevant for
heat already paid for), and by then losses and a shower had cooled the top to 34 °C, below the 35 °C return
of a 37 °C flow. Since then discharging (a) starts as soon as the price is clearly above what the tank was
charged at, so the heat is used before it is lost, and (b) lowers the flow target towards the tank top, so
the radiator return comes back colder than the tank and the tank can deliver (Erik's idea: heat with what
the top holds, even if that is lower than we would ideally heat with)."""
from datetime import timedelta

NORMAAL, ONTLADEN, LADEN, VOORONTLADEN = "NORMAAL", "ONTLADEN", "LADEN", "VOORONTLADEN"
MODE_CODE = {NORMAAL: 0, ONTLADEN: 1, LADEN: 2, VOORONTLADEN: 3}   # energy.buffer_shadow_mode
THROUGH_TANK = (ONTLADEN, LADEN, VOORONTLADEN)                    # modes with l2 open

DEFAULTS = {
    "window_h": 24,          # price horizon to rank the current quarter in
    "cheap_q": 16,           # the cheapest 16 quarters (4 h) of that window count as cheap
    "exp_q": 16,             # the most expensive 16 quarters count as expensive
    "min_spread": 0.10,      # EUR/kWh between the cheap and the expensive block, else not worth it
    "store_gap": 5.0,        # charge only while the tank middle (T3) is this far below the supply
    "full_gap": 3.0,         # the tank is full when the return comes within this of the supply ...
    "full_settle_min": 10,   # ... judged only this long after charging starts (l1 open 5 min, water through the
                             # tank): on 2026-12-29 the first cycle saw warm radiator water and stopped 8 tries
    "room_margin": 0.3,      # no charging when the room is this far below its setpoint
    "t7_offset": 2.3,        # T7 reads this much below the P60 inlet with the valves closed (20-27 Dec)
    "dis_on_gap": 1.0,       # discharge when the tank top (T6) is this much warmer than the real return (the
                             # P60 inlet with the valves closed); the lowered flow target then widens the gap
    "dis_off_gap": 0.5,      # ... and stop below this (the tank then adds nothing to the return)
    "dis_settle_min": 5,     # after opening l2, give the water this long to flow before judging the gain
    "dis_gain_min": 0.5,     # stop when the P60 inlet is less than this above the corrected T7
    "cheap_tol": 0.01,       # EUR/kWh: a quarter this close to the cheap block counts as cheap too (on
                             # 2026-12-30 a flat night was cut in two by 0.143 vs 0.142)
    "ref_h": 18,             # what the tank was charged at: the mean of the cheap_q cheapest quarters of
                             # the last ref_h hours (stateless, so it survives a restart)
    "dis_price_gap": 0.08,   # discharge when the price is at least this much above that charge price
    "floor_margin": 0.2,     # stop discharging when the room comes this close to the planner's comfort floor
    "min_dwell_min": 30,     # the thermal valve is slow: keep a mode at least this long
    "thermal_open_min": 5,   # open l2 this long before l1 (spec 75 s; 5 min = the next cycle)
    "charge_flow": 42.0,     # flow target while charging (the P60 stops itself on the old target)
    # Pre-discharge (2026-12-28): use the tank's low leftover heat in the hours before a cheap block, so the
    # charge starts on a cold tank (better COP) and the house is heated from the tank meanwhile. The flow
    # target is lowered, so the radiator return comes back colder and can take heat from a ~30-35 °C tank.
    "pre_h": 3.0,            # start at most this long before the cheap block
    "pre_on_gap": 1.0,       # start when T6 is this much above the real return: the lowered flow target then
                             # widens the gap itself (2 K missed the whole window on 2026-12-29 at 1.5 K)
    "pre_end_min": 60,       # stop this long before it: a P60 that stops locks out for ~60 min
    "pre_flow_gap": 3.0,     # flow target = tank top minus this ...
    "flow_min": 28.0,        # ... but not below this
    "pre_flow_step": 1.0,    # lower the flow target by at most this per cycle (no sudden drop)
    "pump_min_w": 10.0,      # the P60 circulation pump runs when its control plug draws more than this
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
      cheap, expensive  whether the current quarter is in that block (cheap with cheap_tol)
      charge_ref the mean of the cheap_q cheapest quarters of the last ref_h hours: what heat now in the
                 tank was charged at (None when too few past quarters are known)"""
    q = quarter(now)
    end = q + timedelta(hours=cfg["window_h"])
    win = sorted(p for s, p in prices.items() if q <= s < end)
    if q not in prices or len(win) < cfg["cheap_q"] + cfg["exp_q"]:
        return None
    lo, hi = win[:cfg["cheap_q"]], win[-cfg["exp_q"]:]
    p = prices[q]
    cheap_max = lo[-1] + cfg["cheap_tol"]
    slots = sorted((s, v) for s, v in prices.items() if q <= s < end)
    first_cheap = next((s for s, v in slots if v <= cheap_max), None)
    past = sorted(v for s, v in prices.items() if q - timedelta(hours=cfg["ref_h"]) <= s < q)[:cfg["cheap_q"]]
    return {"now": p, "cheap_max": round(cheap_max, 4), "exp_min": hi[0],
            "spread": round(sum(hi) / len(hi) - sum(lo) / len(lo), 4),
            "cheap": p <= cheap_max, "expensive": p >= hi[0],
            "charge_ref": round(sum(past) / len(past), 4) if len(past) == cfg["cheap_q"] else None,
            # minutes from now until the first cheap quarter, and whether an expensive one comes before it
            "cheap_in_min": None if first_cheap is None else (first_cheap - now).total_seconds() / 60,
            "exp_before_cheap": first_cheap is not None and any(v >= hi[0] for s, v in slots if s < first_cheap)}


def decide(state, now, x, cfg=DEFAULTS):
    """PURE: the buffer mode for this cycle -> (mode, reason).

    state: {"mode": previous mode, "since": when it started} (missing = NORMAAL since ever).
    x: the inputs, any may be None:
      pv       price_view() result        running  the heat pump is running (bool)
      supply   P60 flow temperature       ret      P60 return temperature
      t3       tank lower-middle (T3)     t7       radiator return before the tank (T7)
      t6       tank top (T6): where the discharge water leaves the tank, towards the P60
      room     room temperature           sp       room setpoint
      pump     the P60 circulation pump runs (bool, None = unknown)
      floor    the planner's comfort floor for the room now (None = unknown: then the setpoint rule)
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
    floor = x.get("floor")
    # discharging lets the room drift down towards the comfort floor (that is what the floor is for); the
    # setpoint rule would block it whenever the planner pre-heats above the setpoint's margin
    dis_room_ok = room_ok if floor is None or room is None else room >= floor + cfg["floor_margin"]
    # worth discharging: the price is clearly above what the tank was charged at; without that history
    # (just after a restart with few past prices) the old rule: an expensive quarter with enough spread
    ref = pv.get("charge_ref")
    dear = (pv["now"] - ref >= cfg["dis_price_gap"]) if ref is not None \
        else (pv["expensive"] and worth)
    cin = pv.get("cheap_in_min")
    charge_soon = worth and cin is not None and cin < cfg["pre_end_min"]

    if prev == LADEN:
        if not running:
            return NORMAAL, "laden gestopt: warmtepomp draait niet"
        charging_settled = since is None or now - since >= timedelta(minutes=cfg["full_settle_min"])
        if charging_settled and supply is not None and ret is not None and ret >= supply - cfg["full_gap"]:
            return NORMAAL, f"vat vol: retour {ret} binnen {cfg['full_gap']:g} K van aanvoer {supply}"
        if not room_ok:
            return NORMAAL, f"laden gestopt: kamer {room} < {sp} - {cfg['room_margin']:g}"
        if (not pv["cheap"] or not worth) and dwell_ok:
            return NORMAAL, f"laden klaar: prijs {pv['now']:.3f} niet meer goedkoop"
        return LADEN, "laden loopt"

    # Discharge (2026-12-28): the radiator return enters the tank at the bottom and leaves at the top, so
    # the P60 inlet then reads ~T6. T7 reads t7_offset low (sensor), so it is corrected first. The old rule
    # (T3 vs raw T7) stopped after 15 min twice while the tank still raised the P60 inlet by 2.5 K.
    t7c = None if t7 is None else t7 + cfg["t7_offset"]
    top = x.get("t6") if x.get("t6") is not None else t3
    pump = x.get("pump")
    if prev in (ONTLADEN, VOORONTLADEN):
        settled = since is not None and now - since >= timedelta(minutes=cfg["dis_settle_min"])
        if t7c is None or top < t7c + cfg["dis_off_gap"]:
            return NORMAAL, f"vat leeg: T6 {top} < T7 {t7}+{cfg['t7_offset']:g} + {cfg['dis_off_gap']:g}"
        if settled and pump is False:
            return NORMAAL, "pomp P60 staat stil: geen stroming door het vat"
        if settled and ret is not None and ret < t7c + cfg["dis_gain_min"]:
            return NORMAAL, (f"vat levert niet meer: P60-retour {ret} < T7 {t7}+{cfg['t7_offset']:g} "
                             f"+ {cfg['dis_gain_min']:g}")
        if prev == ONTLADEN:
            if not dis_room_ok:
                return NORMAAL, (f"ontladen gestopt: kamer {room} < comfortgrens {floor} + {cfg['floor_margin']:g}"
                                 if floor is not None else f"ontladen gestopt: kamer {room} < {sp} - {cfg['room_margin']:g}")
            if charge_soon:
                return NORMAAL, f"ontladen klaar: goedkoop blok over {round(cin)} min (P60 vrij om te laden)"
            if not dear and dwell_ok:
                return NORMAAL, f"ontladen klaar: prijs {pv['now']:.3f} niet meer hoog genoeg"
            return ONTLADEN, "ontladen loopt"
        if not room_ok:
            return NORMAAL, f"voorontladen gestopt: kamer {room} < {sp} - {cfg['room_margin']:g}"
        if pv["cheap"] or cin is None or cin < cfg["pre_end_min"]:
            return NORMAAL, f"voorontladen klaar: goedkoop blok over {cin if cin is None else round(cin)} min"
        if pv["expensive"]:
            return ONTLADEN, f"duur {pv['now']:.3f}: voorontladen wordt ontladen"
        return VOORONTLADEN, "voorontladen loopt"

    if not dwell_ok:
        return NORMAAL, "wacht: minimale tijd per stand"
    if pv["cheap"] and worth and running and room_ok and supply is not None and t3 <= supply - cfg["store_gap"]:
        return LADEN, (f"goedkoop {pv['now']:.3f} <= {pv['cheap_max']:.3f}, spreiding {pv['spread']:.3f}, "
                       f"T3 {t3} <= aanvoer {supply} - {cfg['store_gap']:g}")
    # with the valves closed (NORMAAL) the P60 inlet IS the radiator return: measure it rather than correct T7
    real_ret = ret if ret is not None else t7c
    if (dear and not charge_soon and dis_room_ok and pump is not False and real_ret is not None
            and top >= real_ret + cfg["dis_on_gap"]):
        basis = (f"laadprijs {ref:.3f} + {cfg['dis_price_gap']:g}" if ref is not None
                 else f"duur >= {pv['exp_min']:.3f}, spreiding {pv['spread']:.3f}")
        return ONTLADEN, f"prijs {pv['now']:.3f} >= {basis}, T6 {top} >= retour {real_ret} + {cfg['dis_on_gap']:g}"
    if (worth and not pv["cheap"] and not pv["expensive"] and cin is not None
            and cfg["pre_end_min"] <= cin <= cfg["pre_h"] * 60 and not pv.get("exp_before_cheap")
            and running and room_ok and pump is not False and t7c is not None and top >= t7c + cfg["pre_on_gap"]):
        return VOORONTLADEN, (f"goedkoop blok over {round(cin)} min, spreiding {pv['spread']:.3f}, "
                              f"T6 {top} >= T7 {t7}+{cfg['t7_offset']:g} + {cfg['pre_on_gap']:g}")
    return NORMAAL, "geen reden om te laden of te ontladen"


def step(state, mode, now):
    """Update state for the chosen mode (since = start of the mode; l2_since = when l2 went on)."""
    if mode != state.get("mode", NORMAAL):
        state["mode"], state["since"] = mode, now
    if mode in THROUGH_TANK:
        if state.get("l2_since") is None:
            state["l2_since"] = now
    else:
        state["l2_since"] = None
    return state


def valve_targets(state, now, cfg=DEFAULTS):
    """PURE: (l1, l2) for the current state. l2 follows the mode at once; l1 only after l2 has been on
    thermal_open_min, so charging never starts as l1-without-l2 (radiators short-circuited)."""
    mode = state.get("mode", NORMAAL)
    l2 = 1 if mode in THROUGH_TANK else 0
    l2_since = state.get("l2_since")
    l1 = 1 if (mode == LADEN and l2_since is not None
               and now - l2_since >= timedelta(minutes=cfg["thermal_open_min"])) else 0
    return l1, l2


def charge_flow(planned_flow, cap, cfg=DEFAULTS):
    """The flow target while charging: at least charge_flow, never above the cap."""
    base = planned_flow if planned_flow is not None else 0.0
    return round(min(cap, max(base, cfg["charge_flow"])), 1)


def pre_flow(planned_flow, top, last, cfg=DEFAULTS):
    """PURE: the lowered flow target while discharging or pre-discharging: tank top minus pre_flow_gap, not below flow_min,
    never above the planner's own target, and at most pre_flow_step lower than the last one we sent
    (a sudden drop below the water temperature stops the P60). last = None on the first cycle."""
    if planned_flow is None or top is None:
        return planned_flow
    target = min(planned_flow, max(cfg["flow_min"], top - cfg["pre_flow_gap"]))
    start = planned_flow if last is None else min(last, planned_flow)
    return round(max(target, start - cfg["pre_flow_step"]), 1)
