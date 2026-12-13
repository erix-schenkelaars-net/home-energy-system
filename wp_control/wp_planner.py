#!/usr/bin/env python3
"""wp_planner.py — plan the heat pump 36 h ahead at minimum cost within the comfort bounds.

Per quarter it decides on/off and the heat Q (kW) on top of house_model:
  * house dynamics (room + mass, exact for the linear model at 5-min sub-steps)
  * electricity = Q / COP(outside, supply), supply rising with Q (emitter), so heat costs more per kWh
    the harder the heat pump runs -- a convex curve, modelled with tangent lines
  * Q between q_min (higher in the cold, house_model.q_min_at) and q_max while on; a start costs START_COST (efficiency lost on short runs)
  * after every stop the P60 refuses to restart for ~60 min (measured 2026-11-03): modelled as a hard
    minimum off-time, including a lockout still running at the start of the plan
  * below ~3.6 °C the P60 defrosts; the expected heat that costs (defrost_loss_kw, by outside temperature
    and humidity) is subtracted from what reaches the house in every quarter it runs (2026-11-25)
  * comfort: room >= WP_COMFORT_MIN band + MARGIN, soft with a high penalty so the plan stays feasible;
    upward band steps are ramps (comfort_floors) and the floor is briefly lowered after a defrost
    (defrost_relax), so neither forces heat into the last quarters before a deadline
Objective: sum(price * electricity) + start costs + comfort penalties.

Needs numpy/scipy. Not wired into wp_control yet: run `backtest` to see what it would have done.

  docker compose run --rm --no-deps -T -v ../wp_control:/wp --entrypoint python3 energy_simulator \
      /wp/wp_planner.py backtest 2026-11-02 [DAY...] [--realistic] [--out DIR]   (from ~/docker/battery_optimizer)
  --realistic: plan on what was known then (KNMI temperature + PV forecast, prices only once published)
"""
import math
import os
import sys
from datetime import datetime, timedelta

import numpy as np
from scipy.optimize import milp, LinearConstraint, Bounds

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import house_model as hm  # noqa: E402

DT = 0.25                    # h per slot
SUB = 3                      # 5-min sub-steps per slot for the house dynamics
# K above the comfort minimum. 0.2 was the model's p90 error at 12 h (~0.24 K); part of that error turned
# out to be defrosts the plan did not know about (2026-11-25, now DEFROST_* below), so WP_PLAN_MARGIN can
# be set lower to see whether the model holds the floor without it.
MARGIN = float(os.environ.get("WP_PLAN_MARGIN", "0.2"))
START_COST = 0.10            # EUR per start
# EUR per kW that Q changes from one quarter to the next (WP_DQ_PENALTY, 0 = off). The electricity cost is
# a set of tangent lines, so the cheapest Q sits on their 0.5 kW kinks and hops between them from quarter
# to quarter and from re-plan to re-plan; each hop is ~2.3 C of flow target, which the P60 answers with a
# power spike or the drop brake has to catch. A small price per kW of change keeps Q steady unless the
# saving is real. A start or stop counts as a change too (on top of START_COST), so stopping is never a
# way around the penalty.
DQ_PENALTY = float(os.environ.get("WP_DQ_PENALTY", "0"))
COMFORT_PENALTY = 50.0       # EUR per K below the bound per hour: high, the bands are a hard floor (soft only so a plan exists)
OVERHEAT_MAX = 23.5          # soft upper bound
PENALTY_RAMP_SLOTS = 8       # first 2 h: comfort penalty AND margin ramp up from ~0, so a small deficit
                             # "now" is recovered calmly instead of with full power at a poor COP
                             # (backtest 2026-11-03: 8-10 kW spikes for 0.1-0.2 K)
BIAS_HOURS = 6               # forecast-vs-sensor offset measured over this many hours ...
BIAS_DECAY_H = 12            # ... and faded out over the horizon with this time constant
TANGENTS = tuple(x / 2 for x in range(3, 21))   # 1.5 .. 10 kW every 0.5: coarser lines made the plan stick to their kinks
# One heat cap for the whole plan, bumps included (2026-11-15, replaces WP_BUMP_QMAX). Low and long is
# the better COP (10-30: 3.99 -> 4.41 with longer, lower runs), and a bump lasts an hour: 10 kW at 50 °C
# does not reach 23 °C in that hour anyway, it mostly buys a poor COP (11-07: three bumps, 30-60 min at
# 7-8 kW, ~EUR 1.50). Per quarter the cap is lifted to the house's steady heat loss at that quarter's
# floor and forecast outside temperature (heat_cap), so in frost it never makes the floor unreachable:
# at 0.251 kW/K, 6 kW holds 21.7 down to about -2 °C, 19.5 at night down to about -4.4 °C.
QMAX = float(os.environ.get("WP_QMAX", "6.0"))
# K the room setpoint sent to the P60 stays above the measured room while the plan wants heat (see live_decision)
ROOM_SP_ABOVE = float(os.environ.get("WP_ROOM_SP_ABOVE", "0.5"))
# A bump needs at least this long after the restart lockout, else it is left out of the plan. 11-08: stop
# at 16:00, bump at 16:09 until 17:09: the only quarter it could still act on was 17:00, so the plan
# bought 5 kW at EUR 0.50 for a 22.8 floor it could never reach.
BUMP_MIN_USABLE_MIN = float(os.environ.get("WP_BUMP_MIN_USABLE_MIN", "30"))
DEFAULT_COMFORT = "07:00-09:00=20.8,09:00-13:00=21.3,13:00-16:00=21.7,16:00-01:00=20.5,01:00-07:00=19.5"
# An upward step in the comfort bands becomes a staircase of COMFORT_STEP_K per quarter, centred on the
# step: at the moment of the step half of it is made, the rest in the quarters after. If that takes
# longer than COMFORT_RAMP_MAX_MIN, the stairs are COMFORT_STEP_MAX_K high; if even that is too long
# (18.0 -> 20.8 in the morning), the staircase starts higher so it still fits. The 0.5 K steps were the
# Honeywell clock's; as a hard floor at 09:00 they made the plan cram heat into the last quarters before
# the step, whatever the price (2026-11-14: 6.8 kW at 50 °C in 08:15-08:45). COMFORT_STEP_K 0 = hard steps.
COMFORT_STEP_K = float(os.environ.get("WP_COMFORT_STEP_K", "0.1"))
COMFORT_STEP_MAX_K = float(os.environ.get("WP_COMFORT_STEP_MAX_K", "0.2"))
COMFORT_RAMP_MAX_MIN = float(os.environ.get("WP_COMFORT_RAMP_MAX_MIN", "120"))
# After a defrost the floor is lowered by DEFROST_RELAX_K for DEFROST_RELAX_H hours after its end (then
# back by COMFORT_STEP_K per quarter), so the heat a defrost missed (~1-1.5 kWh, ~0.1 K room) is made up in
# the cheapest hours instead of right away at full power. Not cumulative: repeated defrosts only extend
# the window, the floor is never more than DEFROST_RELAX_K lower. 0 = off.
# Expected defrost loss (2026-11-25). The plan assumed every planned kW reached the house; below ~4 °C
# the house got only 88-91 % of it (11-22..11-24), the rest went into defrosts: each one takes ~1.7 kWh
# of heat (the reverse cycle pulls heat back out of the water, plus the minutes without output). The
# frequency was fitted on 11-15..11-25 (28 defrosts, 225 running hours) against the P60's OWN outside
# sensor -- it decides on that, not on ours (Poisson fit: nll 115 vs 128 on sensor 5) -- and the
# humidity of outdoor sensor 5:
#     defrosts per running hour = RATE * max(0, T0 - T) * (1 + RH_COEF * (RH - RH_REF) / 10)
# RATE 0.111, T0 3.6 °C: one every ~2.5 h at 0 °C, ~1.6 h at -2 °C, none above ~3.6 °C. The humidity
# term (+26 % per +10 % RH) is the fitted value but not yet significant on 28 defrosts; refit once
# wp_shadow_outside_rh_pct has a winter behind it. While running, the P60 sensor reads like sensor 5
# (mean -0.05 K), so the planner applies this to its (bias-corrected) forecast. The planner subtracts
# rate * DEFROST_KWH as kW from the heat that reaches the house in every quarter it runs; electricity
# stays on the full Q. The exact moment is not predictable enough to plan on (a frost accumulator hit
# the next defrost within 60 min in ~45 % of cases), so the loss is spread as an expectation; the
# accumulator is only logged (frost_eta) so its quality can be measured. DEFROST_KWH 0 = off.
DEFROST_RATE = float(os.environ.get("WP_DEFROST_RATE", "0.111"))
DEFROST_T0 = float(os.environ.get("WP_DEFROST_T0", "3.6"))
DEFROST_RH_COEF = float(os.environ.get("WP_DEFROST_RH_COEF", "0.26"))
DEFROST_RH_REF = float(os.environ.get("WP_DEFROST_RH_REF", "85"))
DEFROST_KWH = float(os.environ.get("WP_DEFROST_KWH", "1.7"))
DEFROST_RH_HOURS = float(os.environ.get("WP_DEFROST_RH_HOURS", "6"))   # measured RH used this far ahead, then RH_REF
DEFROST_MIN_GAP_MIN = 100    # shortest gap between two defrosts seen (11-15..11-25: min 100, median 185 min)
DEFROST_RELAX_K = float(os.environ.get("WP_DEFROST_RELAX_K", "0.2"))
DEFROST_RELAX_H = float(os.environ.get("WP_DEFROST_RELAX_H", "4"))
# The comfort bands move with the outside temperature: floor + SLOPE * (TREF - outside), clamped to
# [-ADJ_DOWN, +ADJ_UP]. At the same air temperature a frosty day feels colder (cold windows and outside
# walls radiate less back, cold air falls off the glass), a mild day warmer. 2026-11-23: 21.4 felt cold at
# ~0 C outside, fine the days before. "Outside" is the mean of the last COMFORT_OUT_AVG_H hours (sensor
# history, then the corrected forecast), because walls follow the weather slowly and a single cold hour
# should not move the floor. SLOPE 0 = off (the bands as they are).
COMFORT_TREF = float(os.environ.get("WP_COMFORT_TREF", "5.0"))
COMFORT_SLOPE = float(os.environ.get("WP_COMFORT_SLOPE", "0"))
COMFORT_ADJ_UP = float(os.environ.get("WP_COMFORT_ADJ_UP", "0.5"))
COMFORT_ADJ_DOWN = float(os.environ.get("WP_COMFORT_ADJ_DOWN", "0.3"))
COMFORT_OUT_AVG_H = float(os.environ.get("WP_COMFORT_OUT_AVG_H", "6"))
FLOW_CAP_AHEAD = 4           # auto flow cap: look this many quarters ahead for the floor (auto_flow_cap)
DEFROST_GAP_K = 2.0          # flow this much below return with the compressor on = defrost (see defrost_from_rows)
DEFROST_MIN_ROWS = 2         # in at least this many consecutive 5-min rows


# ---------------------------------------------------------------- comfort bands
def parse_comfort(spec):
    """'HH:MM-HH:MM=t,...' -> list of (start_min, end_min, t). A band may run past midnight."""
    bands = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        rng, t = part.split("=")
        a, b = rng.split("-")
        m = lambda s: int(s[:2]) * 60 + int(s[3:5])
        bands.append((m(a), m(b), float(t)))
    return bands


def comfort_min(bands, when):
    """Comfort minimum at a datetime, or None when no band covers it."""
    mm = when.hour * 60 + when.minute
    for a, b, t in bands:
        if (a <= mm < b) if a < b else (mm >= a or mm < b):
            return t
    return None


def comfort_staircase(lo, hi, step=None, step_max=None, max_q=None):
    """PURE: the stairs for an upward step lo -> hi: (start, stair height, number of stairs n, stairs
    already made at the moment of the step). Stairs of `step`; if more than max_q quarters, of
    `step_max`; if still too many, it starts at hi - max_q * step_max instead of lo."""
    step = COMFORT_STEP_K if step is None else step
    step_max = COMFORT_STEP_MAX_K if step_max is None else step_max
    max_q = int(COMFORT_RAMP_MAX_MIN // 15) if max_q is None else max_q
    n = math.ceil((hi - lo) / step - 1e-9)
    if n > max_q:
        step = step_max
        n = math.ceil((hi - lo) / step - 1e-9)
    if n > max_q:
        n, lo = max_q, hi - max_q * step
    return lo, step, n, math.ceil(n / 2)


def comfort_floors(bands, times, step=None, step_max=None, max_q=None):
    """PURE: the comfort floor per time in `times` (consecutive quarters). Every upward step at T
    (lo -> hi) becomes a staircase (comfort_staircase) centred on T: at T half of it is made (rounded
    up), it starts `half` quarters before T and reaches hi n - half quarters after. Downward steps and
    the end of a band apply at once (they never ask for heat). A band that starts after a period
    without one is a step from 0.5 K below it. step <= 0 -> the bands as they are."""
    step = COMFORT_STEP_K if step is None else step
    max_q = int(COMFORT_RAMP_MAX_MIN // 15) if max_q is None else max_q
    if step <= 0 or not times:
        return [comfort_min(bands, t) for t in times]
    q = timedelta(minutes=15)
    grid = [times[0] + q * j for j in range(-max_q - 1, len(times) + max_q + 1)]
    base = [comfort_min(bands, t) for t in grid]
    off = max_q + 1                                  # grid index of times[0]
    out = list(base[off:off + len(times)])
    for i in range(1, len(grid)):
        hi, prev = base[i], base[i - 1]
        if hi is None or (prev is not None and hi <= prev):
            continue                                 # not an upward step
        lo, s, n, half = comfort_staircase(hi - 0.5 if prev is None else prev, hi, step, step_max, max_q)
        for j in range(max(0, i - half - off), min(len(times), i + n - half - off)):
            k = j + off - i                          # quarters relative to the step
            v = round(min(hi, lo + s * (half + k)), 2)
            if k < 0:                                # before the step: raise towards it
                out[j] = v if out[j] is None else max(out[j], v)
            elif out[j] is not None:                 # after it: hold back (a band that ended stays ended)
                out[j] = min(out[j], v)
    return [None if f is None else round(f, 2) for f in out]


def comfort_outside_adj(t_out, history=(), slope=None, tref=None, up=None, down=None, avg_h=None):
    """PURE: the comfort-floor shift (K) per quarter of `t_out` (the plan's outside temperatures):
    slope * (tref - mean outside over the last avg_h hours), clamped to [-down, +up]. `history` = the
    measured outside temperatures before the first quarter, oldest first (None allowed); the window
    takes them first, so the first quarters are not judged on one forecast value."""
    slope = COMFORT_SLOPE if slope is None else slope
    tref = COMFORT_TREF if tref is None else tref
    up = COMFORT_ADJ_UP if up is None else up
    down = COMFORT_ADJ_DOWN if down is None else down
    if slope == 0 or not t_out:
        return [0.0] * len(t_out)
    return [0.0 if m is None else round(max(-down, min(up, slope * (tref - m))), 2)
            for m in outside_means(t_out, history, avg_h)]


def outside_means(t_out, history=(), avg_h=None):
    """PURE: per quarter of `t_out`, the mean outside temperature over the last avg_h hours (the
    measured `history` first, oldest first, then the plan's own values; None skipped, None if empty)."""
    n = max(1, int(round((COMFORT_OUT_AVG_H if avg_h is None else avg_h) / DT)))
    series = [x for x in history if x is not None] + list(t_out)
    off = len(series) - len(t_out)
    out = []
    for k in range(len(t_out)):
        win = [x for x in series[max(0, off + k + 1 - n): off + k + 1] if x is not None]
        out.append(sum(win) / len(win) if win else None)
    return out


def auto_flow_cap(params, bands, times, t_out, history, lo, headroom, hi, ahead=FLOW_CAP_AHEAD):
    """PURE: the flow cap for this cycle (house_model.flow_cap_auto) and the (floor, outside) it was
    made from. Floor = the highest comfort band floor (outside shift included) in the next `ahead`
    quarters, so a morning staircase is not capped below its next steps; NOT a bump or lowering: the
    peak guard is for exactly those. Outside = the colder of now and the window mean: the cap must not
    hold the room back while the cold sets in. No band in reach -> 20.5."""
    k = max(1, min(ahead, len(times)))
    adj = comfort_outside_adj(t_out, history)
    floors = [f + a for f, a in zip(comfort_floors(bands, list(times[:k])), adj[:k]) if f is not None]
    floor = round(max(floors), 2) if floors else 20.5
    means = outside_means(t_out[:1], history)
    cands = [x for x in (t_out[0] if t_out else None, means[0] if means else None) if x is not None]
    out = min(cands) if cands else None
    return hm.flow_cap_auto(params, floor, out, headroom, lo, hi), floor, out


def defrost_relax(t, defrost_end, k=None, hold_h=None, rate=None):
    """PURE: how much the comfort floor at time t is lowered after a defrost that ended at
    defrost_end: k until hold_h hours after it, then back to 0 at `rate` K/h (at once if rate <= 0)."""
    k = DEFROST_RELAX_K if k is None else k
    hold_h = DEFROST_RELAX_H if hold_h is None else hold_h
    rate = COMFORT_STEP_K / DT if rate is None else rate
    if defrost_end is None or k <= 0:
        return 0.0
    over_h = (t - defrost_end).total_seconds() / 3600 - hold_h
    if over_h < 0:
        return k
    return max(0.0, k - rate * over_h) if rate > 0 else 0.0


def defrost_rate(t_out, rh=None):
    """PURE: expected defrosts per running hour at outside temperature t_out (P60 sensor, or the
    forecast) and relative humidity rh (%, None = DEFROST_RH_REF). The humidity factor is kept in
    [0.5, 1.5] so one odd reading cannot swing the plan."""
    if t_out is None:
        return 0.0
    base = DEFROST_RATE * max(0.0, DEFROST_T0 - t_out)
    if base <= 0:
        return 0.0
    f = 1.0 if rh is None else min(1.5, max(0.5, 1 + DEFROST_RH_COEF * (rh - DEFROST_RH_REF) / 10))
    return base * f


def defrost_loss_kw(t_out, rh=None):
    """PURE: expected heat (kW) lost to defrosts while running = rate * DEFROST_KWH."""
    return round(defrost_rate(t_out, rh) * DEFROST_KWH, 3)


def frost_eta(rows, now, rh=None, last_end=None):
    """PURE: frost accumulator -> (ice 0..1+, rate per running hour now, estimated next defrost or None).

    rows: (ts, running, t_out) 5-min rows since the last defrost ended (oldest first), t_out the P60's
    own sensor where available. Ice = sum of defrost_rate over the running rows; the next defrost is
    expected when it reaches 1, at the current rate, never sooner than DEFROST_MIN_GAP_MIN after
    last_end. Only for logging and evaluation: its timing is not good enough to plan on (see DEFROST_*)."""
    ice = sum(defrost_rate(t, rh) * 5 / 60 for _, run, t in rows if run and t is not None)
    t_now = next((t for _, _, t in reversed(rows) if t is not None), None)
    rate = defrost_rate(t_now, rh)
    if rate <= 0:
        return round(ice, 3), 0.0, None
    eta = now + timedelta(hours=max(0.0, 1.0 - ice) / rate)
    if last_end is not None:
        eta = max(eta, last_end + timedelta(minutes=DEFROST_MIN_GAP_MIN))
    return round(ice, 3), round(rate, 3), eta


def defrost_from_rows(rows, gap=DEFROST_GAP_K, min_rows=DEFROST_MIN_ROWS):
    """PURE: the most recent defrost in energy rows (ts, flame, ot_flow, ot_return, flow_cmd), oldest
    first -> {"start", "end", "flow_before", "water_end"} or None.

    Read from the OTThing (local OpenTherm), not from the Sparrow status: that comes through the cloud
    and HA's Weheat integration and freezes now and then -- its negative output power with it. During
    a defrost the P60 pulls heat back out of the water, so the flow runs colder than the return while
    the compressor runs; while heating it is always warmer. 10-20..11-14: every defrost the Sparrow
    reported has >= 2 consecutive rows with return - flow >= 2 K, plus one on 11-10 11:35 that the
    frozen feed reported as 'heating'; the only row outside a defrost was a single one (11-04 14:10).
    flow_before = our last flow command before the defrost; water_end = the warmer of flow and return in
    the last defrost row: where wp_control's post-defrost ramp starts (defrost_soft_flow)."""
    def hit(r):
        return bool(r[1]) and r[2] is not None and r[3] is not None and r[3] - r[2] >= gap
    best, run = None, []
    for i, r in enumerate(rows):
        if hit(r) and (not run or (r[0] - rows[run[-1]][0]).total_seconds() <= 360):
            run.append(i)
        else:
            if len(run) >= min_rows:
                best = (run[0], run[-1])
            run = [i] if hit(r) else []
    if len(run) >= min_rows:
        best = (run[0], run[-1])
    if best is None:
        return None
    before = [r[4] for r in rows[:best[0]] if r[4] is not None]
    last = rows[best[1]]
    return {"start": rows[best[0]][0], "end": last[0],
            "flow_before": float(before[-1]) if before else None,
            "water_end": float(max(last[2], last[3]))}


def read_defrost(db, now, hours=None):
    """The most recent defrost in the last DEFROST_RELAX_H + 2 hours (defrost_from_rows), or None."""
    hours = DEFROST_RELAX_H + 2 if hours is None else hours
    conn = _db(db)
    cur = conn.cursor()
    cur.execute("""SELECT ts, honeywell_ot_boiler_flame, honeywell_ot_boiler_flow_t_c,
                          honeywell_ot_boiler_return_t_c, wp_shadow_flow_target_c
                   FROM energy WHERE ts >= %s AND ts <= %s ORDER BY ts""", (now - timedelta(hours=hours), now))
    rows = cur.fetchall()
    conn.close()
    return defrost_from_rows(rows)


def read_frost(db, now, rh=None, hours=12):
    """Frost accumulator from the last `hours` of energy rows: the last defrost (OTThing, as read_defrost)
    and frost_eta over the rows after it. P60 outside sensor, sensor 5 where the cloud feed has none.
    -> {"ice", "rate", "eta", "last_end"}."""
    conn = _db(db)
    cur = conn.cursor()
    cur.execute("""SELECT ts, honeywell_ot_boiler_flame, honeywell_ot_boiler_flow_t_c,
                          honeywell_ot_boiler_return_t_c, wp_shadow_flow_target_c,
                          COALESCE(sparrow_outside_temp_c, wp_shadow_outside_c)
                   FROM energy WHERE ts >= %s AND ts <= %s ORDER BY ts""", (now - timedelta(hours=hours), now))
    rows = cur.fetchall()
    conn.close()
    last = defrost_from_rows([r[:5] for r in rows])
    end = last["end"] if last else None
    acc = [(r[0], bool(r[1]), None if r[5] is None else float(r[5])) for r in rows if end is None or r[0] > end]
    ice, rate, eta = frost_eta(acc, now, rh, end)
    return {"ice": ice, "rate": rate, "eta": eta, "last_end": end}


# ---------------------------------------------------------------- model matrices
def discrete_house(p):
    """x_{k+1} = A x_k + bq*Q_k + br*r_k + bo*To_k for x=[Tr,Tm] over one slot (SUB Euler sub-steps).

    r = g*PV + gains (kW into the room besides Q)."""
    h = DT / SUB
    M = np.array([[-(p["H"] + p["Ur"]) / p["Cr"], p["H"] / p["Cr"]],
                  [p["H"] / p["Cm"], -(p["H"] + p["Um"]) / p["Cm"]]])
    Nq = np.array([1 / p["Cr"], 0.0])
    No = np.array([p["Ur"] / p["Cr"], p["Um"] / p["Cm"]])
    E = np.eye(2) + h * M
    A = np.linalg.matrix_power(E, SUB)
    S = sum(np.linalg.matrix_power(E, j) for j in range(SUB)) * h
    return A, S @ Nq, S @ Nq, S @ No          # Q and r enter the room the same way


def elec_tangents(w, t_out, t_room):
    """Tangent lines (slope, intercept at Q=0) of electricity(Q) = Q / COP(Q) for one slot."""
    a = w["cop_c0"] + w["cop_cto"] * t_out + w["cop_ctw"] * (t_room + w["spread"] / 2)
    b = -w["cop_ctw"] / w["k_emitter"]                      # COP drops b per kW of heat
    f = lambda q: q / max(a - b * q, 1.5)
    lines = []
    for q0 in TANGENTS:
        d = 1e-3
        s = (f(q0 + d) - f(q0 - d)) / (2 * d)
        lines.append((s, f(q0) - s * q0))
    return lines


# ---------------------------------------------------------------- the MILP
def lockout_slots(min_off_min, on0, off_minutes):
    """PURE: how many quarters from the plan's start the P60 still refuses to restart."""
    return max(0, math.ceil((min_off_min - off_minutes) / 15)) if not on0 else 0


def plan(params, tr0, tm0, inputs, on0=False, off_minutes=999.0, comfort=None, force_off=(), dq_penalty=None):
    """inputs: dict of lists per slot -> price, t_out, pv_kw, hour, tmin (None = no bound), and
    optionally qmax (a lower heat cap than q_max for that slot, None = q_max) and defrost_kw (expected
    defrost loss while running, kW; missing = none).
    force_off: slot indices that must stay off (what-if analysis, or a manual "not now").
    dq_penalty: EUR per kW of change in Q from quarter to quarter (None = DQ_PENALTY). With
    inputs["q_prev"] (the heat the previous cycle planned) the first quarter is charged against that too.
    Returns per-slot on, Q, electricity, room, mass, plus cost and solver status."""
    p, w = params["house"], params["heat_pump"]
    N = len(inputs["price"])
    A, bq, br, bo = discrete_house(p)
    # variable layout per slot k: Q, on, start, elec, slack_lo, slack_hi ; plus states Tr,Tm for k=1..N
    nv = 7
    iQ, iON, iST, iEL, iSL, iSH, iDQ = range(7)
    dqp = DQ_PENALTY if dq_penalty is None else dq_penalty
    q_prev = inputs.get("q_prev")
    off_x = N * nv
    nx = off_x + 2 * N
    idx = lambda k, j: k * nv + j
    tr_i = lambda k: off_x + 2 * (k - 1)      # state after slot k-1 (k = 1..N)
    tm_i = lambda k: off_x + 2 * (k - 1) + 1
    c = np.zeros(nx)
    lb, ub = np.zeros(nx), np.full(nx, np.inf)
    integrality = np.zeros(nx)
    rows, lo, hi = [], [], []

    def con(coefs, l, u):
        r = np.zeros(nx)
        for j, v in coefs:
            r[j] += v
        rows.append(r); lo.append(l); hi.append(u)

    lock = lockout_slots(w["min_off_min"], on0, off_minutes)
    L = int(round(w["min_off_min"] / 15))
    for k in range(N):
        pr, to = inputs["price"][k], inputs["t_out"][k]
        c[idx(k, iEL)] = pr * DT
        c[idx(k, iST)] = START_COST
        ramp = min(1.0, (k + 1) / PENALTY_RAMP_SLOTS)
        c[idx(k, iSL)] = COMFORT_PENALTY * DT * ramp ** 2
        c[idx(k, iSH)] = COMFORT_PENALTY * DT
        integrality[idx(k, iON)] = integrality[idx(k, iST)] = 1
        ub[idx(k, iON)] = ub[idx(k, iST)] = 1
        qmax_k = min(w["q_max"], (inputs.get("qmax") or [None] * N)[k] or w["q_max"])
        ub[idx(k, iQ)] = qmax_k
        if k < lock or k in force_off:
            ub[idx(k, iON)] = 0
        # q_min(outside)*on <= Q <= q_max*on: the P60 cannot run lower in the cold (house_model.q_min_at)
        con([(idx(k, iQ), 1), (idx(k, iON), -hm.q_min_at(w, to))], 0, np.inf)
        con([(idx(k, iQ), 1), (idx(k, iON), -qmax_k)], -np.inf, 0)
        # electricity above every tangent (zero when off)
        t_ref = inputs["tmin"][k] if inputs["tmin"][k] is not None else 20.5
        for s, b0 in elec_tangents(w, to, t_ref):
            con([(idx(k, iEL), 1), (idx(k, iQ), -s), (idx(k, iON), -b0)], 0, np.inf)
        # start >= on_k - on_{k-1}
        if k == 0:
            con([(idx(k, iST), 1), (idx(k, iON), -1)], -(1.0 if on0 else 0.0), np.inf)
        else:
            con([(idx(k, iST), 1), (idx(k, iON), -1), (idx(k - 1, iON), 1)], 0, np.inf)
        # smoothness: dq_k >= |Q_k - Q_{k-1}|, starts and stops included (Q = 0 when off). Exempting them made a
        # stop the cheap way out of a big step down: from 4 kW the plan stopped (and sat out the hour lockout)
        # rather than pay for ramping to 1.5 kW. Now a stop always costs more than the ramp it replaces.
        if dqp > 0:
            c[idx(k, iDQ)] = dqp
            for sg in (1, -1):
                if k == 0:
                    if q_prev is not None:
                        con([(idx(k, iDQ), 1), (idx(k, iQ), -sg)], -sg * q_prev, np.inf)
                else:
                    con([(idx(k, iDQ), 1), (idx(k, iQ), -sg), (idx(k - 1, iQ), sg)], 0, np.inf)
        else:
            ub[idx(k, iDQ)] = 0
        # minimum off-time: a stop at k (on_{k-1}=1, on_k=0) keeps it off for L-1 more slots
        for j in range(1, L):
            if k + j < N:
                prev = [(idx(k - 1, iON), 1)] if k > 0 else []
                const = (1.0 if on0 else 0.0) if k == 0 else 0.0
                con(prev + [(idx(k, iON), -1), (idx(k + j, iON), 1)], -np.inf, 1 - const)
        # dynamics: x_{k+1} = A x_k + bq (Q - defrost*on) + br r + bo To -- the expected defrost loss
        # (defrost_loss_kw) only while running; electricity above stays on the full Q
        r = p["g"] * inputs["pv_kw"][k] + hm.gains(p, inputs["hour"][k])
        exo = br * r + bo * to
        dfk = (inputs.get("defrost_kw") or [0.0] * N)[k] or 0.0
        for row in (0, 1):
            coefs = [(tr_i(k + 1) + row, 1.0), (idx(k, iQ), -bq[row]), (idx(k, iON), bq[row] * dfk)]
            rhs = exo[row]
            if k == 0:
                rhs += A[row, 0] * tr0 + A[row, 1] * tm0
            else:
                coefs += [(tr_i(k), -A[row, 0]), (tm_i(k), -A[row, 1])]
            con(coefs, rhs, rhs)
        lb[tr_i(k + 1)] = lb[tm_i(k + 1)] = -np.inf
        # comfort on the room at the end of the slot (soft)
        tmin = inputs["tmin"][k]
        if tmin is not None:
            con([(tr_i(k + 1), 1), (idx(k, iSL), 1)], tmin + MARGIN * ramp, np.inf)
        con([(tr_i(k + 1), 1), (idx(k, iSH), -1)], -np.inf, OVERHEAT_MAX)
    res = milp(c, constraints=LinearConstraint(np.array(rows), lo, hi), integrality=integrality,
               bounds=Bounds(lb, ub), options={"time_limit": 60, "mip_rel_gap": 1e-4})   # tighter: evening on/off choices are near-ties
    if res.x is None:
        return {"status": res.status, "message": res.message}
    x = res.x
    g = lambda j: [float(x[idx(k, j)]) for k in range(N)]
    return {"status": res.status, "message": res.message, "cost": float(res.fun),
            "on": [round(v) for v in g(iON)], "Q": g(iQ), "elec": g(iEL), "slack": g(iSL),
            "room": [float(x[tr_i(k)]) for k in range(1, N + 1)], "mass": [float(x[tm_i(k)]) for k in range(1, N + 1)]}


# ---------------------------------------------------------------- backtest on logged days
def _db(db=None):
    import mysql.connector
    if db:
        return mysql.connector.connect(ssl_disabled=True, connection_timeout=5, **db)
    return mysql.connector.connect(host=os.environ["DB_HOST"], user=os.environ["DB_USER"],
                                   password=os.environ["DB_PASSWORD"], database=os.environ.get("DB_NAME", "erix_db"))


def load_quarters(start, end, db=None):
    """Per-quarter actuals (past) and battery_schedule forecasts (past and future): room, outside,
    heat, electricity, PV, price, forecast outside, forecast PV."""
    conn = _db(db)
    cur = conn.cursor()
    cur.execute("""SELECT e.ts - INTERVAL MOD(MINUTE(e.ts),15) MINUTE - INTERVAL SECOND(e.ts) SECOND q,
                          AVG(COALESCE(e.wp_shadow_room_t_c, e.honeywell_ot_thermo_room_t_c)),
                          AVG(COALESCE(e.wp_shadow_outside_c, e.sparrow_outside_temp_c - 0.5)),
                          AVG(COALESCE(e.sparrow_output_power_w,0))/1000, AVG(COALESCE(e.sparrow_input_power_w,0))/1000,
                          AVG(COALESCE(e.sph_pv_power_tot_w,0))/1000
                   FROM energy e WHERE e.ts >= %s AND e.ts < %s GROUP BY q ORDER BY q""", (start, end))
    d = {r[0]: r[1:] for r in cur.fetchall()}
    cur.execute("""SELECT slot_dt, MAX(price_eur_kwh), MAX(forecast_temp_c), MAX(pv_kwh) FROM battery_schedule
                   WHERE slot_dt >= %s AND slot_dt < %s GROUP BY slot_dt""", (start, end))
    sched = {r[0]: r[1:] for r in cur.fetchall()}
    price = {t: float(v[0]) for t, v in sched.items() if v[0] is not None}
    # forecast_temp_c defaults to 0.0 in the optimizer: treat exact zero as missing
    fc_out = {t: float(v[1]) for t, v in sched.items() if v[1] not in (None, 0.0)}
    fc_pv = {t: float(v[2]) * 4 for t, v in sched.items() if v[2] is not None}
    conn.close()
    out, t = [], start
    while t < end:
        v = d.get(t)
        out.append({"t": t, "room": v[0] if v else None, "t_out": v[1] if v else None, "q": v[2] if v else 0.0,
                    "elec": v[3] if v else 0.0, "pv": v[4] if v else 0.0, "price": price.get(t),
                    "t_out_fc": fc_out.get(t), "pv_fc": fc_pv.get(t, 0.0), "sched": t in sched})
        t += timedelta(minutes=15)
    for key in ("room", "t_out", "price", "t_out_fc"):     # bridge gaps
        last = next((r[key] for r in out if r[key] is not None), None)
        for r in out:
            last = r[key] if r[key] is not None else last
            r[key] = last
    return out


PRICE_PUBLISH_HOUR = 13      # day-ahead prices for tomorrow are known from ~13:00


def corrected_outside(forecast, measured_recent, forecast_recent, decay_h=BIAS_DECAY_H):
    """Forecast outside temperatures corrected for their recent bias against the sensor.

    The KNMI grid forecast often sits 1-2 K below sensor 5 (seen 2026-11-01/02); without this the
    planner heats for weather that does not come. The bias is the mean (sensor - forecast) over
    the recent window, applied fully now and faded out with decay_h (the error is local and
    persistent in the short run, but less certain further ahead)."""
    pairs = [(m, f) for m, f in zip(measured_recent, forecast_recent) if m is not None and f is not None]
    if not pairs:
        return list(forecast)
    bias = sum(m - f for m, f in pairs) / len(pairs)
    return [f + bias * math.exp(-k * DT / decay_h) for k, f in enumerate(forecast)]


def price_seen(by_time, now, slot):
    """The price a planner at `now` knows for `slot`: the real one once published, otherwise the
    same quarter on the latest earlier day whose prices were out (what live has to do too)."""
    known_until = datetime(now.year, now.month, now.day) + timedelta(days=2 if now.hour >= PRICE_PUBLISH_HOUR else 1)
    t = slot
    while t >= known_until:
        t -= timedelta(days=1)
    return by_time.get(t, by_time.get(slot))


def backtest(day, horizon_h=36, quiet=False, realistic=False, out_json=None):
    params = hm.load_params()
    p = params["house"]
    bands = parse_comfort(os.environ.get("WP_COMFORT_MIN", DEFAULT_COMFORT))
    start = datetime.fromisoformat(day)
    hist = load_quarters(start - timedelta(days=3), start + timedelta(days=1, hours=horizon_h))
    i0 = next(i for i, r in enumerate(hist) if r["t"] >= start)
    by_time = {r["t"]: r["price"] for r in hist}
    # mass estimate at the start of the day from 3 days of measured room (quarter resolution)
    tm = hm.observe_mass(p, [r["room"] for r in hist[:i0 + 1]], [r["t_out"] for r in hist[:i0 + 1]], dt=DT)[-1]
    tr = hist[i0]["room"]
    on, off_min = hist[i0 - 1]["q"] > 0.3, 999.0
    log = []
    for k in range(96):                                    # rolling: re-plan every quarter, apply slot 0
        seg = hist[i0 + k: i0 + k + int(horizon_h * 4)]
        if realistic:       # what the planner would have known at that moment
            now = seg[0]["t"]
            recent = hist[max(0, i0 + k - BIAS_HOURS * 4): i0 + k]
            fc = [r["t_out_fc"] if r["t_out_fc"] is not None else r["t_out"] for r in seg]
            inp = {"price": [price_seen(by_time, now, r["t"]) for r in seg],
                   "t_out": corrected_outside(fc, [r["t_out"] for r in recent], [r["t_out_fc"] for r in recent]),
                   "pv_kw": [r["pv_fc"] for r in seg]}
        else:
            inp = {"price": [r["price"] for r in seg], "t_out": [r["t_out"] for r in seg], "pv_kw": [r["pv"] for r in seg]}
        inp.update({
               "hour": [r["t"].hour + r["t"].minute / 60 for r in seg],
               "tmin": [None if f is None else round(f + a, 2) for f, a in zip(
                   comfort_floors(bands, [r["t"] for r in seg]),
                   comfort_outside_adj(inp["t_out"], [r["t_out"] for r in hist[max(0, i0 + k - BIAS_HOURS * 4): i0 + k]]))]})
        inp["q_prev"] = log[-1]["Q"] if log else hist[i0 - 1]["q"]
        inp["defrost_kw"] = [defrost_loss_kw(t) for t in inp["t_out"]]
        res = plan(params, tr, tm, inp, on0=on, off_minutes=off_min)
        if "on" not in res:
            print("solver failed at", seg[0]["t"], res.get("message")); return
        q0, on0 = res["Q"][0], bool(res["on"][0])
        # advance the "real" house with the model (5-min sub-steps), same as the plan: the heat that
        # reaches it is Q minus the expected defrost loss (the measured q of "actual" includes defrosts)
        q_net = q0 - (defrost_loss_kw(seg[0]["t_out"]) if on0 else 0.0)
        for s in range(SUB):
            tr, tm = hm.step(p, tr, tm, seg[0]["t_out"], q_net, seg[0]["pv"], inp["hour"][0] + s * DT / SUB, DT / SUB)
        off_min = 0.0 if (on and not on0) else (off_min + 15 if not on0 else 999.0)
        on = on0
        log.append({"t": seg[0]["t"], "on": on0, "Q": q0, "elec": res["elec"][0], "price": seg[0]["price"],
                    "room": tr, "tmin": inp["tmin"][0], "t_out": seg[0]["t_out"], "t_out_seen": inp["t_out"][0],
                    "price_seen_next12h": sum(inp["price"][:48]) / 48})
    day_rows = hist[i0:i0 + 96]
    # actual operation on the same model (fair comfort comparison) and as measured
    tr_a, tm_a = hist[i0]["room"], hm.observe_mass(p, [r["room"] for r in hist[:i0 + 1]], [r["t_out"] for r in hist[:i0 + 1]], dt=DT)[-1]
    act_room_model = []
    for r in day_rows:
        for s in range(SUB):
            tr_a, tm_a = hm.step(p, tr_a, tm_a, r["t_out"], r["q"], r["pv"], r["t"].hour + r["t"].minute / 60 + s * DT / SUB, DT / SUB)
        act_room_model.append(tr_a)
    cost_plan = sum(x["elec"] * x["price"] * DT for x in log)
    cost_act = sum(r["elec"] * r["price"] * DT for r in day_rows)
    kwh_plan, kwh_act = sum(x["elec"] * DT for x in log), sum(r["elec"] * DT for r in day_rows)
    heat_plan, heat_act = sum(x["Q"] * DT for x in log), sum(r["q"] * DT for r in day_rows)
    starts = sum(1 for a, b in zip(log, log[1:]) if b["on"] and not a["on"])
    under = lambda rooms: sum(max(0.0, (x["tmin"] or -99) - rm) for x, rm in zip(log, rooms)) * DT
    # The two runs end the day with a differently warm house. Heat still stored in room + mass is not
    # lost: credit the planner's surplus (or charge its deficit) at the day's actual cost per kWh heat.
    stored = p["Cr"] * (tr - tr_a) + p["Cm"] * (tm - tm_a)
    eur_per_heat = cost_act / max(heat_act, 1e-6)
    cost_plan_adj = cost_plan - stored * eur_per_heat
    summary = {"day": day, "cost_act": cost_act, "cost_plan": cost_plan, "cost_plan_adj": cost_plan_adj,
               "stored_kwh": stored, "under_meas": under([r["room"] for r in day_rows]),
               "under_act_model": under(act_room_model), "under_plan": under([x["room"] for x in log]),
               "heat_act": heat_act, "heat_plan": heat_plan, "kwh_act": kwh_act, "kwh_plan": kwh_plan, "starts": starts}
    if out_json:
        import json
        rows = [{"t": x["t"].isoformat(), "plan_Q": x["Q"], "plan_room": x["room"], "tmin": x["tmin"], "price": x["price"],
                 "t_out": x["t_out"], "t_out_seen": x["t_out_seen"], "act_Q": r["q"], "act_room": r["room"], "act_room_model": rm}
                for x, r, rm in zip(log, day_rows, act_room_model)]
        with open(out_json, "w") as fh:
            json.dump({"summary": {k: (v if not isinstance(v, datetime) else v.isoformat()) for k, v in summary.items()},
                       "realistic": realistic, "rows": rows}, fh)
    if quiet:
        return summary
    print(f"\nBACKTEST {day}   (planner on the model, rolling every 15 min, perfect foresight of outside/PV/prices)")
    print(f"{'':16}{'heat kWh':>9}{'elec kWh':>9}{'cost EUR':>9}{'EUR/kWh':>8}{'starts':>7}{'K*h under comfort':>19}")
    print(f"{'actual (meas.)':16}{heat_act:9.1f}{kwh_act:9.1f}{cost_act:9.2f}{cost_act / max(kwh_act, 1e-6):8.3f}{'':>7}"
          f"{summary['under_meas']:19.2f}  (measured room)")
    print(f"{'actual on model':16}{heat_act:9.1f}{'':>9}{'':>9}{'':>8}{'':>7}{summary['under_act_model']:19.2f}  (model room)")
    print(f"{'planner':16}{heat_plan:9.1f}{kwh_plan:9.1f}{cost_plan:9.2f}{cost_plan / max(kwh_plan, 1e-6):8.3f}{starts:7d}"
          f"{summary['under_plan']:19.2f}")
    print(f"end of day: planner leaves {stored:+.1f} kWh more heat in the house -> adjusted planner cost EUR {cost_plan_adj:.2f}")
    print(f"\n{'time':6}{'out':>6}{'price':>7}{'tmin':>6} | {'plan Q':>6}{'room':>6} | {'act Q':>6}{'meas':>6}")
    for x, r, rm in zip(log, day_rows, act_room_model):
        if x["t"].minute == 0:
            print(f"{x['t']:%H:%M}{x['t_out']:6.1f}{x['price']:7.3f}{(x['tmin'] or 0):6.1f} | "
                  f"{x['Q']:6.2f}{x['room']:6.2f} | {r['q']:6.2f}{r['room']:6.2f}")
    return summary

# ---------------------------------------------------------------- live use from wp_control
HISTORY_DAYS = 4             # room history for the mass observer (time constant ~ days)
HORIZON_H = 36


def quarter(t):
    return t.replace(minute=t.minute - t.minute % 15, second=0, microsecond=0)


def run_state_from_rows(rows, now):
    """PURE: (running, minutes since the compressor last ran, supply now, minutes the current run
    has lasted, water temperature at the start of it) from energy rows (ts, flame, ot_flow, rpm,
    input_w, sparrow_outlet), oldest first. on_min is None while not running; start_water is then
    the water now (what a start would begin from), else the supply of the last row before the run.

    The OTThing (local, live) leads: flame = compressor on (in Repeater the 'boiler' is the heat
    pump; matches rpm>0 on 99.5 % of rows 10-27..11-03). The Sparrow fields come through the cloud
    and HA's Weheat integration, which freezes after an HA restart (2026-11-03 17:20: the last
    'heating' row repeated for 45 min, so the planner believed a stopped pump still ran and
    modelled no restart lockout). They are only a fallback for a row without OTThing data.

    A row with neither is skipped: it is the new 5-min row that another service has just opened,
    before read_otthing and transfer_p60 fill it (~15 s past the bucket). Read as "not running" it
    made the planner stop a running pump itself (2026-11-04 13:10:01 "stil 5 min" -> OFF, an hour
    of lockout in the cheapest hour, then a restart at 50 °C); the cycle drifts ~2 s, so it lands
    in that gap for half an hour roughly every 11 h."""
    def has_data(r):
        return r[1] is not None or r[3] is not None or r[4] is not None

    def run(r):
        if r[1] is not None:
            return bool(r[1])
        return (r[3] or 0) > 0 or (r[4] or 0) > 150

    rows = [r for r in rows if has_data(r)]
    if not rows:
        return False, 999.0, None, None, None
    running = run(rows[-1])
    last_run = next((r[0] for r in reversed(rows) if run(r)), None)
    off_min = 0.0 if running else ((now - last_run).total_seconds() / 60 if last_run else 999.0)
    outlet = next((float(r[2] if r[2] is not None else r[5]) for r in reversed(rows)
                   if r[2] is not None or r[5] is not None), None)
    water = lambda r: r[2] if r[2] is not None else r[5]
    on_min, start_water = None, outlet
    if running:
        i = len(rows) - 1
        while i > 0 and run(rows[i - 1]):
            i -= 1
        on_min = max(0.0, (now - rows[i][0]).total_seconds() / 60)
        before = [water(r) for r in rows[:i] if water(r) is not None]
        start_water = float(before[-1]) if before else (float(water(rows[i])) if water(rows[i]) is not None else None)
    return running, off_min, outlet, on_min, start_water


def read_run_state(db, now):
    """(running, minutes off, supply now, minutes on, water at start) from the last 3 h, see run_state_from_rows."""
    conn = _db(db)
    cur = conn.cursor()
    cur.execute("""SELECT ts, honeywell_ot_boiler_flame, honeywell_ot_boiler_flow_t_c,
                          sparrow_compressor_speed_rpm, sparrow_input_power_w, sparrow_water_outlet_temp_c
                   FROM energy WHERE ts >= %s ORDER BY ts""", (now - timedelta(hours=3),))
    rows = cur.fetchall()
    conn.close()
    return run_state_from_rows(rows, now)


def build_live_inputs(rows, now, bands, recent, bump=None, lower=None, defrost_end=None, house=None, rh=None,
                      params=None, flow_cap=None):
    """PURE: planner inputs from per-quarter rows starting at the current quarter.

    rows:   [{"t", "price", "t_out_fc", "pv_fc"}...]; a missing price takes the same quarter a day
            earlier (what the optimiser does before tomorrow's prices are out)
    recent: [(sensor, forecast)...] for the bias correction
    bump:   (until, temp[, q_before]) -- a Honeywell bump: the room must reach `temp` until `until`; the
            heat cap never goes below q_before meanwhile (heat_cap)
    lower:  (until, temp) -- a manual lowering: the comfort floor is capped at `temp` until `until`
    defrost_end: end of the last defrost -> the floor is lowered by defrost_relax (not during a bump:
            that is an explicit request)
    house:  the house model parameters, for the frost lift of the heat cap (heat_cap); None = no lift
    params / flow_cap: the full model parameters and the flow-cap settings (lo, headroom, hi) -> each
            quarter's cap is also held to what the P60 and the radiators can physically deliver
            (physical_cap); params None = policy cap only (the behaviour before 11-27)
    rh:     outdoor relative humidity now (%) -> defrost_kw uses it for the first DEFROST_RH_HOURS, then
            DEFROST_RH_REF (there is no humidity forecast); None = DEFROST_RH_REF throughout
    The floor itself comes from comfort_floors: upward band steps are ramps. qmax per quarter = heat_cap."""
    by_t = {r["t"]: r for r in rows}
    price, fc = [], []
    for r in rows:
        pr, back = r.get("price"), 1
        while pr is None and back <= 3:
            pr = (by_t.get(r["t"] - timedelta(days=back)) or {}).get("price"); back += 1
        price.append(pr)
        fc.append(r.get("t_out_fc"))
    known = [x for x in price if x is not None]
    price = [x if x is not None else (sum(known) / len(known) if known else 0.40) for x in price]
    last = next((x for x in fc if x is not None), 10.0)
    fc_filled = []
    for x in fc:
        last = x if x is not None else last
        fc_filled.append(last)
    t_out = corrected_outside(fc_filled, [m for m, _ in recent], [f for _, f in recent])
    tmin, qmax = [], []
    floors = comfort_floors(bands, [r["t"] for r in rows])
    adjs = comfort_outside_adj(t_out, [m for m, _ in recent])
    for r, tm, to, adj in zip(rows, floors, t_out, adjs):
        if tm is not None:
            tm = round(tm + adj - defrost_relax(r["t"], defrost_end), 2)
        if lower and r["t"] < lower[0]:
            tm = None if tm is None else min(tm, lower[1])
        in_bump = bool(bump and r["t"] < bump[0])
        if in_bump:
            tm = max(tm or 0.0, bump[1] - MARGIN)     # the bump temperature itself, margin included
        tmin.append(tm)
        cap = heat_cap(house, tm, to, (bump[2] if len(bump) > 2 else None) if in_bump else None)
        if params is not None:
            cap = min(cap, physical_cap(params, tm, to, flow_cap))
        qmax.append(cap)
    near = lambda t: rh if (rh is not None and (t - now).total_seconds() / 3600 < DEFROST_RH_HOURS) else None
    defrost_kw = [defrost_loss_kw(to, near(r["t"])) for r, to in zip(rows, t_out)]
    return {"price": price, "t_out": t_out, "pv_kw": [r.get("pv_fc") or 0.0 for r in rows],
            "hour": [r["t"].hour + r["t"].minute / 60 for r in rows], "tmin": tmin, "qmax": qmax,
            "defrost_kw": defrost_kw}


def physical_cap(params, floor, t_out, flow_cap=None):
    """PURE: the heat (kW) the installation can physically deliver in one quarter (2026-11-27): the
    lower of the P60 at full speed (house_model.q_max_at) and what the radiators give off at the flow
    cap that will apply then (house_model.q_emitter at the floor). heat_cap is a policy cap (low and
    long for COP, lifted so the floor stays reachable); this one is reality, and it may well leave the
    floor unreachable -- that is the point: on 11-27 the plan counted on 8 kW at -3 C while the P60
    made ~5.8, so it started pre-heating too late and the room sat below 21 until 12:30.

    flow_cap = (lo, headroom, hi): the auto cap (house_model.flow_cap_auto) for that quarter's floor and
    outside temperature, as wp_control will apply it; headroom None = lo as a fixed cap; None = no
    emitter limit. A missing floor counts as 20 C. Never below q_min_at (the solver needs q_min <= q_max)."""
    w = params["heat_pump"]
    q = hm.q_max_at(w, t_out)
    if flow_cap is not None and t_out is not None:
        lo, headroom, hi = flow_cap
        room = 20.0 if floor is None else floor
        cap = lo if headroom is None else hm.flow_cap_auto(params, room, t_out, headroom, lo, hi)
        q = min(q, hm.q_emitter(w, room, cap))
    return round(max(q, hm.q_min_at(w, t_out)), 2)


def heat_cap(house, floor, t_out, q_before=None):
    """PURE: the heat cap (kW) for one quarter: QMAX, lifted to the steady heat loss
    ua * (floor - t_out) when the house needs more than that to hold the floor (frost), and during a
    bump never below `q_before`, the heat the planner was already delivering when the bump started
    (None/0 when it was off or unknown).

    The bump part: a bump must not turn the heat DOWN. On 2026-11-15 the planner ran 5.25 kW (price
    charging), the bump capped it to 5.0 and the flow target fell 1 K -- turning the dial up made the
    house get less heat. The loss ignores internal and solar gains on purpose: in doubt the cap lifts
    a little early rather than leaving the room under the floor. house/floor/t_out None = no lift."""
    loss = 0.0
    if house is not None and floor is not None and t_out is not None:
        loss = hm.ua(house) * (floor - t_out)
    return round(max(QMAX, loss, q_before or 0.0), 2)


def usable_bump(bump, first_slot, running, off_min, min_off_min):
    """PURE: the bump to plan with, or None when the restart lockout leaves it no useful time.

    Only a running lockout can drop a bump: with the heat pump running or free to start, the bump
    stands however short it is. `first_slot` is the start of the plan's first quarter."""
    lock = lockout_slots(min_off_min, running, off_min)
    if not bump or lock == 0:
        return bump
    free_from = first_slot + timedelta(minutes=15 * lock)
    usable_min = (bump[0] - free_from).total_seconds() / 60
    return bump if usable_min >= BUMP_MIN_USABLE_MIN else None


def live_decision(params, res, room, outlet, running, flow_min, flow_cap):
    """PURE: what to send the heat pump for the current quarter of a plan.

    on  -> heat with the supply the emitter needs for the planned Q, nothing else. (A floor of
           "measured supply - 1.5 K" to keep the P60 from stopping itself was tried on 2026-11-03
           and ratcheted: the P60 runs ~1.5-2 K above its target, so the target chased the supply
           up from 41.7 to 46.3 °C in 90 min while the plan asked less heat. Never feed the
           measured supply back into the target.)
    off -> off.
    room_sp is sent as the OTThing room setpoint: the OTThing suspends heating above setpoint+1.5,
    so it must follow the PLANNED room (which may sit well above the comfort floor), not the floor.
    While heating it is also at least ROOM_SP_ABOVE over the measured room, rounded UP: the P60 gets
    this value as its room setpoint and sometimes stops itself once the room has reached it, with an
    hour of restart lockout. Rounding to the nearest half sent 21.5 in a 21.7 room (2026-12-13 14:30).
    From 11-10 to 12-13, above 2 °C outside: 1 self-stop in 398 h with the room below this setpoint,
    7 in 200 h with the room at or above it. It does not add heat: flow and on/off stay the plan's."""
    w = params["heat_pump"]
    on, q = bool(res["on"][0]), res["Q"][0]
    flow = None
    if on:
        flow = round(min(max(hm.flow_for_heat(w, room, q), flow_min), flow_cap), 1)
    room_sp = round(max(res["room"][:8]) * 2) / 2      # next 2 h, OTThing takes half degrees
    if on and room is not None and ROOM_SP_ABOVE > 0:
        room_sp = max(room_sp, math.ceil(round((room + ROOM_SP_ABOVE) * 2, 3)) / 2)
    return {"heat": on, "flow": flow, "q": q, "elec": res["elec"][0], "room_next": res["room"][0],
            "room_sp": room_sp}


def run_live(db, now, room_now, bands, bump=None, lower=None, flow_min=28.0, flow_cap=50.0, params=None, q_prev=None,
             flow_cap_auto=None, outside_rh=None):
    """Plan from live data and return (decision, plan, diagnostics). Raises on any problem, so the
    caller can fall back to the rule-based control. q_prev: the heat the previous cycle planned (kW, 0/None
    when off or unknown), so the smoothness penalty also holds across re-plans. It is our own plan, never a
    measurement, so it cannot ratchet. flow_cap_auto = (headroom, max) -> the cap follows the weather
    (auto_flow_cap) with flow_cap as its lowest value; None -> flow_cap as a fixed cap. outside_rh: outdoor
    relative humidity now (%) for the defrost loss and the frost accumulator; None = DEFROST_RH_REF."""
    params = params or hm.load_params()
    p = params["house"]
    q0 = quarter(now)
    hist = load_quarters(q0 - timedelta(days=HISTORY_DAYS), q0 + timedelta(hours=HORIZON_H), db)
    past = [r for r in hist if r["t"] < q0]
    fut = [r for r in hist if r["t"] >= q0]
    # The optimiser writes the schedule (prices + forecast). If it stalls, the future would only hold
    # gap-filled copies of old values: demand at least 12 h of real schedule rows, else fall back.
    real = [k for k, r in enumerate(fut) if r["sched"]]
    if len(real) < 48 or real[0] > 1:
        raise RuntimeError(f"only {len(real)} future quarters in battery_schedule")
    n = len(fut)
    rooms = [r["room"] for r in past] + [room_now]
    outs = [r["t_out"] for r in past] + [past[-1]["t_out"]]
    if any(x is None for x in rooms[-96:]) or room_now is None:
        raise RuntimeError("room history incomplete")
    tm = hm.observe_mass(p, rooms, outs, dt=DT)[-1]
    running, off_min, outlet, on_min, start_water = read_run_state(db, now)
    recent = [(r["t_out"], r["t_out_fc"]) for r in past[-BIAS_HOURS * 4:]]
    bump_used = usable_bump(bump, fut[0]["t"], running, off_min, params["heat_pump"]["min_off_min"])
    try:
        defrost = read_defrost(db, now)
    except Exception:            # without it the floor is simply not relaxed: the behaviour before 11-14
        defrost = None
    inp = build_live_inputs(fut, now, bands, recent, bump_used, lower, defrost and defrost["end"], house=p,
                            rh=outside_rh, params=params,
                            flow_cap=(flow_cap, *flow_cap_auto) if flow_cap_auto else (flow_cap, None, None))
    try:
        frost = read_frost(db, now, outside_rh)
    except Exception:            # logging only: the plan does not depend on it
        frost = None
    inp["q_prev"] = q_prev
    res = plan(params, room_now, tm, inp, on0=running, off_minutes=off_min)
    if "on" not in res:
        raise RuntimeError(f"solver: {res.get('message')}")
    cap_floor = cap_out = None
    if flow_cap_auto:
        flow_cap, cap_floor, cap_out = auto_flow_cap(params, bands, [r["t"] for r in fut], inp["t_out"],
                                                     [m for m, _ in recent], flow_cap, *flow_cap_auto)
    dec = live_decision(params, res, room_now, outlet, running, flow_min, flow_cap)
    diag = {"flow_cap": flow_cap, "flow_cap_floor": cap_floor, "flow_cap_out": cap_out,"tm": tm, "running": running, "off_min": off_min, "on_min": on_min, "start_water": start_water, "outlet": outlet, "slots": n,
            "bias": inp["t_out"][0] - fut[0]["t_out_fc"] if fut[0]["t_out_fc"] is not None else None,
            "cost": res["cost"], "times": [r["t"] for r in fut], "inputs": inp, "bump_skipped": bool(bump and not bump_used),
            "defrost": defrost, "relax": defrost_relax(fut[0]["t"], defrost and defrost["end"]),
            "frost": frost, "rh": outside_rh}
    return dec, res, diag


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "backtest":
        args = sys.argv[2:]
        realistic = "--realistic" in args
        out_dir = args[args.index("--out") + 1] if "--out" in args else None
        days = [a for a in args if a[:2] == "20"]
        rows = [backtest(d, quiet=len(days) > 1, realistic=realistic,
                         out_json=os.path.join(out_dir, f"backtest_{d}{'_real' if realistic else ''}.json") if out_dir else None)
                for d in days]
        if len(days) > 1:
            print(f"{'day':<12}{'act EUR':>8}{'plan EUR':>9}{'stored kWh':>11}{'plan adj':>9}{'under act':>10}{'under plan':>11}{'starts':>7}")
            for r in rows:
                print(f"{r['day']:<12}{r['cost_act']:8.2f}{r['cost_plan']:9.2f}{r['stored_kwh']:+11.1f}{r['cost_plan_adj']:9.2f}"
                      f"{r['under_meas']:10.2f}{r['under_plan']:11.2f}{r['starts']:7d}")
            print(f"{'total':<12}{sum(r['cost_act'] for r in rows):8.2f}{sum(r['cost_plan'] for r in rows):9.2f}"
                  f"{'':>11}{sum(r['cost_plan_adj'] for r in rows):9.2f}")
    else:
        print(__doc__)
