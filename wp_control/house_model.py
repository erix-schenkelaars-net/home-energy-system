#!/usr/bin/env python3
"""house_model.py — thermal model of the house and the heat pump, for the WP planner.

Pure Python (no numpy) so wp_control can use it without extra packages. Fitted by
fit_house_model.py; the fitted values live in house_model_params.json.

House: two nodes, room air (Tr) and building mass (Tm):

    Cr dTr/dt = Q + g*PV + gains(hour) - H*(Tr - Tm) - Ur*(Tr - To)
    Cm dTm/dt =               H*(Tr - Tm) - Um*(Tm - To)

    Q      heat delivered by the heat pump (kW, its own output_power reading)
    PV     PV output (kW), a stand-in for sun through the windows until there is an irradiance input
    gains  internal heat with a fixed daily rhythm (kW). Fitted 2026-11-03: about -0.7 kW at night
           (bedroom window open) and +0.4 kW in the morning
    To     outside temperature (sensor 5, KNMI forecast as fallback)

Heat pump: COP is linear in outside and flow temperature (fitted on running samples); the flow
temperature needed for a given heat follows from the emitter, Q = k*(Tw_mean - Tr).

The mass temperature is never measured. `observe_mass` estimates it from the measured room
temperature, which is how a prediction is started from "now".
"""
import json
import math
import os

PARAMS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "house_model_params.json")
DT_5MIN = 5 / 60


def load_params(path=PARAMS_FILE):
    with open(path) as fh:
        return json.load(fh)


def gains(p, hour):
    """Internal heat (kW) at a given hour of day (float), as a 24 h + 12 h harmonic."""
    w = 2 * math.pi * hour / 24
    return (p["q0"] + p["a1"] * math.cos(w) + p["b1"] * math.sin(w)
            + p["a2"] * math.cos(2 * w) + p["b2"] * math.sin(2 * w))


def ua(p):
    """Steady-state heat loss (kW/K): room -> outside, plus room -> mass -> outside in series (the
    mass settles between room and outside). With the 2026-11-06 fit: 0.125 + 0.126 = 0.251 kW/K.
    (Ur + Um = 0.261, the "UA 262" in the fit notes, is the loss while the mass is still at room
    temperature; the series value is what a long cold spell asks.)"""
    return p["Ur"] + p["Um"] * p["H"] / (p["H"] + p["Um"])


def step(p, tr, tm, t_out, q, pv, hour, dt):
    """One explicit step of the house model. Returns (tr, tm) after dt hours."""
    flow_rm = p["H"] * (tr - tm)
    tr_n = tr + dt / p["Cr"] * (q + p["g"] * pv + gains(p, hour) - flow_rm - p["Ur"] * (tr - t_out))
    tm_n = tm + dt / p["Cm"] * (flow_rm - p["Um"] * (tm - t_out))
    return tr_n, tm_n


def observe_mass(p, room, t_out, dt=DT_5MIN, tm0=None):
    """Mass-temperature estimate driven by the MEASURED room temperature (a list per dt).

    Starts at the first room value unless tm0 is given; a few days of history are needed before
    the estimate is independent of that start (the mass time constant is days)."""
    tm = room[0] if tm0 is None else tm0
    out = [tm]
    for i in range(len(room) - 1):
        tm = tm + dt / p["Cm"] * (p["H"] * (room[i] - tm) - p["Um"] * (tm - t_out[i]))
        out.append(tm)
    return out


def predict(p, tr0, tm0, t_out, q, pv, hours, dt=DT_5MIN):
    """Room temperatures over a horizon, from (tr0, tm0) and per-step inputs. Same length as t_out."""
    tr, tm = tr0, tm0
    out = [tr]
    for i in range(len(t_out) - 1):
        tr, tm = step(p, tr, tm, t_out[i], q[i], pv[i], hours[i], dt)
        out.append(tr)
    return out


# ---------------------------------------------------------------- heat pump
def flow_for_heat(w, room, q):
    """Supply (outlet) temperature the heat pump needs to deliver q kW into a room at `room`."""
    return room + q / w["k_emitter"] + w["spread"] / 2


def flow_cap_auto(params, floor, t_out, headroom, lo, hi):
    """PURE: the flow cap (°C) the weather needs: the supply that holds `floor` at `t_out` in steady
    state (heat loss ua * (floor - t_out) minus the mean internal gains, through the emitters) plus
    `headroom`, clamped to [lo, hi]. On mild days the cap stays at lo (the peak guard of 2026-11-17:
    9 kW at 50 °C after a bump); in frost it is never what keeps the room under the floor (2026-11-23:
    42 °C holds 21.8 only down to about +3 °C, at -1 °C the room would settle near 19.7). floor or
    t_out None -> lo, the fixed cap as before."""
    if floor is None or t_out is None:
        return lo
    p, w = params["house"], params["heat_pump"]
    need = max(0.0, ua(p) * (floor - t_out) - p["q0"])
    return round(min(hi, max(lo, flow_for_heat(w, floor, need) + headroom)), 1)


def q_min_at(w, t_out):
    """Lowest heat (kW) the P60 can sustain while running, at an outside temperature.

    Its minimum compressor speed gives more heat in the cold: p10 of running output 2026-10-23..11-06
    was ~2.4 kW at 3-5 °C and ~1.4 kW at 6-8 °C. Planning below that makes the P60 overshoot the
    target and stop itself for an hour (11-06 09:36: plan 1.5 kW -> target 30.8 at a supply of 34.6).
    q_min_cold at or below q_min_cold_c, q_min at or above q_min_warm_c, linear in between; without
    the cold keys just q_min."""
    lo, hi = w.get("q_min_cold_c"), w.get("q_min_warm_c")
    cold = w.get("q_min_cold")
    if cold is None or lo is None or hi is None or t_out is None or hi <= lo:
        return w["q_min"]
    if t_out <= lo:
        return cold
    if t_out >= hi:
        return w["q_min"]
    return cold + (w["q_min"] - cold) * (t_out - lo) / (hi - lo)


def q_max_at(w, t_out):
    """Highest heat (kW) the P60 delivers at full compressor speed, at an outside temperature.

    Measured 2026-11-20..11-27 (status heating, > 5400 rpm, so defrosts excluded -- the planner counts
    those separately): ~5.8 kW at -3 C, 6.3 at -2, 6.7 at 0, 7.3 at +2. It never reached the old
    WP_QMAX of 8. Linear: q_max_c0 + q_max_cto * t_out, never below q_min_at, never above q_max.
    Without the keys just q_max (the behaviour before 11-27)."""
    c0, cto = w.get("q_max_c0"), w.get("q_max_cto")
    if c0 is None or cto is None or t_out is None:
        return w["q_max"]
    return min(w["q_max"], max(q_min_at(w, t_out), c0 + cto * t_out))


def q_emitter(w, room, flow):
    """Heat (kW) the radiators give off at a supply temperature: the inverse of flow_for_heat."""
    return max(0.0, w["k_emitter"] * (flow - room - w["spread"] / 2))


def cop(w, t_out, t_flow):
    """COP at an outside and supply temperature, kept in a sane range."""
    return min(max(w["cop_c0"] + w["cop_cto"] * t_out + w["cop_ctw"] * t_flow, 1.5), 7.0)


def electric_kw(w, room, t_out, q):
    """Electric input for q kW of heat (0 when off)."""
    if q <= 0:
        return 0.0
    return q / cop(w, t_out, flow_for_heat(w, room, q))
