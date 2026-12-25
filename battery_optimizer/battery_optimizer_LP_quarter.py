#!/usr/bin/env python3
"""
battery_optimizer_LP_quarter.py
=========================================
Quarter-slot (15-min) LP/MILP rolling battery optimizer for a home energy system.

Hardware:
  - Growatt SPH5000 inverter
  - Seplos 16 kWh LiFePO4 battery (20–89.5% SoC operating range)
  - 6.24 kWp solar PV (east + west strings)
  - Heat pump (Weheat)
  - BMW i3 EV (7.7 kWh, 2.3 kW AC charge) on a Zigbee smart plug (switched via HA)

Key algorithm features:
  - 96 quarter-slots per day (SLOT_H = 0.25 h); horizon = today + tomorrow (192 slots)
  - EnergyZero EPEX spot prices (quarter interval); fallback to hourly API
  - KNMI HARMONIE AROME GTI forecast (east + west string); fallback to Open-Meteo GHI
  - Air-mass corrected clear-sky GHI for cloud cover ratio (Kasten-Young + Hottel models)
  - Linear interpolation of GTI between hour midpoints to remove sawtooth artefact
  - Heat pump load correction based on forecast vs. reference temperature (UA model)
  - MILP (scipy.optimize.milp): charge_on binary, continuous charge/discharge/curtail vars
  - DYNAMIC_PRICE mode: minimise import cost, maximise export credit on spot prices
  - PV curtailment variable: avoids negative-price export in DYNAMIC_PRICE mode
  - LOAD_FIRST drain modelling (Constraints A/B/C) ensures LP matches inverter behaviour
  - BMW EV smart charging: cheapest slots before deadline, location check via MQTT
  - Runs every 15 minutes; writes schedule to battery_schedule table in MariaDB
"""

import contextlib
import json
import logging
import math
import os
from dotenv import load_dotenv
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, date
from pathlib import Path
from typing import Optional

import mysql.connector
import numpy as np
# common/ is mounted read-only in the container (/app/common) and sits in the repo root on the host;
# add both the script dir and its parent so the import works in both places (tests included).
for _p in (os.path.dirname(os.path.abspath(__file__)), os.path.dirname(os.path.dirname(os.path.abspath(__file__)))):
    if _p not in sys.path:
        sys.path.insert(0, _p)
from common import energy_cost as ec          # gedeelde, canonieke kostenberekening
from common import battery_constants as bc    # shared battery/inverter constants
from common import pv_shade as ps             # schaduwmasker per zonrichting x hoogte
import pv_shade_fit                           # fit of that mask (weekly, from main)
from scipy.optimize import milp, LinearConstraint, Bounds
import paho.mqtt.client as paho_mqtt
import requests

# ---------------------------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------------------------

env_path = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(dotenv_path=env_path)

DB_HOST   = os.environ["DB_HOST"]
DB_USER   = os.environ["DB_USER"]
DB_PASSWD = os.environ["DB_PASSWORD"]
DB_NAME   = os.environ["DB_NAME"]
DB_TABLE  = os.environ["DB_TABLE"]

DB_CONFIG = {
    "host":     DB_HOST,
    "port":     3306,
    "database": DB_NAME,
    "user":     DB_USER,
    "password": DB_PASSWD,
}

LAT = float(os.environ.get("SYSTEM_LAT", "52.0"))
LON = float(os.environ.get("SYSTEM_LON", "5.0"))

PANEL_EAST_KWP  = 3.12
PANEL_WEST_KWP  = 3.12
PANEL_EAST_AZI  = 88
PANEL_WEST_AZI  = 272
PANEL_TILT      = 24.16   # measured roof tilt (0 = horizontal); was 35
PANEL_EFF       = 0.963
PANEL_EFF_CAL   = 0.70  # calibrated on clear days (GHI-based fallback)
PEAK_MEASURED_KW = 5.2

SOLAR_NOON_CET  = 12.5
SOLAR_NOON_CEST = 13.5

# Performance ratio for GTI-based PV estimate — system losses only, NO temperature derating.
# Temperature is modelled explicitly via PANEL_NOCT_C / PANEL_TEMP_COEFF below.
# Recalibrate on clear days: PR = actual_kWh / (GTI_yield × temp_factor)
# Derived: at 27°C ambient (Jun-17 benchmark), 0.93 × temp_factor(54°C) ≈ 0.80 (old implicit PR)
PANEL_PR_GTI = 0.93

# TS-M260B datasheet: NOCT=47°C, power temperature coefficient=-0.48%/K
PANEL_NOCT_C     = 47.0   # Nominal Operating Cell Temperature (°C)
PANEL_TEMP_COEFF = 0.0048 # Power loss per kelvin above STC 25°C (fraction, 0.48%/K)

# Local-horizon correction: KNMI GTI has no knowledge of nearby obstructions.
# East and west panels have DIFFERENT obstruction profiles (calibrated June 2026):
#
#   East (morning): gradual ramp — trees/terrain, blocks sun until ~20° elevation.
#     actual/forecast: ~5% at 8°, ~40% at 12°, ~84% at 17°, ~100% at 21°
#
#   West (evening): sharp cutoff — neighbor's roof at ~20 m / ~3 m above sightline
#     → apparent obstruction angle arctan(3/20) ≈ 8.5°, confirmed by measured PV
#     collapse at 20:50 CEST June 21: 0.46 kW → 0.07 kW in 5 minutes.
#
# Both sides share ELEV_ZERO (below which factor=0); the ELEV_FULL differs.
PV_HORIZON_ELEV_ZERO      = 5.0   # both sides: elevation (°) → factor = 0.0
PV_HORIZON_EAST_ELEV_FULL = 20.0  # east / morning: full forecast above this
PV_HORIZON_WEST_ELEV_FULL =  9.0  # west / evening: full forecast above this (narrow ramp)

SLOT_H = 0.25  # slot duration: 15 minutes = 0.25 hours

BAT_CAPACITY_KWH     = bc.BAT_CAPACITY_KWH
BAT_MIN_SOC_PCT      = float(os.getenv("BAT_MIN_SOC_PCT", str(bc.BAT_MIN_SOC_PCT)))  # LP floor; env-overridable (replay/tuning), default bc=20.0%
# Adaptive SoC floor: ratchets up on a bottom taper (vmin/vdelta), back by hand after a top
# balance. The base is fixed at import; BAT_MIN_SOC_PCT itself is reset to the DB floor on every
# run in main().
SOC_FLOOR_BASE_PCT       = BAT_MIN_SOC_PCT
SOC_FLOOR_STEP_PCT       = float(os.getenv("SOC_FLOOR_STEP_PCT", "2.0"))
SOC_FLOOR_CAP_PCT        = float(os.getenv("SOC_FLOOR_CAP_PCT", "30.0"))
SOC_FLOOR_PROX_PCT       = float(os.getenv("SOC_FLOOR_PROX_PCT", "2.0"))   # a taper counts as a bottom event within this margin of the floor
SOC_FLOOR_MIN_INTERVAL_H = float(os.getenv("SOC_FLOOR_MIN_INTERVAL_H", "8"))  # snelheidsbegrenzer: max ~1 stap per 8u
BAT_WEAR_EUR_KWH     = float(os.getenv("BAT_WEAR_EUR_KWH", str(bc.BAT_WEAR_EUR_KWH)))  # cell wear per kWh discharged; env-overridable (replay/tuning), default bc=0.009375
BAT_MIN_SOC_DISCHARGE_PCT = bc.BAT_MIN_SOC_DISCHARGE_PCT  # 18.0% — DISCHARGE floor (doc)
BAT_DAWN_SOC_PCT     = bc.BAT_DAWN_SOC_PCT              # 20.0% — minimum SoC at 06:00
BAT_MAX_SOC_PCT      = bc.BAT_MAX_SOC_PCT
BAT_MAX_CHARGE_KW    = bc.BAT_MAX_CHARGE_KW
BAT_MIN_CHARGE_KW    = bc.BAT_MIN_CHARGE_KW
BAT_MAX_DISCHARGE_KW = bc.BAT_MAX_DISCHARGE_KW
INV_EFF              = bc.INV_EFF
BAT_CHARGE_EFF       = bc.BAT_CHARGE_EFF
BAT_DISCHARGE_EFF    = bc.BAT_DISCHARGE_EFF
BAT_ROUNDTRIP_EFF    = bc.BAT_ROUNDTRIP_EFF
BAT_MIN_KWH          = BAT_CAPACITY_KWH * BAT_MIN_SOC_PCT / 100.0
BAT_MAX_KWH          = BAT_CAPACITY_KWH * BAT_MAX_SOC_PCT / 100.0

LP_DISCHARGE_MIN_KW  = 0.30

# Below this net DC movement (kWh/slot) a slot is treated as battery-at-rest.
# The MILP can leave co/sb in a degenerate state at the SoC cap (e.g. label
# BATTERY_FIRST+CHARGE on a full battery where 0 kWh is actually stored), causing
# cosmetic mode flapping. A slot whose dispatch sim yields |bat_kwh| below this is
# relabelled STANDBY — physically identical (grid covers any deficit) but stable.
LP_IDLE_BAT_KWH      = 0.02   # 20 Wh: well under the smallest real charge (~70 Wh)

# SPH5000 inverter parasitic DC-bus draw: ~70 W measured overnight even when the
# Seplos BMS is commanded to 0 A.  The LP raises its SoC floor by this amount × the
# hours until the next PV-charge event so the battery always has enough headroom to
# survive until PV (or cheap grid) tops it back up.
SPH_STANDBY_KW    = 0.070   # measured parasitic draw (W → kW)
SPH_STANDBY_MAX_H = 10.0    # cap: never reserve more than 10 h of standby

LP_CHARGE_INCENTIVE     = 0.001
# Minimum net profit required before using grid to charge the battery (€/kWh of grid import).
# Adds 2 ct/kWh to the effective grid-import cost in the LP objective so the solver only
# charges from grid when the roundtrip margin (future_discharge_price × eff − import_price)
# exceeds this threshold. Prevents marginal daytime supplemental charging where the net gain
# is only a few cents (e.g. fill 30 min earlier to enable slightly earlier PV export).
# Lowered 0.02 -> 0.005 on 2026-08-19 after a rolling replay over 17 paired August days:
# total economics (grid euros + wear) improved monotonically as this came down, and 0.005
# captured EUR 0.19/day of the EUR 0.21/day available at 0.00 while keeping a token brake on
# the marginal midday grid-supplement charging it was built for. Extra cycling was +11%
# (11.5 -> 12.8 kWh/day discharged) and action switches did NOT rise (24/21, 24/24, 27/27 per
# 95 slots at 0.02 vs 0.00), so the oscillation this was also suspected of preventing did not
# materialise. Caveat: August only -- winter has a different price shape and load, so re-run
# the study once there is a heating season of data. Env-overridable for exactly that.
CHARGE_GRID_MIN_MARGIN_EUR_KWH = float(os.getenv("CHARGE_GRID_MIN_MARGIN_EUR_KWH", "0.005"))
PV_ROOM_PENALTY_EUR_KWH = 0.08
PV_SURPLUS_THRESHOLD_KWH = 0.3

# Value of the energy still in the battery at the end of the horizon (€/kWh at the cells).
# Without it the LP treats the last SoC as worthless, so cheap slots near the end of the known
# prices are never used to charge: on 2026-12-25 the plan for 26 Dec left the battery at 20 %
# all evening while 21:00-23:45 cost 0.14-0.18 all-in, because the next day's prices (which
# would make that energy useful) only arrive at ~13:00. The value is the 25th percentile of the
# import prices in the horizon's deficit slots -- a deliberately conservative guess at what a
# stored kWh will displace tomorrow -- times the discharge efficiency, minus the wear the later
# discharge will cost. Set TERMINAL_SOC_VALUE=0 to restore the old behaviour without a redeploy.
TERMINAL_SOC_VALUE_ENABLED    = os.getenv("TERMINAL_SOC_VALUE", "1") not in ("0", "false", "False", "")
TERMINAL_SOC_VALUE_PERCENTILE = 25

PV_CURTAIL_ENABLED  = True
PV_CURTAIL_MIN_KWH  = 0.05  # below this threshold, do not report as curtailment

# When True the LP can assign STANDBY (battery fully passive, BMS 0 A) to slots
# where exporting PV at the current spot price beats storing it for later discharge.
# Typical use: sunny days where morning prices > midday prices — LP exports morning
# PV to grid and recharges from cheaper midday PV instead.
# Set False to revert to the pre-standby behaviour (passive PV charging always allowed).
LP_STANDBY_ENABLED  = True


def classify_slot(co: int, sb: int, ck: float, bd: float, sur: float,
                  standby_enabled: bool = None) -> tuple[str, float]:
    """Inverter action and charge_kw for one slot from the MILP solution: charge_on (co), standby (sb),
    charge kW (ck), battery discharge kW (bd) and PV surplus kWh (sur).

    co=0 with no PV surplus and no planned discharge means the LP meant the battery at rest with the grid
    covering the load. That is STANDBY, not LOAD_FIRST: in LOAD_FIRST the inverter drains the battery
    into the house. Both cost the same in the model, and the -1e-4 STANDBY reward that should break the
    tie is below the solver's default MIP gap, so the solver often leaves sb=0. On 2026-12-20 that put
    LOAD_FIRST on the cheapest night slot (01:45, 0.21 kWh at 0.28 instead of ~0.37 in the evening)."""
    if standby_enabled is None:
        standby_enabled = LP_STANDBY_ENABLED
    if sb == 1:
        return "STANDBY", 0.0
    if co == 1 and bd >= LP_DISCHARGE_MIN_KW:
        return "BATTERY_FIRST+DISCHARGE", 0.0
    if co == 1 and ck >= BAT_MIN_CHARGE_KW * 0.5:
        if ck > sur + 0.05:
            # LP planned charge exceeds PV surplus → grid must supplement → BATTERY_FIRST
            return "BATTERY_FIRST+CHARGE", min(ck, BAT_MAX_CHARGE_KW)
        # PV surplus covers the charge → LOAD_FIRST lets SPH handle
        # PV→load→battery→grid naturally with zero grid pull-in
        return "LOAD_FIRST", min(ck, sur)
    if co == 0:
        if standby_enabled and sur <= 0 and bd * SLOT_H < LP_IDLE_BAT_KWH:
            return "STANDBY", 0.0                   # battery idle in the LP: see docstring
        return "LOAD_FIRST", min(ck, sur)           # = pv_surplus (forced by constraint 2)
    return "LOAD_FIRST", 0.0                        # co=1 but no meaningful charge/discharge



# ---------------------------------------------------------------------------
# ENERGY TARIFFS — single source of truth is the erix_db.energy_tariffs table
# (also read by the WordPress "Energiekosten" dashboard). Date-versioned, all
# prices incl. 21% VAT; the per-period saldering flag drives the export model.
# Loaded once from the DB at startup via load_tariffs_from_db(); the fallback
# below mirrors the table and is only used if that read fails.
# ---------------------------------------------------------------------------
# Tariffs + the all-in/net-metering formula come from the shared module common/energy_cost.py
# (the same calculation as read_p1 and the dashboard). Loaded in load_tariffs_from_db().
_TARIFFS: list = list(ec._FALLBACK_TARIFFS)


def load_tariffs_from_db(conn) -> None:
    """Load the date-versioned tariffs from energy_tariffs through the shared module."""
    global _TARIFFS
    _TARIFFS = ec.load_tariffs(conn)
    log.info("Loaded %d tariff period(s) from energy_tariffs (latest valid_from %s, saldering=%s)",
             len(_TARIFFS), _TARIFFS[-1].valid_from, _TARIFFS[-1].saldering)


def tariff_for(d: date):
    """The tariff period active on date d (delegates to the shared module)."""
    return ec.tariff_for(_TARIFFS, d)


# Reference fixed-price contract for scenarios C/D of the cost report. Date-versioned in
# energy_tariffs alongside the real tariffs (ref_fixed_* columns) — one place to look when a
# contract changes. It was a bare 0.26 in this file for a long time, unchecked and undated, and
# by 2026-08 it sat below EVERY quarter of the live dynamic price, which made the "A vs D" line
# permanently negative for reasons that had nothing to do with the battery.
# None = no quote checked for that period; the report then omits C/D instead of inventing one.
def fixed_reference_for(d: date) -> tuple[Optional[float], Optional[float]]:
    """(import, export) €/kWh of the reference fixed contract on date d, or (None, None)."""
    t = tariff_for(d)
    if t is None or t.ref_fixed_import_kwh is None:
        return None, None
    exp = t.ref_fixed_export_kwh
    return t.ref_fixed_import_kwh, (t.ref_fixed_import_kwh if exp is None else exp)

BASE_LOAD_FALLBACK_W = 400.0

BMW_VIN                     = os.environ.get("BMW_VIN", "YOUR_VIN_HERE")
BMW_MQTT_STATE_TOPIC        = f"bmw/{BMW_VIN}/state"
BMW_MQTT_LOCATION_TOPIC     = f"bmw/{BMW_VIN}/location"
BMW_BATTERY_KWH             = 7.7
BMW_CHARGE_POWER_KW         = 2.3
BMW_TARGET_SOC_PCT          = 100.0
BMW_READY_BY_HOUR           = 9
BMW_SOC_START_THRESHOLD_PCT = 95.0   # start a new charge cycle below this level
# How the LP is allowed to imagine the car charging. The plug itself has no choice: once
# run_ev_charging() switches it on it holds until the BMW reports CHARGINGENDED, so the real
# charge is always one unbroken run. Modelling it as scattered cheap quarters prices the
# charge below anything the controller can achieve and books the load in slots it never uses.
# Set EV_CHARGE_CONTIGUOUS=false in .env to go back to cherry-picking the cheapest quarters.
EV_CHARGE_CONTIGUOUS        = (os.environ.get("EV_CHARGE_CONTIGUOUS", "true")
                               .strip().lower() in ("1", "true", "yes", "on"))
EV_CHARGE_DETECT_W          = 100    # minimum power (W) to confirm BMW is charging
EV_POWER_CHECK_WAIT_S       = 60     # wait time (s) after plug-on before power check
# Probe-and-commit: switch the socket ON in the cheapest window and watch the plug power.
# Power is the truth (connectorStatus is useless on this car); >1000 W means it is charging.
EV_PROBE_POWER_W            = 1000   # measured plug power (W) that proves the BMW is charging
EV_PROBE_WINDOW_S           = 180    # after plug-on, wait this long for power before abandoning
EV_PROBE_RETRY_S            = 300    # after a failed probe, wait this long before trying again
# Manual "car is home" signal (2026-10-26): the BMW does not report its location reliably, so a
# long press on button 2 of the 4-button remote makes HA publish a retained timestamp on
# EV_MANUAL_TOPIC. While it is set the car counts as home and its SoC/charging status are
# ignored (both may be stale): the window assumes the maximum (EV_MANUAL_WINDOW_H) and the plug
# power alone drives the session. Cleared when the session ends, expires after EV_MANUAL_MAX_AGE_H.
EV_MANUAL_TOPIC             = os.environ.get("EV_MANUAL_TOPIC", "ev/manual_home")
EV_MANUAL_MAX_AGE_H         = 24
EV_MANUAL_WINDOW_H          = 4.0    # assumed charge length when the SoC is unknown
EV_MANUAL_PROBE_WINDOW_S    = 300    # no BMW status to guard a slow handshake -> wait longer
# A SoC is trusted in manual mode only when read_bmw saw it take a new value no earlier than
# this long before the press (the car reports its SoC around arrival); otherwise the 4 h fallback.
EV_MANUAL_SOC_GRACE_MIN     = 30
EV_DONE_POWER_W             = 100    # below this for EV_DONE_HOLD_S after charging = car is full
EV_DONE_HOLD_S              = 600
BMW_HOME_LAT                = float(os.environ.get("BMW_HOME_LAT", "52.0"))
BMW_HOME_LON                = float(os.environ.get("BMW_HOME_LON", "5.0"))
BMW_HOME_RADIUS_M           = 200    # maximum distance from home (metres)

HISTORY_DAYS  = 4
HISTORY_HOURS = 72

# Load-forecast tuning (Predbat-geïnspireerd; zie build_load_profile / compute_inday_load_factor)
LOAD_LOOKBACK_DAYS      = 14    # #5: window long enough for both weekdays and weekends
LOAD_RECENCY_HALFLIFE_D = 7.0   # #5: recent days weigh more (exponential decay)
LOAD_DROP_LOWEST_DAY    = True  # #2: laagste-verbruiksdag (outlier, bv. vakantie) negeren
LOAD_PESSIMISM          = 1.10  # #2: 10% conservative margin on the base-load forecast
INDAY_ADJUST            = True  # #1: scale the rest of today by actual vs forecast consumption
INDAY_MIN_ELAPSED_H     = 2.0   # #1: apply after 2 h have passed (avoid morning noise)
INDAY_FACTOR_MIN        = 0.7   # #1: clamp ondergrens
INDAY_FACTOR_MAX        = 1.4   # #1: clamp bovengrens
INDAY_DAMPING           = 0.7   # #1: damping towards 1.0 (0 = no correction, 1 = full)

# Cooling (air conditioning) load forecast -- APPLIED with bounds (was a dry run 2026-07-08..21).
# Daily consumption is ~71% temperature driven; a cooling-degree-hours regression on the last 14
# days cuts the MAE by 37% in a backtest (5.8 -> 3.7 kWh) vs temperature-blind -- the gain is in
# heat waves and their aftermath, where the lagging average does not follow the temperature swing.
#
# BOUNDS (why): the raw regression can give nonsense on a degenerate fit -- on 16-06 it gave
# -1.1 kWh (a negative day load), which would spoil the LP plan. Hence a FACTOR on the
# temperature-blind profile, clamped to [MIN, MAX], and on any doubt (too little data, no spread,
# negative slope) a fallback to factor 1.0 = exactly the current temperature-blind behaviour.
COOLING_APPLY           = True  # False => factor always 1.0 (temperature-blind, old behaviour)
COOLING_CDH_THRESHOLD_C = 21.0  # degrees above which cooling load counts (cooling degree hours)
COOLING_EWMA_ALPHA      = 0.5   # thermal mass decay per day (0.5 = half-life ~1 day)
COOLING_FACTOR_MIN      = 0.7   # lower clamp on the temperature-aware/blind scale (catches the -1.1)
COOLING_FACTOR_MAX      = 1.4   # upper clamp; symmetric with the in-day factor

# Season gate -- one threshold splits heating and cooling so they complement each other instead of
# overlapping. If the day's MAX forecast temperature does not exceed this value, it is a heating
# day: heat pump correction on, air conditioning off. Above it: heat pump off (no phantom heating in
# summer -- the UA model would otherwise count cooling load < 20 C as 'heating'), air conditioning
# factor on. 16 C is below the 20 C setpoint, with room for sun and internal heat.
HEATING_MAX_TEMP_C      = 16.0

MQTT_BROKER_HOST = os.environ.get("MQTT_BROKER", "YOUR_MQTT_BROKER_IP")
MQTT_BROKER_PORT = int(os.environ.get("MQTT_PORT", 1883))
MQTT_BROKER_USER = os.environ.get("MQTT_USERNAME", "")
MQTT_BROKER_PASS = os.environ.get("MQTT_PASSWORD", "")

# EV charge plug: Zigbee plug, switched and read straight through zigbee2mqtt on our own broker
# (2026-11-24; until then via the Home Assistant REST API, which put pi5 in the control path). z2m does
# not retain switch states, so a read asks for a fresh one with <topic>/get.
EV_PLUG_TOPIC = os.environ.get("EV_PLUG_TOPIC", "zigbee2mqtt/230 V smart switch 8 EV-charging")

# ---------------------------------------------------------------------------
# HEAT PUMP MODEL
# ---------------------------------------------------------------------------

HP_UA_W_PER_K   = 248.0  # building heat loss coefficient W/K (from 2019–2024 gas data)
# Scheduled room setpoint by hour, mirroring the thermostat / wp_control WP_SCHEDULE: night 19.0,
# 05:00->20.0, 06:00->20.5, 07:00->21.0, 19:00->19.0. The HP heating-load model uses the setpoint
# actually held at each hour instead of a flat value, so the UA*dT term is right across the morning
# ramp (smaller steps, earlier start) and the 21 C day. Night hours are gated out by HP_ACTIVE_HOURS,
# so only the active-window values (05-18) matter here. Keep in sync with wp_control WP_SCHEDULE.
HP_SETPOINT_DAY_C = 21.0
HP_SETPOINT_RAMP  = {5: 20.0, 6: 20.5}   # before 07:00; 07:00-18:59 use HP_SETPOINT_DAY_C
HP_COP_A        = 3.2
HP_COP_B        = 0.04
HP_COP_MIN      = 2.0
HP_ACTIVE_HOURS = set(range(5, 19))  # 05:00–18:59: thermostat active, HP may run. Was 07-18, but
                                     # the schedule now ramps from 05:00 (20.0/20.5/21.0) and optimum
                                     # start pulls it earlier still -- measured WP power peaks at 06:00
                                     # (~880 W avg), so 07-18 missed the whole morning. Night (19-05,
                                     # 19.0 setback) stays off, so the window ends, not widens to 24 h.

# ---------------------------------------------------------------------------
# DEBUG LEVELS
# ---------------------------------------------------------------------------

DEBUG_DB     = 3
DEBUG_PRICES = 3
DEBUG_SOLAR  = 3
DEBUG_LOAD   = 3
DEBUG_OPT    = 3
DEBUG_SIM    = 2
DEBUG_MAIN   = 2

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
WIP = Path(__file__).stem.split("_")[-1]  # derived from filename; always correct on copy
log = logging.getLogger(f"battery_optimizer_lp_{WIP}")
log.info("Starting: %s", os.path.basename(__file__))


def ts():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def tprint(msg, flush=True):
    print(msg, flush=flush)


def dbg(lvl, cur, tag, msg):
    if cur >= lvl:
        tprint(f"[{ts()}] [{tag}:{lvl}] {msg}")


def my_log(tag, msg):
    print(f"[{ts()}] [{tag}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# DATA CLASSES
# ---------------------------------------------------------------------------

@dataclass
class HourSlot:
    dt: datetime
    price_eur_kwh: float = 0.0
    pv_kwh: float = 0.0
    load_kwh: float = 0.0
    soc_start_pct: float = 0.0
    soc_end_pct: float = 0.0
    action: str = "LOAD_FIRST"
    charge_kw: float = 0.0
    charge_target_pct: Optional[float] = None
    opp_charge: bool = False
    grid_kwh: float = 0.0
    cost_eur: float = 0.0
    forecast_temp_c: float = 0.0
    ref_temp_c: float = 0.0
    cost_fixed_eur: float = 0.0
    baseline_grid_kwh: float = 0.0
    baseline_cost_eur: float = 0.0
    baseline_cost_fixed_eur: float = 0.0
    ev_kwh: float = 0.0
    pv_curtail_kwh: float = 0.0   # PV curtailed in this slot (kWh)
    bat_kwh: float = 0.0          # DC battery change: positive=charging, negative=discharging
    cloud_cover_pct: float = 0.0
    ghi_ratio: float = 0.0        # forecast GHI / clear-sky GHI [0..1]
    gti_east_wm2: float = 0.0     # raw KNMI GTI east string (W/m²)
    gti_west_wm2: float = 0.0     # raw KNMI GTI west string (W/m²)
    pv_source: str = ""           # 'KNMI_GTI' | 'OM_GHI' | 'FORECAST_SOLAR' | 'CACHE'
    hp_correction_kwh: float = 0.0       # verwarmings-delta (warmtepomp) t.o.v. referentietemp
    hp_reserved_kwh: float = 0.0         # total reserved for the heat pump (profile + correction)
    cooling_correction_kwh: float = 0.0  # cooling delta (air conditioning) vs the temperature-blind profile
    pv_clearsky_kwh: float = 0.0         # measured clear-sky PV at this sun elevation (reference line)
    pv_clearsky_east_kwh: Optional[float] = None  # the same line per roof side, display only
    pv_clearsky_west_kwh: Optional[float] = None  # None = old calibration without the split keys

    def hour(self) -> int:
        return self.dt.hour

    def minute(self) -> int:
        return self.dt.minute

    def import_price(self) -> float:
        # all-in afnameprijs via gedeelde module (= EPEX + inkoop + energiebelasting)
        return ec.all_in_import(self.price_eur_kwh, tariff_for(self.dt.date()))

    def export_price(self) -> float:
        # export value through the shared module (aware of net metering)
        return ec.export_credit_price(self.price_eur_kwh, tariff_for(self.dt.date()))


# ---------------------------------------------------------------------------
# 1.  ENERGYZERO PRICES
# ---------------------------------------------------------------------------

ENERGYZERO_URL        = "https://api.energyzero.nl/v1/energyprices"
ENERGYZERO_PUBLIC_URL = "https://public.api.energyzero.nl/public/v1/prices"


def _ez_not_yet_published(r) -> bool:
    """True for the public API's 404 that means "no (complete) prices for this date yet"."""
    try:
        return r.json().get("code") == 5
    except Exception:
        return False


def _fetch_quarter_prices_public(target_date: date) -> dict[int, float]:
    """Fetch quarter prices from EnergyZero public API (96 prices/day).
    Returns {0..95}: key = hour*4 + minute//15 (local time)."""
    params = {
        "energyType": "ENERGY_TYPE_ELECTRICITY",
        "date":       target_date.strftime("%d-%m-%Y"),
        "interval":   "INTERVAL_QUARTER",
    }
    r = requests.get(ENERGYZERO_PUBLIC_URL, params=params, timeout=15)
    if r.status_code == 404 and _ez_not_yet_published(r):
        # The normal state for tomorrow until the day-ahead prices are out (~13:30-14:30):
        # the API answers 404 code 5 "prices do not span the whole requested date".
        # Not a failure, so no warning; the caller falls back / uses today as proxy.
        dbg(2, DEBUG_PRICES, "PRICES", f"Public API: {target_date} not published yet")
        return {}
    r.raise_for_status()
    # base_with_vat = EPEX spot + 21% VAT, excl. energy tax; same as old API inclBtw=true.
    prices = {}
    for item in r.json().get("base_with_vat", []):
        try:
            dt_utc   = datetime.strptime(item["start"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            dt_local = dt_utc.astimezone().replace(tzinfo=None)
            if dt_local.date() != target_date:
                continue
            key = dt_local.hour * 4 + dt_local.minute // 15
            prices[key] = float(item["price"]["value"])
        except Exception:
            continue
    return prices


def _fetch_hourly_expanded(target_date: date) -> dict[int, float]:
    """Fallback: old API interval=4 (hourly prices) expanded to 4 identical quarters.

    The window is the LOCAL day, sent in UTC: local midnight is 23:00Z (22:00Z in summer) of
    the day before. Asking 00:00Z-23:59Z instead (as until 2026-11-12) returned 23 hours and
    lost 00:00-01:00, which then fell to the DB backfill or the 0.15 last resort."""
    nxt   = target_date + timedelta(days=1)
    start = datetime(target_date.year, target_date.month, target_date.day).astimezone(timezone.utc)
    end   = (datetime(nxt.year, nxt.month, nxt.day).astimezone(timezone.utc)
             - timedelta(minutes=1))
    params = {
        "fromDate":  start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "tillDate":  end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "interval":  4,
        "usageType": 1,
        "inclBtw":   "true",
    }
    r = requests.get(ENERGYZERO_URL, params=params, timeout=15)
    r.raise_for_status()
    prices = {}
    for entry in r.json().get("Prices", []):
        try:
            dt_utc   = datetime.fromisoformat(entry["readingDate"].replace("Z", "+00:00"))
            dt_local = dt_utc.astimezone().replace(tzinfo=None)
            if dt_local.date() != target_date:
                continue
            h        = dt_local.hour
            p        = float(entry["price"])
            for q in range(4):
                prices[h * 4 + q] = p
        except Exception:
            continue
    return prices


def fetch_energyzero_prices(target_date: date) -> dict[int, float]:
    """Fetch quarter prices from EnergyZero.
    Primary: new public API with INTERVAL_QUARTER (96 quarters/day).
    Fallback: old API interval=4 (hourly) expanded to 4 identical quarters per hour.
    Returns {0..95}: key = hour*4 + minute//15."""
    dbg(2, DEBUG_PRICES, "PRICES", f"Fetching EnergyZero quarter prices for {target_date}")
    prices = {}
    try:
        prices = _fetch_quarter_prices_public(target_date)
        dbg(2, DEBUG_PRICES, "PRICES",
            f"Public API: {len(prices)} quarters for {target_date}")
    except Exception as exc:
        log.warning("EnergyZero public API FAILED: %s", exc)

    if len(prices) < 24:
        log.info("EnergyZero: public API returned %d quarters — falling back to hourly API",
                 len(prices))
        try:
            prices = _fetch_hourly_expanded(target_date)
            log.info("EnergyZero: hourly fallback -> %d quarters for %s", len(prices), target_date)
        except Exception as exc:
            log.warning("EnergyZero hourly fallback FAILED: %s", exc)

    dbg(2, DEBUG_PRICES, "PRICES",
        f"Parsed {len(prices)} quarter prices for {target_date}  "
        f"min={min(prices.values(), default=0):.4f}  max={max(prices.values(), default=0):.4f} €/kWh")
    log.info("EnergyZero: got %d quarter prices for %s", len(prices), target_date)
    return prices


def fetch_all_prices(today: date) -> dict[int, float]:
    """Fetch prices for today (0..95) and tomorrow (96..191). 192 quarter slots total."""
    tomorrow   = today + timedelta(days=1)
    p_today    = fetch_energyzero_prices(today)
    p_tomorrow = fetch_energyzero_prices(tomorrow)
    combined   = {q: v for q, v in p_today.items()}
    combined.update({q + 96: v for q, v in p_tomorrow.items()})
    if not p_tomorrow:
        log.warning("Tomorrow prices not yet published – using today as proxy")
        for q, v in p_today.items():
            combined.setdefault(q + 96, v)
    dbg(2, DEBUG_PRICES, "PRICES",
        f"Combined price dict: {len(combined)} quarter slots  today={len(p_today)}  tomorrow={len(p_tomorrow)}")
    return combined


def backfill_prices_from_db(conn, prices: dict[int, float], today: date,
                            tomorrow: date) -> int:
    """Fill quarters the live fetch did not return from electricity_prices.

    EnergyZero times out often enough (504 / read timeout) that a run comes back with few or ZERO
    quarters. Without this a missing quarter fell back to the 0.15 median-of-nothing ([] default),
    all-in 0.27 -- which on 2026-09-14 mispriced the 08:00 morning peak and flipped the action to
    LOAD_FIRST. The right day-ahead price is nearly always in the DB already (the midnight run
    writes it), so read it back; only when the DB has nothing either does a slot stay empty for the
    0.15 last resort. Live values are never overwritten -- only gaps are filled.
    """
    missing = [idx for idx in range(192) if idx not in prices]
    if not missing:
        return 0
    live_count = 192 - len(missing)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT ts, markttarief_kwh FROM electricity_prices "
            "WHERE ts >= %s AND ts < %s ORDER BY ts",
            (datetime(today.year, today.month, today.day),
             datetime(tomorrow.year, tomorrow.month, tomorrow.day) + timedelta(days=1)),
        )
        rows = cur.fetchall()
        cur.close()
    except Exception as exc:
        log.warning("Prijs-DB-fallback faalde: %s", exc)
        return 0

    filled = 0
    for ts, val in rows:
        if val is None:
            continue
        d = ts.date()
        if d == today:
            base = 0
        elif d == tomorrow:
            base = 96
        else:
            continue
        idx = base + ts.hour * 4 + ts.minute // 15
        if 0 <= idx < 192 and idx not in prices:
            prices[idx] = float(val)
            filled += 1

    if filled:
        log.warning("Prijs-fetch gaf %d/192 slots live; %d aangevuld uit "
                    "electricity_prices (EnergyZero-storing opgevangen)",
                    live_count, filled)
    return filled


def store_day_prices_to_db(conn, prices_0_95: dict, day) -> None:
    """Store EPEX quarter prices for one day in electricity_prices.
    Future dates use ON DUPLICATE KEY UPDATE so that day-ahead prices (published ~13:00)
    always overwrite the preliminary prices stored in an earlier run.
    Past/current dates keep INSERT IGNORE to protect realized prices from the P1 reader.
    prices_0_95: {0..95} -> key = hour*4 + minute//15."""
    if not prices_0_95:
        return
    rows = [
        (datetime(day.year, day.month, day.day, q // 4, (q % 4) * 15), p)
        for q, p in prices_0_95.items()
    ]
    today = date.today()
    try:
        with conn.cursor() as cur:
            if day > today:
                cur.executemany(
                    "INSERT INTO electricity_prices (ts, markttarief_kwh) VALUES (%s, %s) "
                    "ON DUPLICATE KEY UPDATE markttarief_kwh = VALUES(markttarief_kwh)",
                    rows,
                )
            else:
                cur.executemany(
                    "INSERT IGNORE INTO electricity_prices (ts, markttarief_kwh) VALUES (%s, %s)",
                    rows,
                )
        conn.commit()
        log.info("electricity_prices: %d quarters stored for %s", len(rows), day)
    except Exception as exc:
        log.warning("store_day_prices_to_db failed for %s: %s", day, exc)


def fetch_store_gas_price(conn, day) -> None:
    """Fetch daily gas price from EnergyZero and store in gas_prices. INSERT IGNORE."""
    start  = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    end    = start + timedelta(hours=23, minutes=59)
    params = {
        "fromDate":  start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "tillDate":  end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "interval":  4, "usageType": 3, "inclBtw": "true",
    }
    try:
        r = requests.get(ENERGYZERO_URL, params=params, timeout=15)
        r.raise_for_status()
        vals = [float(e["price"]) for e in r.json().get("Prices", []) if "price" in e]
        if not vals:
            log.warning("fetch_store_gas_price: no prices for %s", day)
            return
        avg = sum(vals) / len(vals)
        with conn.cursor() as cur:
            cur.execute(
                "INSERT IGNORE INTO gas_prices (date, markttarief_m3) VALUES (%s, %s)",
                (day, avg),
            )
        conn.commit()
        log.info("gas_prices: %.5f euro/m3 stored for %s", avg, day)
    except Exception as exc:
        log.warning("fetch_store_gas_price failed for %s: %s", day, exc)


# ---------------------------------------------------------------------------
# 2.  OPEN-METEO WEATHER
# ---------------------------------------------------------------------------

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
_WEATHER_CACHE = Path("/tmp/open_meteo_cache.json")

# --- Solcast PV forecast (comparison source; does NOT change the optimizer) ---
# Gated on env; free hobby tier ~10 calls/day -> 2 sites every 6 h = 8/day.
SOLCAST_API_KEY       = os.environ.get("SOLCAST_API_KEY", "")
SOLCAST_SITE_EAST     = os.environ.get("SOLCAST_SITE_EAST", "")
SOLCAST_SITE_WEST     = os.environ.get("SOLCAST_SITE_WEST", "")
SOLCAST_MIN_REFRESH_H = 6.0   # do not fetch more often than this (spare the API limit)

# --- CAMS Radiation (Copernicus / SoDa): satellite-MEASURED irradiance, ~2 days latency.
# Comparison/analysis source; does NOT change the optimizer. Gated on env.
# Free SoDa account -> the registered e-mail address is the 'username'. Max ~100 requests/day.
CAMS_USERNAME      = os.environ.get("CAMS_USERNAME", "")   # geregistreerd SoDa e-mailadres
CAMS_MIN_REFRESH_H = 12.0    # CAMS refreshes ~once a day; 12 h spares requests
CAMS_BACKFILL_DAYS = 7       # rolling window: the last N days up to 2 days ago
CAMS_URL           = "https://api.soda-solardata.com/service/wps"

# --- KNMI nowcast overlay: DOES drive the optimizer (0-4 h, ~99.8% accurate vs AROME ~94%).
# Overwrites the AROME PV for the first hours with the fresh KNMI nowcast, with a smooth transition
# to AROME at the seam and a fallback to AROME when the nowcast is missing or old.
# Backtest 21-07 -> 05-08 (828 slots): MAE 118.8 -> 87.2 Wh/slot (-27%), bias +20.6 -> +3.6 Wh (-83%).
PV_NOWCAST_OVERLAY       = os.environ.get("PV_NOWCAST_OVERLAY", "1") == "1"
PV_NOWCAST_HORIZON_H     = 4.0    # how far ahead the nowcast replaces AROME
PV_NOWCAST_BLEND_START_H = 3.0    # from here a linear fade nowcast -> AROME
PV_NOWCAST_MAX_AGE_MIN   = 90     # a fresh run is required; older => no overlay (fall back to AROME)
PV_NOWCAST_FALSEZERO_KWH  = 0.01  # nowcast <= dit = "≈0"
PV_NOWCAST_FALSEZERO_ELEV = 8.0   # ... and the sun above this angle (deg) => false zero (satellite data missing) -> AROME

# --- Clear-sky calibration: installation geometry correction on the AROME PV, per degree of sun
# elevation, derived from clear days (r = actual/AROME, after _pv_horizon_factor -> no double
# counting). Corrects mainly the east string's afternoon drop-out; weather independent. The file is
# regenerated on new clear days. Also writes the measured clear-sky PV (pcs) per slot for the chart
# reference.
PV_CLEARSKY_CALIB = os.environ.get("PV_CLEARSKY_CALIB", "1") == "1"
_PV_CALIB_PATH    = Path(__file__).resolve().parent / "pv_clearsky_calibration.json"
PCS_BLEND_H       = 0.75   # +- hours around solar noon over which pcs_m -> pcs_a is blended (removes the dent)

# --- Shade mask per sun azimuth x elevation (common/pv_shade.py, fitted by pv_shade_fit.py) ---
# Replaces both _pv_horizon_factor and r on the AROME PV: both only look at the sun elevation and
# were tuned in summer (morning sun from the NE, behind trees). In winter the morning sun comes from
# the SE (open) and the afternoon sun is low in the SW (shaded). The mask is fitted on the AROME
# forecast itself, so it also holds AROME's own bias -> skip r.
# Without a (fresh) mask in the DB: back to the old horizon factor + r.
PV_SHADE_MASK       = os.environ.get("PV_SHADE_MASK", "1") == "1"
PV_SHADE_REFIT_DAYS = float(os.environ.get("PV_SHADE_REFIT_DAYS", "7"))
_SHADE_MASK: Optional[dict] = None   # set in main(); None = old horizon factor + r


def _load_weather_cache() -> tuple[dict, dict[int, float]]:
    try:
        payload   = json.loads(_WEATHER_CACHE.read_text(encoding="utf-8"))
        radiation = payload["radiation"]
        ref_temp  = {int(k): v for k, v in payload["ref_temp_by_hour"].items()}
        age_min   = (time.time() - payload["ts"]) / 60
        log.warning("Open-Meteo: using cached forecast (age %.0f min)", age_min)
        return radiation, ref_temp
    except Exception:
        return {}, {}


def _fetch_om_fullday_ghi(target) -> dict[int, dict]:
    """Open-Meteo horizontal GHI for the FULL day (all 24 h), keyed by hour 0..23.

    Independent of fetch_weather(), which keeps only future hours and so cannot
    reconstruct the morning. Mirrors the dashboard's _fetch_om so the OM-raw
    reference total stays identical on both sides.
    """
    today = datetime.now().date()
    dd = (today - target).days
    params = {
        "latitude":      LAT,
        "longitude":     LON,
        "hourly":        "direct_radiation,diffuse_radiation",
        "timezone":      "Europe/Amsterdam",
        "past_days":     dd + 1 if dd > 0 else 0,
        "forecast_days": 1 if dd > 0 else abs(dd) + 2,
    }
    try:
        r = requests.get(OPEN_METEO_URL, params=params, timeout=15)
        r.raise_for_status()
        data = r.json()
    except Exception as exc:
        log.warning("OM-raw full-day fetch failed: %s", exc)
        return {}
    hourly = data.get("hourly", {})
    prefix = target.strftime("%Y-%m-%d")
    out: dict[int, dict] = {}
    for i, t in enumerate(hourly.get("time", [])):
        if t.startswith(prefix):
            out[int(t[11:13])] = {
                "direct":  float(hourly["direct_radiation"][i]  or 0),
                "diffuse": float(hourly["diffuse_radiation"][i] or 0),
            }
    return out


def om_raw_quarter_kwh(target) -> list[float]:
    """Per-quarter (96 slots) OM-raw PV (kWh) for `target` — pure Open-Meteo GHI.

    Weather-only reference baseline, independent of the (forward-only) schedule.
    Same per-quarter formula and end-of-hour GHI labelling as the dashboard's
    build_pv_forecast, so the OM-raw curve matches on both sides.

    Returns [] (not zeros) if the Open-Meteo fetch failed, so callers can tell a
    genuine all-night zero day apart from a fetch failure and avoid overwriting a
    good cached curve.
    """
    om = _fetch_om_fullday_ghi(target)
    if not om:
        return []
    out: list[float] = []
    for s in range(96):
        hr  = s // 4
        rad = om.get((hr + 1) % 24 if hr < 23 else 23, {})
        ghi = rad.get("direct", 0.0) + rad.get("diffuse", 0.0)
        out.append(min((ghi / 1000.0) * (PANEL_EAST_KWP + PANEL_WEST_KWP) * PANEL_EFF_CAL,
                       PEAK_MEASURED_KW) * SLOT_H)
    return out


def total_om_raw_kwh(target) -> float:
    """Full-day OM-raw PV total (kWh) = sum of the 96 quarter values."""
    return sum(om_raw_quarter_kwh(target))


def ensure_om_cache_table(conn):
    """Cache of the per-quarter OM-raw curve so the dashboard reads it from the DB
    (≤15 min old) instead of calling Open-Meteo itself. One row per slot_dt;
    upserted each run, so it always holds the latest snapshot."""
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS pv_om_forecast (
            slot_dt    DATETIME NOT NULL PRIMARY KEY,
            om_raw_kwh FLOAT,
            created_at DATETIME NOT NULL,
            INDEX (created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    conn.commit()
    cur.close()


def write_om_forecast_cache(conn, target, quarters: list[float], run_ts: datetime):
    """Upsert the 96 per-quarter OM-raw values for `target` (latest snapshot)."""
    rows = [
        (datetime(target.year, target.month, target.day, s // 4, (s % 4) * 15),
         float(quarters[s]), run_ts)
        for s in range(96)
    ]
    cur = conn.cursor()
    cur.executemany("""
        INSERT INTO pv_om_forecast (slot_dt, om_raw_kwh, created_at)
        VALUES (%s,%s,%s)
        ON DUPLICATE KEY UPDATE om_raw_kwh=VALUES(om_raw_kwh), created_at=VALUES(created_at)
    """, rows)
    conn.commit()
    cur.close()


def ensure_solcast_cache_table(conn):
    """Cache of the Solcast PV forecast (east+west combined) per period, so the dashboard reads the
    Solcast line from the DB. One row per slot_dt; upsert."""
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS pv_solcast_forecast (
            slot_dt    DATETIME NOT NULL PRIMARY KEY,
            pv_kwh     FLOAT,
            created_at DATETIME NOT NULL,
            INDEX (created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    conn.commit()
    cur.close()


def _fetch_solcast_site(resource_id: str) -> dict:
    """Fetch the Solcast forecast for one site. Returns {period_start (naive local): (kw, hours)}."""
    url = (f"https://api.solcast.com.au/rooftop_sites/{resource_id}/forecasts"
           f"?api_key={SOLCAST_API_KEY}&format=json&hours=48")
    r = requests.get(url, timeout=20)
    r.raise_for_status()
    out = {}
    for f in r.json().get("forecasts", []):
        hrs = 0.5 if f.get("period", "PT30M") == "PT30M" else 1.0
        # period_end is UTC; convert to local time and determine the period START
        pe  = datetime.fromisoformat(f["period_end"].replace("Z", "+00:00")).astimezone()
        start = (pe - timedelta(hours=hrs)).replace(tzinfo=None)
        out[start] = (float(f.get("pv_estimate") or 0.0), hrs)
    return out


def update_solcast_cache(conn) -> None:
    """Refresh (at most every SOLCAST_MIN_REFRESH_H) the Solcast cache: east+west -> pv_kwh per
    period. Comparison only; does NOT touch the optimizer decisions. Gated on env config."""
    if not (SOLCAST_API_KEY and SOLCAST_SITE_EAST and SOLCAST_SITE_WEST):
        return
    ensure_solcast_cache_table(conn)
    cur = conn.cursor()
    cur.execute("SELECT MAX(created_at) FROM pv_solcast_forecast")
    last = cur.fetchone()[0]
    cur.close()
    if last is not None and (datetime.now() - last).total_seconds() < SOLCAST_MIN_REFRESH_H * 3600:
        return  # still fresh enough -> spare API calls
    try:
        east = _fetch_solcast_site(SOLCAST_SITE_EAST)
        west = _fetch_solcast_site(SOLCAST_SITE_WEST)
    except Exception as exc:
        log.warning("Solcast fetch failed: %s — keeping cached curve", exc)
        return
    run_ts = datetime.now()
    rows = []
    for slot in sorted(set(east) | set(west)):
        e_kw, hrs = east.get(slot, (0.0, 0.5))
        w_kw, _   = west.get(slot, (0.0, 0.5))
        # east+west kWh in this period, with the local horizon correction (Solcast does not know
        # the local obstruction) -- the same _pv_horizon_factor as the optimizer and the CAMS cache.
        rows.append((slot, (e_kw + w_kw) * hrs * _pv_horizon_factor(slot), run_ts))
    if not rows:
        return
    cur = conn.cursor()
    cur.executemany("""
        INSERT INTO pv_solcast_forecast (slot_dt, pv_kwh, created_at)
        VALUES (%s,%s,%s)
        ON DUPLICATE KEY UPDATE pv_kwh=VALUES(pv_kwh), created_at=VALUES(created_at)
    """, rows)
    conn.commit()
    cur.close()
    log.info("Solcast cache updated: %d periods (oost+west)", len(rows))


def ensure_cams_cache_table(conn):
    """Cache of CAMS satellite irradiance, converted to estimated PV kWh per 15-min slot.
    One row per slot_dt; upsert. Analysis only -- does NOT touch the optimizer."""
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS pv_cams_radiation (
            slot_dt    DATETIME NOT NULL PRIMARY KEY,
            pv_kwh     FLOAT,
            ghi_wh_m2  FLOAT,
            created_at DATETIME NOT NULL,
            INDEX (created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    conn.commit()
    cur.close()


def _fetch_cams_radiation(date_begin: str, date_end: str) -> dict:
    """Fetch CAMS Radiation (GHI, Wh/m2 per 15 min) for [date_begin, date_end] (YYYY-MM-DD).
    Returns {naive local slot_start: ghi_wh_m2}. CAMS times are UT -> converted to local.
    CSV: '#' header lines, then the column header line, then ';'-separated data; 'Observation
    period' = 'start/end' ISO UT, column 'GHI' = Wh/m2 over the period (verbose=false -> integrated)."""
    user = CAMS_USERNAME.replace("@", "%2540")     # @ double-encoded as SoDa requires
    data_inputs = (
        f"latitude={LAT};longitude={LON};altitude=-999;"
        f"date_begin={date_begin};date_end={date_end};"
        f"time_ref=UT;summarization=PT15M;username={user};verbose=false"
    )
    url = (f"{CAMS_URL}?Service=WPS&Request=Execute&Identifier=get_cams_radiation"
           f"&version=1.0.0&RawDataOutput=irradiation&DataInputs={data_inputs}")
    r = requests.get(url, timeout=60)
    r.raise_for_status()
    out: dict = {}
    ghi_idx = None
    for line in r.text.splitlines():
        raw = line.strip()
        if not raw:
            continue
        if raw.startswith("#"):
            # The column header is the comment line that starts with 'Observation period' (pvlib
            # convention). Find 'GHI' by name -- robust against column order.
            header = raw.lstrip("# ").strip()
            if header.startswith("Observation period"):
                hdr = [c.strip() for c in header.split(";")]
                if "GHI" in hdr:
                    ghi_idx = hdr.index("GHI")
            continue
        if ghi_idx is None:                         # data before the header: skip
            continue
        cols   = [c.strip() for c in raw.split(";")]
        period = cols[0] if cols else ""
        if "/" not in period or ghi_idx >= len(cols):
            continue
        try:
            start_iso = period.split("/")[0].split(".")[0]    # 'YYYY-MM-DDTHH:MM:SS'
            start_utc = datetime.fromisoformat(start_iso).replace(tzinfo=timezone.utc)
            local     = start_utc.astimezone().replace(tzinfo=None)
            out[local] = float(cols[ghi_idx])
        except (ValueError, IndexError):
            continue
    return out


def update_cams_cache(conn) -> None:
    """Refresh (at most every CAMS_MIN_REFRESH_H) the CAMS cache. Satellite-measured GHI -> estimated
    PV kWh per 15-min slot through the same GHI fallback as the optimizer (PANEL_EFF_CAL, horizontal).
    Analysis only; does NOT touch the optimizer decisions. Gated on CAMS_USERNAME."""
    if not CAMS_USERNAME:
        return
    ensure_cams_cache_table(conn)
    cur = conn.cursor()
    cur.execute("SELECT MAX(created_at) FROM pv_cams_radiation")
    last = cur.fetchone()[0]
    cur.close()
    if last is not None and (datetime.now() - last).total_seconds() < CAMS_MIN_REFRESH_H * 3600:
        return  # still fresh enough -> spare API calls
    date_end   = date.today() - timedelta(days=2)            # CAMS data up to ~2 days ago
    date_begin = date_end - timedelta(days=CAMS_BACKFILL_DAYS)
    try:
        ghi = _fetch_cams_radiation(date_begin.isoformat(), date_end.isoformat())
    except Exception as exc:
        log.warning("CAMS fetch failed: %s — keeping cached curve", exc)
        return
    if not ghi:
        log.warning("CAMS: geen rijen geparsed — cache ongewijzigd")
        return
    run_ts = datetime.now()
    kwp    = PANEL_EAST_KWP + PANEL_WEST_KWP
    # pv_kwh = horizontal GHI -> PV, with the local horizon correction (east morning / west late
    # afternoon), identical to what the optimizer applies to its own estimate. ghi_wh_m2 stays raw.
    rows   = [(slot, (ghi_wh / 1000.0) * kwp * PANEL_EFF_CAL * _pv_horizon_factor(slot), ghi_wh, run_ts)
              for slot, ghi_wh in sorted(ghi.items())]
    cur = conn.cursor()
    cur.executemany("""
        INSERT INTO pv_cams_radiation (slot_dt, pv_kwh, ghi_wh_m2, created_at)
        VALUES (%s,%s,%s,%s)
        ON DUPLICATE KEY UPDATE pv_kwh=VALUES(pv_kwh), ghi_wh_m2=VALUES(ghi_wh_m2),
                                created_at=VALUES(created_at)
    """, rows)
    conn.commit()
    cur.close()
    log.info("CAMS cache updated: %d slots (%s..%s)", len(rows), date_begin, date_end)


def _fetch_forecast_solar() -> dict:
    panels   = [
        (PANEL_EAST_KWP, PANEL_TILT, PANEL_EAST_AZI - 180),
        (PANEL_WEST_KWP, PANEL_TILT, PANEL_WEST_AZI - 180),
    ]
    combined: dict[str, float] = {}
    for kwp, tilt, az in panels:
        url = f"https://api.forecast.solar/estimate/{LAT}/{LON}/{tilt}/{az:.0f}/{kwp}"
        try:
            r = requests.get(url, timeout=15)
            r.raise_for_status()
            wh_period = r.json().get("result", {}).get("watt_hours_period", {})
            for ts_str, wh in wh_period.items():
                iso = ts_str[:16].replace(" ", "T")
                combined[iso] = combined.get(iso, 0.0) + float(wh)
        except Exception as exc:
            log.warning("Forecast.Solar fetch failed (az=%+.0f): %s", az, exc)

    if not combined:
        return {}

    now_iso   = datetime.now().strftime("%Y-%m-%dT%H:00")
    radiation: dict = {}
    for iso, wh in combined.items():
        if iso >= now_iso:
            radiation[iso] = {
                "direct": 1.0, "diffuse": 0.0, "ghi": 1.0,
                "temp_c": 10.0,
                "pv_kwh": min(wh / 1000.0, PEAK_MEASURED_KW),
            }
    log.info("Forecast.Solar fallback: %d slots  peak=%.2f kWh",
             len(radiation), max((v["pv_kwh"] for v in radiation.values()), default=0.0))
    return radiation


def _fetch_knmi_gti(tilt: int, azimuth: int) -> dict[str, float]:
    """GTI (W/m²) on a tilted plane via KNMI HARMONIE AROME Netherlands.
    2 km resolution, updated hourly, 48 h ahead.
    Open-Meteo computes GTI from KNMI GHI via the Perez-Muller-Witwer model.
    azimuth: 0=South, -90=East, +90=West (Open-Meteo convention).
    Returns {iso_hour: gti_wm2} for current and future hours."""
    params = {
        "latitude":      LAT,
        "longitude":     LON,
        "hourly":        "global_tilted_irradiance",
        "tilt":          tilt,
        "azimuth":       azimuth,
        "models":        "knmi_harmonie_arome_netherlands",
        "timezone":      "Europe/Amsterdam",
        "forecast_days": 3,
    }
    now_iso = datetime.now().strftime("%Y-%m-%dT%H:00")
    try:
        r = requests.get(OPEN_METEO_URL, params=params, timeout=15)
        r.raise_for_status()
        data = r.json()
    except Exception as exc:
        log.warning("KNMI GTI fetch failed (tilt=%d az=%+d): %s", tilt, azimuth, exc)
        return {}
    hourly = data.get("hourly", {})
    times  = hourly.get("time", [])
    gti    = hourly.get("global_tilted_irradiance", [])
    return {
        t: float(gti[i] or 0)
        for i, t in enumerate(times)
        if t >= now_iso and i < len(gti) and gti[i] is not None
    }


def _fetch_knmi_temperature() -> dict[str, float]:
    """Ambient temperature (°C) at 2 m height from KNMI HARMONIE AROME Netherlands.
    Same model and resolution as _fetch_knmi_gti — keeps temperature source consistent.
    Returns {iso_hour: temp_c} for current and future hours."""
    params = {
        "latitude":      LAT,
        "longitude":     LON,
        "hourly":        "temperature_2m",
        "models":        "knmi_harmonie_arome_netherlands",
        "timezone":      "Europe/Amsterdam",
        "forecast_days": 3,
    }
    now_iso = datetime.now().strftime("%Y-%m-%dT%H:00")
    try:
        r = requests.get(OPEN_METEO_URL, params=params, timeout=15)
        r.raise_for_status()
        data = r.json()
    except Exception as exc:
        log.warning("KNMI temperature fetch failed: %s", exc)
        return {}
    hourly = data.get("hourly", {})
    times  = hourly.get("time", [])
    temps  = hourly.get("temperature_2m", [])
    result = {
        t: float(temps[i])
        for i, t in enumerate(times)
        if t >= now_iso and i < len(temps) and temps[i] is not None
    }
    log.info("KNMI temperature: %d slots (model=knmi_harmonie_arome_netherlands)", len(result))
    return result


def fetch_weather() -> tuple[dict, dict[int, float]]:
    skip              = _read_load_skip_days()
    effective_history = max(HISTORY_DAYS, skip) if skip > 0 else HISTORY_DAYS
    past_days_needed  = skip + effective_history  # covers the full load profile period
    params = {
        "latitude":      LAT,
        "longitude":     LON,
        "hourly":        "direct_radiation,diffuse_radiation,temperature_2m,cloud_cover,terrestrial_radiation",
        "timezone":      "Europe/Amsterdam",
        "past_days":     past_days_needed,
        "forecast_days": 2,
    }
    _MAX_RETRIES = 5
    data = None
    for attempt in range(1, _MAX_RETRIES + 1):
        delay = 5 * (2 ** (attempt - 1))
        try:
            r = requests.get(OPEN_METEO_URL, params=params, timeout=20)
            r.raise_for_status()
            data = r.json()
            break
        except Exception as exc:
            if attempt < _MAX_RETRIES:
                dbg(1, DEBUG_SOLAR, "SOLAR",
                    f"Open-Meteo attempt {attempt}/{_MAX_RETRIES} failed: {exc} — retrying in {delay}s")
                time.sleep(delay)
            else:
                log.warning("Open-Meteo fetch failed after %d attempts: %s", _MAX_RETRIES, exc)
                fs = _fetch_forecast_solar()
                if fs:
                    return fs, {}
                return _load_weather_cache()
    if data is None:
        fs = _fetch_forecast_solar()
        if fs:
            return fs, {}
        return _load_weather_cache()

    hourly  = data.get("hourly", {})
    times   = hourly.get("time", [])
    direct  = hourly.get("direct_radiation", [])
    diffuse = hourly.get("diffuse_radiation", [])
    temps   = hourly.get("temperature_2m", [])
    clouds  = hourly.get("cloud_cover", [])
    terr    = hourly.get("terrestrial_radiation", [])

    now_dt        = datetime.now()
    now_iso       = now_dt.strftime("%Y-%m-%dT%H:00")
    ref_since_iso = (now_dt - timedelta(days=skip + effective_history)).strftime("%Y-%m-%dT%H:00")
    ref_until_iso = (now_dt - timedelta(days=skip)).strftime("%Y-%m-%dT%H:00")

    radiation: dict = {}
    past_temps_by_hour: dict[int, list[float]] = {h: [] for h in range(24)}

    for i, t in enumerate(times):
        d    = float(direct[i]  or 0)
        f    = float(diffuse[i] or 0)
        temp = float(temps[i]) if temps[i] is not None else None
        cc   = float(clouds[i]) if i < len(clouds) and clouds[i] is not None else 0.0
        tr   = float(terr[i])   if i < len(terr)   and terr[i]   is not None else 0.0
        csg  = _clearsky_ghi(tr)
        ghi_ratio = min(1.0, (d + f) / csg) if csg > 10.0 else 0.0
        if t >= now_iso:
            radiation[t] = {"direct": d, "diffuse": f, "ghi": d + f,
                            "temp_c": temp if temp is not None else 10.0,
                            "cloud_cover_pct": cc, "ghi_ratio": ghi_ratio}
        elif ref_since_iso <= t < ref_until_iso:
            if temp is not None:
                past_temps_by_hour[int(t[11:13])].append(temp)

    ref_temp_by_hour = {
        h: sum(v) / len(v) if v else 10.0
        for h, v in past_temps_by_hour.items()
    }
    log.info("Open-Meteo: %d forecast slots  ref_temp avg=%.1f°C  (ref %s – %s, %d days)",
             len(radiation), sum(ref_temp_by_hour.values()) / 24,
             ref_since_iso[:10], ref_until_iso[:10], effective_history)

    # KNMI GTI for east and west string (updated hourly, 2 km resolution)
    gti_oost = _fetch_knmi_gti(PANEL_TILT, PANEL_EAST_AZI - 180)
    gti_west = _fetch_knmi_gti(PANEL_TILT, PANEL_WEST_AZI - 180)
    for iso, val in gti_oost.items():
        radiation.setdefault(iso, {})["gti_east"] = val
    for iso, val in gti_west.items():
        radiation.setdefault(iso, {})["gti_west"] = val
    log.info("KNMI GTI: %d east slots  %d west slots merged", len(gti_oost), len(gti_west))
    knmi_temp = _fetch_knmi_temperature()
    for iso, temp in knmi_temp.items():
        radiation.setdefault(iso, {})["knmi_temp_c"] = temp

    try:
        _WEATHER_CACHE.write_text(json.dumps({
            "ts":               time.time(),
            "radiation":        radiation,
            "ref_temp_by_hour": ref_temp_by_hour,
        }), encoding="utf-8")
    except Exception as exc:
        log.warning("Open-Meteo: could not write cache: %s", exc)

    return radiation, ref_temp_by_hour


# ---------------------------------------------------------------------------
# 3.  PV POWER ESTIMATE
# ---------------------------------------------------------------------------

def _solar_noon(d) -> float:
    from zoneinfo import ZoneInfo
    if hasattr(d, "date"):
        d = d.date()
    tz         = ZoneInfo("Europe/Amsterdam")
    aware      = datetime(d.year, d.month, d.day, 12, tzinfo=tz)
    dst_offset = aware.dst()
    return SOLAR_NOON_CEST if dst_offset is not None and dst_offset.total_seconds() > 0 else SOLAR_NOON_CET


def _solar_elevation_deg(dt_local: datetime, lat: float = LAT, lon: float = LON) -> float:
    """Approximate solar elevation angle (degrees) above horizon for dt_local.

    Uses Spencer/Duffie equations, accurate to ~0.5° for our purposes.
    dt_local may be timezone-naive (assumed Europe/Amsterdam) or tz-aware.
    """
    from zoneinfo import ZoneInfo
    if dt_local.tzinfo is None:
        dt_local = dt_local.replace(tzinfo=ZoneInfo("Europe/Amsterdam"))
    doy = dt_local.timetuple().tm_yday
    # Solar declination (degrees)
    decl = math.radians(23.45 * math.sin(math.radians(360 / 365 * (doy - 81))))
    # Equation of time (minutes)
    B = math.radians(360 / 365 * (doy - 81))
    eot_min = 9.87 * math.sin(2 * B) - 7.53 * math.cos(B) - 1.5 * math.sin(B)
    # Solar noon in UTC hours
    solar_noon_utc_h = 12.0 - eot_min / 60.0 - lon / 15.0
    # Decimal UTC hour
    utc_offset_h = dt_local.utcoffset().total_seconds() / 3600.0
    utc_h = dt_local.hour + dt_local.minute / 60.0 - utc_offset_h
    hour_angle = math.radians((utc_h - solar_noon_utc_h) * 15.0)
    lat_r = math.radians(lat)
    sin_elev = (math.sin(lat_r) * math.sin(decl) +
                math.cos(lat_r) * math.cos(decl) * math.cos(hour_angle))
    return math.degrees(math.asin(max(-1.0, min(1.0, sin_elev))))


def _pv_horizon_factor(dt_local: datetime) -> float:
    """Scale factor [0..1] for local horizon obstruction — morning and evening.

    Before solar noon (east panels): gradual ramp 5°→20°  (trees/terrain).
    After solar noon  (west panels): narrow ramp  5°→9°   (building roofline).

    Both sides share PV_HORIZON_ELEV_ZERO as the hard floor; the ceiling differs.
    Season-agnostic: solar elevation is recomputed for every slot.
    """
    solar_noon_h = _solar_noon(dt_local)
    current_h = dt_local.hour + dt_local.minute / 60.0
    elev_full = (PV_HORIZON_EAST_ELEV_FULL if current_h < solar_noon_h
                 else PV_HORIZON_WEST_ELEV_FULL)
    elev = _solar_elevation_deg(dt_local)
    if elev <= PV_HORIZON_ELEV_ZERO:
        return 0.0
    if elev >= elev_full:
        return 1.0
    return (elev - PV_HORIZON_ELEV_ZERO) / (elev_full - PV_HORIZON_ELEV_ZERO)


def _pv_geometry_factor(dt_local: datetime) -> float:
    """Geometry factor for a slot's AROME PV: the shade mask when it is loaded, else the old
    elevation-only horizon factor."""
    f = ps.factor(_SHADE_MASK, dt_local, LAT, LON)
    return _pv_horizon_factor(dt_local) if f is None else f


def apply_pv_calibration(pv: float, calib_r: float, pv_src_override: Optional[str],
                         mask_active: bool) -> tuple[float, Optional[str]]:
    """(pv, source label) after the calibration on one slot's AROME PV.

    - Nowcast/blend already overwrites (0-4 h): do nothing.
    - Shade mask active: do NOT apply r -- the mask is fitted on the AROME forecast and already
      holds AROME's bias; r on top counts it twice (backtest 11-2026: Sep-Oct +2 to +12% too high).
    - Otherwise the old r calibration per sun elevation."""
    if pv_src_override is not None:
        return pv, pv_src_override
    if mask_active:
        return pv, "AROME_SHADE"
    if calib_r != 1.0:
        return pv * calib_r, "AROME_CALIB"
    return pv, None


def _panel_params() -> dict:
    """PV constants for pv_shade_fit: the same formulas as _hourly_pv and read_knmi."""
    return {"kwp_e": PANEL_EAST_KWP, "kwp_w": PANEL_WEST_KWP, "pr": PANEL_PR_GTI,
            "noct": PANEL_NOCT_C, "tcoef": PANEL_TEMP_COEFF, "peak": PEAK_MEASURED_KW,
            "total_kwp": PANEL_EAST_KWP + PANEL_WEST_KWP, "eff_cal": PANEL_EFF_CAL}


def load_shade_mask(conn, now: datetime, refit: bool) -> Optional[dict]:
    """The AROME shade mask for this run (None = old correction). `refit` only in live runs: refit
    both masks when they are missing or older than PV_SHADE_REFIT_DAYS."""
    if not PV_SHADE_MASK:
        return None
    if refit:
        pv_shade_fit.maybe_refit(conn, now, _panel_params(), LAT, LON, PV_SHADE_REFIT_DAYS)
    mask = ps.load_mask(conn, "arome", now)
    if mask:
        log.info("PV-schaduwmasker 'arome' actief (gefit %s)", mask["fitted_at"])
    else:
        log.info("PV-schaduwmasker niet beschikbaar -- oude horizonfactor + r")
    return mask


def _clearsky_ghi(terrestrial_wm2: float) -> float:
    """Clear-sky GHI (W/m²) with air-mass correction.

    Replaces fixed ATM_TRANSMIT=0.75 which overestimates clear-sky GHI at low
    solar elevation (morning/evening), causing artificially low ghi_ratio.

    Air mass:    Kasten-Young (1989)
    Transmittance: Hottel (1976) — temperate climate, 23 km visibility

    At noon (~60°, am≈1.15): τ≈0.77 — nearly identical to old 0.75.
    At evening (~10°, am≈5.6): τ≈0.34 — correct attenuation (was: always 0.75).
    """
    if terrestrial_wm2 < 1.0:
        return 0.0
    _E0 = 1361.0  # extraterrestrial solar irradiance (W/m²), mean
    sin_elev = min(1.0, terrestrial_wm2 / _E0)
    if sin_elev <= 0.0:
        return 0.0
    elev_deg = math.degrees(math.asin(sin_elev))
    # Kasten-Young (1989): robust for elevations from ~2°
    am = 1.0 / (sin_elev + 0.50572 * (elev_deg + 6.07995) ** -1.6364)
    # Hottel (1976): τ = 0.56·(e^{-0.65·am} + e^{-0.095·am})
    transmit = 0.56 * (math.exp(-0.65 * am) + math.exp(-0.095 * am))
    return terrestrial_wm2 * transmit


def estimate_pv_kwh_per_hour(radiation: dict, dt: datetime) -> float:
    """Estimate PV production (kWh) for hour dt.

    Primary: KNMI HARMONIE AROME GTI for east and west string.
    Fallback: Open-Meteo horizontal GHI × PANEL_EFF_CAL.
    Emergency fallback: Forecast.Solar (pv_kwh directly in radiation dict).
    """
    key = dt.strftime("%Y-%m-%dT%H:00")
    rad = radiation.get(key, {})

    # Forecast.Solar emergency fallback provides pv_kwh directly
    if "pv_kwh" in rad:
        return rad["pv_kwh"]

    # KNMI labels radiation at the END of the hour (same as OM) -> +1h offset
    key_gti = (dt + timedelta(hours=1)).strftime("%Y-%m-%dT%H:00")
    rad_gti = radiation.get(key_gti, {})
    gti_e = rad_gti.get("gti_east")
    gti_w = rad_gti.get("gti_west")

    if gti_e is not None and gti_w is not None:
        raw_pv   = (gti_e / 1000.0 * PANEL_EAST_KWP + gti_w / 1000.0 * PANEL_WEST_KWP) * PANEL_PR_GTI
        t_amb    = rad_gti.get("knmi_temp_c", rad_gti.get("temp_c", 25.0))
        t_panel  = t_amb + (PANEL_NOCT_C - 20.0) * min(1.0, (gti_e + gti_w) / 800.0)
        t_factor = max(0.60, 1.0 - max(0.0, (t_panel - 25.0) * PANEL_TEMP_COEFF))
        pv_kwh   = min(raw_pv * t_factor, PEAK_MEASURED_KW)
        dbg(3, DEBUG_SOLAR, "SOLAR",
            f"PV {dt.strftime('%d %H:00')}  GTI-e={gti_e:.0f} GTI-w={gti_w:.0f}"
            f"  PR={PANEL_PR_GTI}  T_amb={t_amb:.1f}°C  T_panel={t_panel:.1f}°C"
            f"  t_factor={t_factor:.3f}  pv_kwh={pv_kwh:.3f}")
        return pv_kwh

    # Fallback: Open-Meteo horizontal GHI (timestamp +1 hour for end-of-hour label)
    key_om = (dt + timedelta(hours=1)).strftime("%Y-%m-%dT%H:00")
    rad_om = radiation.get(key_om, {})
    ghi_om = rad_om.get("direct", 0.0) + rad_om.get("diffuse", 0.0)
    pv_kwh = min((ghi_om / 1000.0) * (PANEL_EAST_KWP + PANEL_WEST_KWP) * PANEL_EFF_CAL,
                 PEAK_MEASURED_KW)
    dbg(2, DEBUG_SOLAR, "SOLAR",
        f"PV {dt.strftime('%d %H:00')}  KNMI GTI unavailable"
        f" — OM GHI fallback ghi={ghi_om:.0f}  pv_kwh={pv_kwh:.3f}")
    return pv_kwh


def estimate_pv_kwh_per_quarter(radiation: dict, dt: datetime, qtr: int) -> float:
    """Estimate PV production (kWh) for quarter slot dt (qtr=0..3).

    Linearly interpolates between adjacent hour midpoints (GTI at :30) to
    remove the sawtooth artefact caused by giving all four quarters within
    an hour the same value.

    Interpolation weights (midpoint average per quarter):
      qtr=0 (:00–:15): 0.375·GTI_prev + 0.625·GTI_curr
      qtr=1 (:15–:30): 0.125·GTI_prev + 0.875·GTI_curr
      qtr=2 (:30–:45): 0.875·GTI_curr + 0.125·GTI_next
      qtr=3 (:45–:60): 0.625·GTI_curr + 0.375·GTI_next

    Fallbacks (no interpolation possible):
    - Forecast.Solar (pv_kwh direct) -> hourly value × SLOT_H.
    - Adjacent hour absent -> use curr (flat estimate for that quarter).
    - KNMI GTI unavailable for curr hour -> OM GHI fallback.
    """
    key = dt.strftime("%Y-%m-%dT%H:00")
    rad = radiation.get(key, {})

    # Forecast.Solar emergency fallback — no interpolation possible
    if "pv_kwh" in rad:
        return rad["pv_kwh"] * SLOT_H

    dt_h = dt.replace(minute=0, second=0, microsecond=0)

    def _hourly_pv(dt_hour: datetime) -> Optional[float]:
        """PV kWh/hour via KNMI GTI for dt_hour; None if unavailable."""
        key_gti = (dt_hour + timedelta(hours=1)).strftime("%Y-%m-%dT%H:00")
        r = radiation.get(key_gti, {})
        gti_e = r.get("gti_east")
        gti_w = r.get("gti_west")
        if gti_e is not None and gti_w is not None:
            raw_pv   = (gti_e / 1000.0 * PANEL_EAST_KWP + gti_w / 1000.0 * PANEL_WEST_KWP) * PANEL_PR_GTI
            t_amb    = r.get("knmi_temp_c", r.get("temp_c", 25.0))
            t_panel  = t_amb + (PANEL_NOCT_C - 20.0) * min(1.0, (gti_e + gti_w) / 800.0)
            t_factor = max(0.60, 1.0 - max(0.0, (t_panel - 25.0) * PANEL_TEMP_COEFF))
            return max(0.0, min(raw_pv * t_factor, PEAK_MEASURED_KW))
        return None

    pv_curr = _hourly_pv(dt_h)

    if pv_curr is None:
        # KNMI GTI unavailable for this hour -> OM GHI fallback (no interpolation)
        raw = estimate_pv_kwh_per_hour(radiation, dt) * SLOT_H
        return raw * _pv_horizon_factor(dt)

    pv_prev = _hourly_pv(dt_h - timedelta(hours=1))
    pv_next = _hourly_pv(dt_h + timedelta(hours=1))

    # Adjacent hour absent -> conservatively use curr (flat estimate)
    if pv_prev is None:
        pv_prev = pv_curr
    if pv_next is None:
        pv_next = pv_curr

    if qtr == 0:
        pv_h_interp = 0.375 * pv_prev + 0.625 * pv_curr
    elif qtr == 1:
        pv_h_interp = 0.125 * pv_prev + 0.875 * pv_curr
    elif qtr == 2:
        pv_h_interp = 0.875 * pv_curr + 0.125 * pv_next
    else:  # qtr == 3
        pv_h_interp = 0.625 * pv_curr + 0.375 * pv_next

    morning_factor = _pv_geometry_factor(dt)
    dbg(3, DEBUG_SOLAR, "SOLAR",
        f"PV-interp {dt.strftime('%d %H:%M')} qtr={qtr}"
        f"  prev={pv_prev:.3f}  curr={pv_curr:.3f}  next={pv_next:.3f}"
        f"  interp={pv_h_interp:.3f}  mf={morning_factor:.2f}"
        f"  slot={pv_h_interp * SLOT_H * morning_factor:.4f} kWh")

    return min(pv_h_interp, PEAK_MEASURED_KW) * SLOT_H * morning_factor


def get_slot_weather_attrs(radiation: dict, dt: datetime) -> tuple[float, float]:
    """Return (cloud_cover_pct, ghi_ratio) for hour dt from the radiation dict.
    OM labels at end of hour -> +1h offset (same as GTI/GHI)."""
    key = (dt + timedelta(hours=1)).strftime("%Y-%m-%dT%H:00")
    rad = radiation.get(key, {})
    return rad.get("cloud_cover_pct", 0.0), rad.get("ghi_ratio", 0.0)


def get_pv_forecast_details(radiation: dict, dt: datetime) -> tuple[float, float, str]:
    """Return (gti_east_wm2, gti_west_wm2, pv_source) for hour dt.
    Mirrors the source selection in estimate_pv_kwh_per_hour for traceability."""
    key_now = dt.strftime("%Y-%m-%dT%H:00")
    rad_now = radiation.get(key_now, {})
    if "pv_kwh" in rad_now:
        return 0.0, 0.0, "FORECAST_SOLAR"
    key_gti = (dt + timedelta(hours=1)).strftime("%Y-%m-%dT%H:00")
    rad_gti = radiation.get(key_gti, {})
    gti_e = rad_gti.get("gti_east")
    gti_w = rad_gti.get("gti_west")
    if gti_e is not None and gti_w is not None:
        return float(gti_e), float(gti_w), "KNMI_GTI"
    return 0.0, 0.0, "OM_GHI"


def load_nowcast_overlay(conn, now: datetime) -> dict:
    """Fresh KNMI nowcast (pv_kwh per 15-min slot) from the latest run, for the in-day PV overlay.
    Empty dict when disabled or when the newest run is older than PV_NOWCAST_MAX_AGE_MIN -- then the
    optimizer falls back to AROME (robust)."""
    if not PV_NOWCAST_OVERLAY:
        return {}
    try:
        with contextlib.closing(conn.cursor()) as cur:
            cur.execute("SELECT MAX(run_dt) FROM pv_knmi_nowcast")
            run = cur.fetchone()[0]
            if run is None or (now - run).total_seconds() > PV_NOWCAST_MAX_AGE_MIN * 60:
                log.info("PV nowcast-overlay: geen verse run (laatste=%s) — AROME only", run)
                return {}
            cur.execute("SELECT slot_dt, pv_kwh FROM pv_knmi_nowcast WHERE run_dt=%s", (run,))
            overlay = {r[0]: float(r[1]) for r in cur.fetchall()}
        log.info("PV nowcast-overlay: run %s, %d slots (0-%.0fu)",
                 run, len(overlay), PV_NOWCAST_HORIZON_H)
        return overlay
    except Exception as exc:
        log.warning("PV nowcast-overlay laden faalde: %s — AROME only", exc)
        return {}


# WP planner coordination (2026-11-03): wp_control writes its plan per quarter to wp_plan. Its planned
# electricity replaces the heat pump's share of the load estimate, so the battery plans around what the
# heat pump will actually do instead of its historical profile (the planner shifts heating in time).
WP_PLAN_IN_LOAD     = os.environ.get("WP_PLAN_IN_LOAD", "1") not in ("0", "false", "False", "")
WP_PLAN_MAX_AGE_MIN = 30     # wp_control rewrites it every 5 min; older = planner not running -> own estimate


def load_wp_plan(conn, now: datetime) -> dict:
    """Planned heat-pump electricity (kWh per quarter) from the newest wp_plan, {} when disabled,
    missing or older than WP_PLAN_MAX_AGE_MIN -- then the optimiser keeps its own estimate."""
    if not WP_PLAN_IN_LOAD:
        return {}
    try:
        with contextlib.closing(conn.cursor()) as cur:
            cur.execute("SELECT MAX(created_at) FROM wp_plan")
            made = cur.fetchone()[0]
            if made is None or (now - made).total_seconds() > WP_PLAN_MAX_AGE_MIN * 60:
                log.info("WP plan: geen vers plan (laatste=%s) — eigen WP-schatting", made)
                return {}
            cur.execute("SELECT slot_dt, elec_kwh FROM wp_plan WHERE slot_dt >= %s AND elec_kwh IS NOT NULL",
                        (now - timedelta(minutes=15),))
            plan = {r[0]: float(r[1]) for r in cur.fetchall()}
        log.info("WP plan: %s, %d kwartieren, %.1f kWh gepland", made, len(plan), sum(plan.values()))
        return plan
    except Exception as exc:
        log.warning("WP plan laden faalde: %s — eigen WP-schatting", exc)
        return {}


def apply_wp_plan(load_kwh: float, hp_reserved: float, plan_kwh: Optional[float]) -> tuple[float, float]:
    """PURE: swap the estimated heat-pump share of a quarter's load for the planned one.
    Returns (load, hp_reserved); unchanged without a plan for the quarter."""
    if plan_kwh is None:
        return load_kwh, hp_reserved
    return max(0.05 * SLOT_H, load_kwh - hp_reserved + plan_kwh), plan_kwh


def nowcast_blend_weight(lead_h: float) -> float:
    """Weight [0..1] of the nowcast in the PV blend at lead time `lead_h` (hours ahead): 1.0 up to
    PV_NOWCAST_BLEND_START_H, falling linearly to 0.0 at PV_NOWCAST_HORIZON_H, and 0.0 outside
    [0, horizon]. So no jump at the seam between nowcast and AROME."""
    if lead_h < 0.0 or lead_h > PV_NOWCAST_HORIZON_H:
        return 0.0
    if lead_h <= PV_NOWCAST_BLEND_START_H:
        return 1.0
    span = PV_NOWCAST_HORIZON_H - PV_NOWCAST_BLEND_START_H
    return max(0.0, (PV_NOWCAST_HORIZON_H - lead_h) / span) if span > 0 else 0.0


def nowcast_false_zero(nc, elev_deg: float) -> bool:
    """True when a nowcast value is a FALSE zero: ~0 while the sun is clearly up.

    The satellite nowcast has no data before daylight and then delivers whole runs at 0 (also for
    the daylight slots in their 4 h window). With the sun above the horizon even heavy overcast
    always gives something, so ~0 = missing data, not 'overcast' -> do not blend that slot, use
    AROME."""
    if nc is None:
        return False
    return nc <= PV_NOWCAST_FALSEZERO_KWH and elev_deg > PV_NOWCAST_FALSEZERO_ELEV


_pv_calib_cache = None
def _pv_calib_deg() -> dict:
    """Loads the per-degree clear-sky calibration (cached). {} when the file is missing/broken."""
    global _pv_calib_cache
    if _pv_calib_cache is None:
        try:
            _pv_calib_cache = json.loads(_PV_CALIB_PATH.read_text(encoding="utf-8"))
        except Exception as e:
            log.warning("PV-kalibratie laden faalde: %s — geen correctie", e)
            _pv_calib_cache = {"deg": {}, "meta": {"clamp": [1.0, 1.0]}}
    return _pv_calib_cache


def pv_clearsky_calib(dt_local: datetime) -> tuple[float, Optional[float]]:
    """(correction factor r, measured clear-sky PV kWh/slot) for slot dt_local, based on sun
    elevation + morning/afternoon from the clear-day calibration. r=1.0 / pcs=None when off or
    unknown."""
    if not PV_CLEARSKY_CALIB:
        return 1.0, None
    cal  = _pv_calib_deg()
    elev = _solar_elevation_deg(dt_local)
    if elev < 4.0:
        return 1.0, None
    noon    = _solar_noon(dt_local)
    t_h     = dt_local.hour + dt_local.minute / 60.0
    entry = cal.get("deg", {}).get(str(int(round(elev))))
    if not entry:
        return 1.0, None
    # Soft morning->afternoon blend over +-PCS_BLEND_H around solar noon (w=1 morning, 0 afternoon),
    # for BOTH r and pcs: a hard switch gives a jump at the seam -> a forecast peak at noon.
    w = max(0.0, min(1.0, (noon + PCS_BLEND_H - t_h) / (2 * PCS_BLEND_H)))
    # r (forecast-correctie): geblend i.p.v. harde keuze.
    r_m, r_a = entry.get("r_m"), entry.get("r_a")
    if r_m is None and r_a is None:
        r = 1.0
    else:
        r_m = r_m if r_m is not None else 1.0
        r_a = r_a if r_a is not None else 1.0
        lo, hi = cal.get("meta", {}).get("clamp", [0.5, 1.15])
        r = max(lo, min(hi, w * r_m + (1.0 - w) * r_a))
    # pcs (display-only reference line): the same blend, plus the season term.
    #
    # kWh/slot = pcs_x + pcs_x_b * solar declination. Elevation alone is not enough: at the same
    # elevation the sun is further south in August than in June, which falls in more favourably on
    # an east/west array (and the panels are cooler). Measured, that is 6.1% between July and
    # August. Without that term the line read too low and the actual yield rose above it on 11 and
    # 12 August 2026, which is impossible for a clear-sky ceiling. See pv_clearsky_build.py. An old
    # calibration without _b falls back to the flat value.
    decl_deg = 23.45 * math.sin(math.radians(
        360 / 365 * (dt_local.timetuple().tm_yday - 81)))

    def _pcs(key: str) -> Optional[float]:
        base = entry.get(key)
        if base is None:
            return None
        return base + (entry.get(key + "_b") or 0.0) * decl_deg

    pcs_m, pcs_a = _pcs("pcs_m"), _pcs("pcs_a")
    if pcs_m is None or pcs_a is None:
        pcs = pcs_a if pcs_m is None else pcs_m
    else:
        pcs = round(w * pcs_m + (1 - w) * pcs_a, 3)
    if pcs is not None:
        pcs = max(0.0, round(pcs, 3))
    return r, pcs


def pv_clearsky_split(dt_local: datetime) -> tuple[Optional[float], Optional[float]]:
    """(clear-sky east, clear-sky west) in kWh for this slot -- display ONLY.

    Deliberately a separate function next to pv_clearsky_calib rather than an extra return value of
    it: that function also delivers `r`, and `r` multiplies the forecast the LP works with. Keeping
    the split here means a bug in this code cannot touch the control.

    The two do not add up exactly to `pcs`: each roof side gets its own lift to the 90th percentile
    in the fit, and the sum of two upper bounds is higher than the upper bound of the sum. For a
    reference line that is the right side to err on.

    Returns (None, None) when the calibration does not have the split keys -- then it is an old file
    and the dashboard simply shows only the total line.
    """
    if not PV_CLEARSKY_CALIB:
        return None, None
    deg = _pv_calib_deg().get("deg", {})
    # None means "this calibration does not know the split" -- different from a night slot,
    # where the value is a real zero. Without that distinction the chart got gaps at night while
    # the total line simply runs along the bottom there.
    if not any("pcs_m_e" in v or "pcs_a_e" in v for v in deg.values()):
        return None, None
    elev = _solar_elevation_deg(dt_local)
    if elev < 4.0:
        return 0.0, 0.0
    entry = deg.get(str(int(round(elev))))
    if not entry:
        return 0.0, 0.0

    noon = _solar_noon(dt_local)
    t_h = dt_local.hour + dt_local.minute / 60.0
    w = max(0.0, min(1.0, (noon + PCS_BLEND_H - t_h) / (2 * PCS_BLEND_H)))
    decl_deg = 23.45 * math.sin(math.radians(
        360 / 365 * (dt_local.timetuple().tm_yday - 81)))

    def _half(suffix: str) -> Optional[float]:
        vals = []
        for key in (f"pcs_m{suffix}", f"pcs_a{suffix}"):
            base = entry.get(key)
            vals.append(None if base is None
                        else base + (entry.get(key + "_b") or 0.0) * decl_deg)
        pcs_m, pcs_a = vals
        if pcs_m is None and pcs_a is None:
            return None
        if pcs_m is None or pcs_a is None:
            blended = pcs_a if pcs_m is None else pcs_m
        else:
            blended = w * pcs_m + (1 - w) * pcs_a
        return max(0.0, round(blended, 3))

    e, w = _half("_e"), _half("_w")
    return (0.0 if e is None else e), (0.0 if w is None else w)


# ---------------------------------------------------------------------------
# 4.  DATABASE
# ---------------------------------------------------------------------------

def get_db():
    return mysql.connector.connect(**DB_CONFIG)


def read_current_state(conn) -> dict:
    cur = conn.cursor(dictionary=True)
    cur.execute("""
        SELECT ts, seplos_soc_pct,
               sph_bat_act_charge_discharge_power_w,
               sph_pv_power_tot_w, p1_power_import_w,
               p1_power_export_w, sparrow_input_power_w
        FROM energy
        WHERE seplos_soc_pct IS NOT NULL AND seplos_soc_pct > 5
        ORDER BY ts DESC LIMIT 1
    """)
    row = cur.fetchone()
    cur.close()
    if row:
        log.info("Latest telemetry: ts=%s  soc=%.1f%%  pv=%sW  import=%sW",
                 row.get("ts"), row.get("seplos_soc_pct") or 0,
                 row.get("sph_pv_power_tot_w"), row.get("p1_power_import_w"))
    return row or {}


def read_ev_soc_at(conn, when: datetime, lookback_h: int = 6) -> Optional[float]:
    """The car's charge as it stood at `when` — the newest reading at or before that moment.

    Only used by a replay, which has to start from the day it is reconstructing rather than
    from tonight. Looking backwards and not forwards is the point: the next reading already
    contains the charge the replay is supposed to plan, and feeding that in would hand the
    solver its own answer. Returns None when the car was not seen, which the LP reads as
    "no car" — honest, and the same thing a live run does with a failed BMW read.
    """
    cur = conn.cursor()
    cur.execute("""
        SELECT bmw_soc_pct FROM energy
        WHERE ts <= %s AND ts > %s AND bmw_soc_pct IS NOT NULL
        ORDER BY ts DESC LIMIT 1
    """, (when, when - timedelta(hours=lookback_h)))
    row = cur.fetchone()
    cur.close()
    return float(row[0]) if row and row[0] is not None else None


def read_avg_consumption(conn, hours: int = HISTORY_HOURS) -> float:
    skip  = _read_load_skip_days()
    now   = datetime.now()
    until = now - timedelta(days=skip)
    since = until - timedelta(hours=hours)
    cur = conn.cursor(dictionary=True)
    cur.execute("""
        SELECT AVG(p1_power_import_w) AS avg_import,
               AVG(p1_power_export_w) AS avg_export,
               AVG(sph_pv_power_tot_w) AS avg_pv,
               AVG(sph_bat_act_charge_discharge_power_w) AS avg_bat
        FROM energy WHERE ts >= %s AND ts < %s AND p1_power_import_w IS NOT NULL
    """, (since, until))
    row = cur.fetchone()
    cur.close()
    if not row or row["avg_import"] is None:
        log.info("Problem with avg_import from db -> Fall back used: %.0f", BASE_LOAD_FALLBACK_W)
        return BASE_LOAD_FALLBACK_W
    load = max((row["avg_import"] or 0) - (row["avg_export"] or 0) +
               (row["avg_pv"] or 0) - (row["avg_bat"] or 0),
               BASE_LOAD_FALLBACK_W)
    log.info("Estimated avg base load from DB: %.0f W (skip=%dd)", load, skip)
    return load


def ensure_simulation_table(conn):
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS cost_simulation (
            id                      BIGINT AUTO_INCREMENT PRIMARY KEY,
            created_at              DATETIME NOT NULL,
            horizon_hours           INT NOT NULL,
            a_cost_eur              FLOAT, a_import_kwh FLOAT, a_export_kwh FLOAT,
            b_cost_eur              FLOAT, b_import_kwh FLOAT, b_export_kwh FLOAT,
            c_cost_eur              FLOAT, c_import_kwh FLOAT, c_export_kwh FLOAT,
            d_cost_eur              FLOAT, d_import_kwh FLOAT, d_export_kwh FLOAT,
            saving_vs_baseline_eur  FLOAT,
            saving_dynamic_vs_fixed FLOAT,
            pv_total_kwh            FLOAT,
            INDEX (created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    conn.commit()
    cur.close()


def write_simulation_to_db(conn, sim: dict):
    ensure_simulation_table(conn)
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO cost_simulation
          (created_at, horizon_hours,
           a_cost_eur, a_import_kwh, a_export_kwh,
           b_cost_eur, b_import_kwh, b_export_kwh,
           c_cost_eur, c_import_kwh, c_export_kwh,
           d_cost_eur, d_import_kwh, d_export_kwh,
           saving_vs_baseline_eur, saving_dynamic_vs_fixed, pv_total_kwh)
        VALUES (%s,%s, %s,%s,%s, %s,%s,%s, %s,%s,%s, %s,%s,%s, %s,%s,%s)
    """, (
        datetime.now(), sim["horizon_hours"],
        sim["a_cost"], sim["a_import"], sim["a_export"],
        sim["b_cost"], sim["b_import"], sim["b_export"],
        sim["c_cost"], sim["c_import"], sim["c_export"],
        sim["d_cost"], sim["d_import"], sim["d_export"],
        sim["saving_vs_baseline"], sim["saving_dynamic_vs_fixed"], sim["pv_total"],
    ))
    conn.commit()
    cur.close()


def ensure_schedule_table(conn):
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS battery_schedule (
            id              BIGINT AUTO_INCREMENT PRIMARY KEY,
            created_at      DATETIME NOT NULL,
            slot_dt         DATETIME NOT NULL,
            action          VARCHAR(30) NOT NULL,
            charge_kw       FLOAT,
            price_eur_kwh   FLOAT,
            pv_kwh          FLOAT,
            load_kwh        FLOAT,
            soc_start_pct   FLOAT,
            soc_end_pct     FLOAT,
            grid_kwh        FLOAT,
            cost_eur        FLOAT,
            applied         TINYINT DEFAULT 0,
            rollback_conf   TEXT,
            forecast_temp_c FLOAT,
            ref_temp_c      FLOAT,
            INDEX (slot_dt),
            INDEX (created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    for col, typedef in [
        ("forecast_temp_c",  "FLOAT"),
        ("ref_temp_c",       "FLOAT"),
        ("ev_kwh",           "FLOAT"),
        ("pv_curtail_kwh",   "FLOAT"),
        ("solver_status",    "VARCHAR(20)"),
        ("bat_kwh",          "FLOAT"),
        ("cloud_cover_pct",  "FLOAT"),
        ("ghi_ratio",        "FLOAT"),
        ("gti_east_wm2",     "FLOAT"),
        ("gti_west_wm2",     "FLOAT"),
        ("pv_source",        "VARCHAR(20)"),
        ("hp_correction_kwh","FLOAT"),
        ("hp_reserved_kwh",  "FLOAT"),
        ("cooling_correction_kwh","FLOAT"),
        ("total_om_raw_kwh",  "FLOAT"),
        ("total_optimizer_kwh","FLOAT"),
        ("pv_clearsky_kwh",   "FLOAT"),
        ("pv_clearsky_east_kwh", "FLOAT"),
        ("pv_clearsky_west_kwh", "FLOAT"),
        ("ev_plug_control",  "TINYINT DEFAULT 0"),   # plug ownership, see set_ev_plug_control_flag
    ]:
        # IF NOT EXISTS: a no-op once the column is there. This used to be a bare ADD COLUMN
        # in try/except: pass, which failed on "duplicate column" for every column on every run
        # and would just as quietly have swallowed a real error.
        try:
            cur.execute(f"ALTER TABLE battery_schedule ADD COLUMN IF NOT EXISTS {col} {typedef}")
        except Exception as exc:
            # Logged, not raised: a missing display column must not stop the schedule write.
            log.warning("battery_schedule: adding column %s failed: %s", col, exc)
    conn.commit()
    cur.close()


def write_schedule_to_db(conn, schedule: list[HourSlot], solver_status: str = "OK"):
    ensure_schedule_table(conn)
    now = datetime.now().replace(microsecond=0)  # second precision: matches DATETIME col for created_at equality
    cur = conn.cursor()
    qtr_min = (now.minute // 15) * 15
    cur.execute("DELETE FROM battery_schedule WHERE applied=0 AND slot_dt >= %s",
                (now.replace(minute=qtr_min, second=0, microsecond=0),))
    for slot in schedule:
        cur.execute("""
            INSERT INTO battery_schedule
              (created_at, slot_dt, action, charge_kw, price_eur_kwh,
               pv_kwh, load_kwh, soc_start_pct, soc_end_pct,
               grid_kwh, cost_eur, applied, rollback_conf,
               forecast_temp_c, ref_temp_c, ev_kwh, pv_curtail_kwh,
               solver_status, bat_kwh, cloud_cover_pct, ghi_ratio,
               gti_east_wm2, gti_west_wm2, pv_source, hp_correction_kwh,
               cooling_correction_kwh, pv_clearsky_kwh,
               pv_clearsky_east_kwh, pv_clearsky_west_kwh, hp_reserved_kwh)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, (
            now, slot.dt, slot.action, slot.charge_kw,
            slot.import_price(), slot.pv_kwh, slot.load_kwh,
            slot.soc_start_pct, slot.soc_end_pct,
            slot.grid_kwh, slot.cost_eur, None,
            slot.forecast_temp_c, slot.ref_temp_c, slot.ev_kwh,
            slot.pv_curtail_kwh, solver_status, slot.bat_kwh,
            slot.cloud_cover_pct, slot.ghi_ratio,
            slot.gti_east_wm2, slot.gti_west_wm2,
            slot.pv_source or None, slot.hp_correction_kwh,
            slot.cooling_correction_kwh, slot.pv_clearsky_kwh,
            slot.pv_clearsky_east_kwh, slot.pv_clearsky_west_kwh, slot.hp_reserved_kwh,
        ))
    conn.commit()

    today = now.date()

    # Drop only STALE FORECAST from past slots (ev_kwh < 0 = display-only forecast). A forecast
    # written into a slot the car never plugged into, or yesterday's plan for this morning, would
    # otherwise linger. Real committed charges are stored POSITIVE and are kept — they are the
    # honest record of what the car actually drew (which the high measured Load/Grid reflect).
    cur.execute("UPDATE battery_schedule SET ev_kwh = 0 "
                "WHERE ev_kwh < 0 AND slot_dt < %s AND DATE(slot_dt) = %s",
                (now.replace(minute=qtr_min, second=0, microsecond=0), today.isoformat()))
    conn.commit()

    # Optimizer full-day total as known at THIS run: latest forecast per today
    # quarter-slot. Past slots persist from earlier runs, so the morning is
    # recovered from the DB even though this run's schedule is forward-only.
    cur.execute("""SELECT pv_kwh, slot_dt FROM battery_schedule
                   WHERE DATE(slot_dt)=%s
                   ORDER BY slot_dt ASC, created_at DESC""", (today.isoformat(),))
    seen, total_optimizer = set(), 0.0
    for pv_kwh, slot_dt in cur.fetchall():
        slot_q = slot_dt.hour * 4 + slot_dt.minute // 15
        if slot_q not in seen:
            seen.add(slot_q)
            total_optimizer += float(pv_kwh) if pv_kwh else 0.0

    # OM-raw full-day curve (per quarter) for today + tomorrow, fetched directly
    # from Open-Meteo so the morning is always included. Cached in pv_om_forecast
    # so the dashboard reads the OM-raw line from the DB (≤15 min old) — the exact
    # snapshot the optimizer worked with — instead of calling Open-Meteo itself.
    ensure_om_cache_table(conn)
    om_today     = om_raw_quarter_kwh(today)
    total_om_raw = sum(om_today)  # 0.0 if Open-Meteo was unreachable this run
    if om_today:
        write_om_forecast_cache(conn, today, om_today, now)
        tomorrow = today + timedelta(days=1)
        om_tomorrow = om_raw_quarter_kwh(tomorrow)
        if om_tomorrow:
            write_om_forecast_cache(conn, tomorrow, om_tomorrow, now)
    else:
        log.warning("OM-raw: Open-Meteo unreachable this run — keeping cached curve")

    # Solcast: SWITCHED OFF 2026-08-05 (worst source, +12%; not used). History stays in the DB.
    # update_solcast_cache(conn)

    # CAMS satellite-measured irradiance (analysis only, ~2 days latency; does not touch the optimizer)
    update_cams_cache(conn)

    # Tag this run's today-rows with both totals so the dashboard can plot the
    # forecast's evolution (one point per created_at).
    cur.execute("""UPDATE battery_schedule
                   SET total_optimizer_kwh=%s, total_om_raw_kwh=%s
                   WHERE DATE(slot_dt)=%s AND created_at=%s""",
                (total_optimizer, total_om_raw, today.isoformat(), now))
    conn.commit()
    cur.close()
    log.info("Wrote %d schedule slots to DB (%s  solver=%s) | Daily forecast: "
             "optimizer=%.2f kWh  OM-raw=%.2f kWh",
             len(schedule), WIP, solver_status, total_optimizer, total_om_raw)


def store_predicted_snapshot(conn, schedule: list[HourSlot], today: date, overwrite: bool = False):
    """Once-per-day 'expected grid euros' baseline for the honest predicted chart line.

    Stored on the first run of the day (schedule then spans the full day from 00:00) and never
    overwritten, so the dashboard's predicted line is a stable day-ahead grid-flow expectation
    instead of the per-slot frozen plans — which over-predict export because each rolling run
    re-solves from the actual SoC, diverging from the frozen single-solve plan. Pure grid cash
    flow; the battery is deliberately left out (we only show hard euros to/from the grid).
    """
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS predicted_grid_snapshot (
            snapshot_date DATE     NOT NULL,
            slot_dt       DATETIME NOT NULL,
            action        VARCHAR(32),
            pv_kwh        FLOAT,
            load_kwh      FLOAT,
            grid_kwh      FLOAT,
            cost_eur      FLOAT,
            created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (snapshot_date, slot_dt)
        )
    """)
    if overwrite:
        cur.execute("DELETE FROM predicted_grid_snapshot WHERE snapshot_date=%s", (today,))
    else:
        cur.execute("SELECT 1 FROM predicted_grid_snapshot WHERE snapshot_date=%s LIMIT 1", (today,))
        if cur.fetchone():
            cur.close()
            return   # already snapshotted today — keep the stable day-ahead expectation
    rows = [(today, s.dt, s.action, s.pv_kwh, s.load_kwh, s.grid_kwh, s.cost_eur)
            for s in schedule if s.dt.date() == today]
    if rows:
        cur.executemany("""INSERT INTO predicted_grid_snapshot
              (snapshot_date, slot_dt, action, pv_kwh, load_kwh, grid_kwh, cost_eur)
              VALUES (%s,%s,%s,%s,%s,%s,%s)""", rows)
        conn.commit()
        log.info("Predicted grid snapshot stored: %d slots for %s", len(rows), today)
    cur.close()


def store_rolling_predicted_snapshot(conn, today: date, initial_soc_pct: float,
                                     optimise_kwargs: dict, overwrite: bool = False):
    """Option (b): predicted snapshot from the ROLLING projection (mimics the 15-min loop), so the
    predicted line captures the rolling MPC execution that the single-solve day plan misses. ~96 LP
    solves -- once a day (or via --snapshot backfill). Hard grid euros only, battery left out.
    Silently falls back (no snapshot) on an error."""
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS predicted_grid_snapshot (
            snapshot_date DATE NOT NULL, slot_dt DATETIME NOT NULL, action VARCHAR(32),
            pv_kwh FLOAT, load_kwh FLOAT, grid_kwh FLOAT, cost_eur FLOAT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (snapshot_date, slot_dt))
    """)
    if not overwrite:
        cur.execute("SELECT 1 FROM predicted_grid_snapshot WHERE snapshot_date=%s LIMIT 1", (today,))
        if cur.fetchone():
            cur.close(); return   # already snapshotted today
    cur.close()
    try:
        results = rolling_replay(start_qtr=0, end_qtr=96, initial_soc_pct=initial_soc_pct,
                                 optimise_kwargs=optimise_kwargs)
    except Exception as exc:
        log.error("Rolling snapshot failed (%s) — no predicted snapshot stored", exc)
        return
    rows = [(today, dt, act, pv, load, grid, cost)
            for (dt, act, pv, load, grid, cost) in results if dt.date() == today]
    if not rows:
        return
    cur = conn.cursor()
    if overwrite:
        cur.execute("DELETE FROM predicted_grid_snapshot WHERE snapshot_date=%s", (today,))
    cur.executemany("""INSERT INTO predicted_grid_snapshot
          (snapshot_date, slot_dt, action, pv_kwh, load_kwh, grid_kwh, cost_eur)
          VALUES (%s,%s,%s,%s,%s,%s,%s)""", rows)
    conn.commit(); cur.close()
    log.info("Rolling predicted snapshot stored: %d slots for %s", len(rows), today)


def mark_slot_applied(conn, slot_dt: datetime):
    cur = conn.cursor()
    # Mark current slot (most recent schedule entry) and all missed past slots.
    cur.execute("""
        UPDATE battery_schedule SET applied=1
        WHERE slot_dt <= %s AND applied=0
    """, (slot_dt,))
    conn.commit()
    cur.close()


# ---------------------------------------------------------------------------
# 5.  LOAD PROFILE
# ---------------------------------------------------------------------------

_SPH5K_CONF = Path("/app/sph5k.conf")


def _read_load_skip_days() -> int:
    """Read load_skip_days from sph5k.conf (shared with read_growatt via Docker volume).
    Set to N after holidays to skip the absence period.
    Reset to 0 once ~4 normal days have been logged."""
    try:
        for line in _SPH5K_CONF.read_text(encoding="utf-8").splitlines():
            line = line.split("#")[0].strip()
            if "=" in line:
                k, v = line.split("=", 1)
                if k.strip().lower() == "load_skip_days":
                    return max(0, int(v.strip()))
    except Exception as exc:
        log.warning("sph5k.conf load_skip_days read failed: %s", exc)
    return 0


def weighted_hour_profile(by_day: dict, until_d: date) -> dict[tuple[bool, int], float]:
    """PURE: recency-weighted mean per (is_weekend, hour) in kWh/hour from {day: {hour: W}}.
    Recent days count more (half-life LOAD_RECENCY_HALFLIFE_D); weekdays and weekends apart.
    Shared by the house-load and heat-pump profiles so both are weighted identically."""
    profile: dict[tuple[bool, int], float] = {}
    for is_weekend in (False, True):
        days = [dd for dd in by_day if (dd.weekday() >= 5) == is_weekend]
        for h in range(24):
            num = den = 0.0
            for dd in days:
                if h in by_day[dd]:
                    age = (until_d - dd).days
                    w   = 0.5 ** (age / LOAD_RECENCY_HALFLIFE_D)
                    num += w * by_day[dd][h]
                    den += w
            if den > 0:
                profile[(is_weekend, h)] = (num / den) / 1000.0
    return profile


def build_hp_profile(conn) -> dict[tuple[bool, int], float]:
    """Heat-pump share of the load profile (kWh/hour per (is_weekend, hour)), from the measured
    WP input power over the same window and weighting as build_load_profile(). The WP is already
    inside the house-load profile; this only splits it out so the dashboard can show what is
    really reserved for it (profile + temperature correction) instead of the correction alone."""
    skip  = _read_load_skip_days()
    until = datetime.now() - timedelta(days=skip)
    since = until - timedelta(days=max(LOAD_LOOKBACK_DAYS, HISTORY_DAYS))
    cur = conn.cursor(dictionary=True)
    cur.execute("""
        SELECT DATE(ts) AS d, HOUR(ts) AS hr, AVG(sparrow_input_power_w) AS avg_w
        FROM energy WHERE ts >= %s AND ts < %s AND sparrow_input_power_w IS NOT NULL
        GROUP BY DATE(ts), HOUR(ts)
    """, (since, until))
    by_day: dict[date, dict[int, float]] = {}
    for r in cur.fetchall():
        d = r["d"].date() if isinstance(r["d"], datetime) else r["d"]
        by_day.setdefault(d, {})[int(r["hr"])] = max(r["avg_w"] or 0.0, 0.0)
    cur.close()
    by_day.pop(until.date(), None)                     # today is partial
    profile = weighted_hour_profile(by_day, until.date())
    log.info("HP profile: %d dagen, %.1f kWh/weekdag", len(by_day),
             sum(profile.get((False, h), 0.0) for h in range(24)))
    return profile


def hp_reserved_kwh(hp_profile_h: float, load_scale: float, hp_correction: float,
                    load_kwh: float) -> float:
    """PURE: kWh reserved for the heat pump in one quarter = its profile share, scaled like the
    total load (in-day factor, pessimism), plus the temperature correction; within [0, load]."""
    return min(load_kwh, max(0.0, hp_profile_h * load_scale * SLOT_H + hp_correction))


def build_load_profile(conn, base_load_w: float) -> dict[tuple[bool, int], float]:
    """Weekday/weekend-aware, recency-weighted hour-of-day load profile (kWh/hour).
    Returns a dict keyed (is_weekend, hour). NB: NO pessimism here -- that is applied to the final
    slot load in optimise(), so the in-day ratio stays clean.
      #5 day weighting : recent days weigh more (exp. decay), weekend and weekday separately.
      #2 outlier       : the day with the lowest total consumption is ignored.
    """
    skip  = _read_load_skip_days()
    now   = datetime.now()
    until = now - timedelta(days=skip)
    lookback = max(LOAD_LOOKBACK_DAYS, HISTORY_DAYS)
    since = until - timedelta(days=lookback)
    if skip:
        log.info("load_skip_days=%d: load history %s .. %s",
                 skip, since.strftime("%Y-%m-%d"), until.strftime("%Y-%m-%d"))

    cur = conn.cursor(dictionary=True)
    cur.execute("""
        SELECT DATE(ts) AS d, HOUR(ts) AS hr,
               AVG(p1_power_import_w + COALESCE(sph_pv_power_tot_w,0)
                   - p1_power_export_w
                   - COALESCE(sph_bat_act_charge_discharge_power_w,0)) AS avg_load_w
        FROM energy WHERE ts >= %s AND ts < %s AND p1_power_import_w IS NOT NULL
        GROUP BY DATE(ts), HOUR(ts)
    """, (since, until))
    by_day: dict[date, dict[int, float]] = {}
    for r in cur.fetchall():
        d = r["d"].date() if isinstance(r["d"], datetime) else r["d"]
        by_day.setdefault(d, {})[int(r["hr"])] = max(r["avg_load_w"] or 0.0, 50.0)
    cur.close()

    # Exclude today (partial; the in-day adjustment handles the rest of today separately)
    by_day.pop(until.date(), None)

    # #2 outlier: drop the day with the lowest total consumption (e.g. away from home)
    if LOAD_DROP_LOWEST_DAY and len(by_day) > 2:
        lowest = min(by_day, key=lambda dd: sum(by_day[dd].values()))
        by_day.pop(lowest, None)

    # #5 recency-weighted average per (weekend?, hour)
    profile = weighted_hour_profile(by_day, until.date())
    # fill missing keys with the base-load fallback
    for is_weekend in (False, True):
        for h in range(24):
            profile.setdefault((is_weekend, h), base_load_w / 1000.0)

    log.info("Load profile: %d dagen gebruikt (weekdag+weekend, recency-gewogen, lowest-day=%s)",
             len(by_day), "dropped" if LOAD_DROP_LOWEST_DAY else "kept")
    return profile


def compute_inday_load_factor(conn, profile: dict[tuple[bool, int], float], now: datetime) -> float:
    """#1 In-day adjustment: ratio of actual vs forecast consumption today so far, damped and
    clamped. Later scales only the remaining slots of TODAY."""
    if not INDAY_ADJUST:
        return 1.0
    elapsed_h = now.hour + now.minute / 60.0
    if elapsed_h < INDAY_MIN_ELAPSED_H:
        return 1.0
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    cur = conn.cursor(dictionary=True)
    cur.execute("""
        SELECT AVG(p1_power_import_w + COALESCE(sph_pv_power_tot_w,0)
                   - p1_power_export_w
                   - COALESCE(sph_bat_act_charge_discharge_power_w,0)) AS avg_w
        FROM energy WHERE ts >= %s AND ts < %s AND p1_power_import_w IS NOT NULL
    """, (midnight, now))
    row = cur.fetchone()
    cur.close()
    if not row or row["avg_w"] is None:
        return 1.0
    actual_w = max(row["avg_w"], 50.0)

    is_weekend = now.weekday() >= 5
    hours_done = list(range(now.hour + 1))   # hours 0..now (incl. the running hour)
    pred = [profile.get((is_weekend, h), profile.get((False, h), 0.0)) * 1000.0 for h in hours_done]
    pred_w = sum(pred) / len(pred) if pred else 0.0
    if pred_w <= 0:
        return 1.0

    raw    = actual_w / pred_w
    damped = 1.0 + INDAY_DAMPING * (raw - 1.0)
    factor = min(INDAY_FACTOR_MAX, max(INDAY_FACTOR_MIN, damped))
    log.info("In-day load adjust: werkelijk %.0f W vs voorspeld %.0f W -> ruw %.2f, factor %.2f",
             actual_w, pred_w, raw, factor)
    return factor


# ---------------------------------------------------------------------------
# 5a2.  COOLING (AIRCO) LOAD FORECAST — APPLIED, bounded
# ---------------------------------------------------------------------------
def _cooling_fit(act: dict, acc: dict, today):
    """Fit day load ~ EWMA degree hours on the last 14 historical days.

    Returns (intercept, slope) or None on an unusable fit: too few points, no spread in the degree
    hours, or a negative slope (physically nonsense -- more cooling would then mean less load).
    None => the caller falls back to factor 1.0 (temperature-blind). Pure arithmetic, no DB -- so it
    fits in a test without a database.
    """
    import statistics as _st
    fit_days = [d for d in sorted(act) if d < today and d in acc][-14:]
    if len(fit_days) < 4:
        return None
    X = [acc[d] for d in fit_days]
    Y = [act[d] for d in fit_days]
    n = len(X)
    mx, my, vx = _st.mean(X), _st.mean(Y), _st.pvariance(X)
    if vx <= 0:
        return None
    b = sum((x - mx) * (y - my) for x, y in zip(X, Y)) / n / vx
    if b < 0:
        return None
    return (my - b * mx, b)


def _cooling_factor(intercept, slope, acc_day, base_kwh):
    """Temperature-aware/temperature-blind scale, clamped to [MIN, MAX].

    base_kwh is the temperature-blind day forecast (sum of the profile). The clamp is the guard
    rail: without it the raw fit gave a factor of -0.08 on 16-06 (temperature-aware -1.1 kWh);
    clamped that becomes 0.7. Non-positive base => 1.0 (nothing to scale against).
    """
    if base_kwh <= 0:
        return 1.0
    raw = (intercept + slope * acc_day) / base_kwh
    return max(COOLING_FACTOR_MIN, min(COOLING_FACTOR_MAX, raw))


def compute_cooling_factors(conn, load_prof, now, radiation):
    """Bounded temperature-aware cooling correction. Returns {date: factor} for today and tomorrow.

    The factor scales the temperature-blind day profile to the CDH regression, clamped to
    [MIN, MAX]. Any degeneracy -> empty dict => factor 1.0 in the loop = exactly the current
    temperature-blind behaviour. Read only + fail safe: never throws through to the optimizer.
    """
    factors: dict = {}
    if not COOLING_APPLY:
        return factors
    try:
        th, alpha = COOLING_CDH_THRESHOLD_C, COOLING_EWMA_ALPHA
        today = now.date()
        tomorrow = today + timedelta(days=1)
        since = now - timedelta(days=35)

        cur = conn.cursor(dictionary=True)
        cur.execute(
            "SELECT DATE(slot_dt) d, AVG(GREATEST(forecast_temp_c-%s,0))*24 cdh, COUNT(*) n "
            "FROM battery_schedule WHERE slot_dt >= %s GROUP BY DATE(slot_dt)", (th, since))
        cdh = {r["d"]: float(r["cdh"]) for r in cur.fetchall()
               if r["n"] and r["n"] >= 48 and r["cdh"] is not None}
        cur.execute(
            "SELECT DATE(ts) d, AVG(p1_power_import_w+COALESCE(sph_pv_power_tot_w,0)"
            "-p1_power_export_w-COALESCE(sph_bat_act_charge_discharge_power_w,0))*24/1000 kwh, COUNT(*) n "
            "FROM energy WHERE ts >= %s AND p1_power_import_w IS NOT NULL GROUP BY DATE(ts)", (since,))
        act = {r["d"]: float(r["kwh"]) for r in cur.fetchall()
               if r["n"] and r["n"] > 250 and r["kwh"] is not None}
        cur.close()

        acc, prev = {}, None                       # EWMA thermal mass accumulator (history)
        for d in sorted(cdh):
            acc[d] = cdh[d] if prev is None else cdh[d] + (alpha ** (d - prev).days) * acc[prev]
            prev = d

        fit = _cooling_fit(act, acc, today)
        if fit is None:
            log.info("COOLING: onbruikbare fit -> factor 1.0 (temp-blind)")
            return factors
        intercept, slope = fit

        # expected degree hours for today and tomorrow from the temperature forecast (radiation)
        fc_sum: dict = {today: 0.0, tomorrow: 0.0}
        fc_cnt: dict = {today: 0, tomorrow: 0}
        for iso, entry in radiation.items():
            try:
                dd = datetime.strptime(iso[:13], "%Y-%m-%dT%H").date()
            except (ValueError, TypeError):
                continue
            if dd in fc_sum:
                fc_sum[dd] += max(0.0, float(entry.get("temp_c", 0.0)) - th)
                fc_cnt[dd] += 1

        last_hist = max(acc) if acc else None
        acc_prev = acc[last_hist] if last_hist else 0.0
        prev_day = last_hist or (today - timedelta(days=1))
        for dd in (today, tomorrow):
            if not fc_cnt[dd]:
                continue
            cdh_dd = fc_sum[dd] / fc_cnt[dd] * 24
            gap = max(1, (dd - prev_day).days)
            acc_dd = cdh_dd + (alpha ** gap) * acc_prev
            is_we = dd.weekday() >= 5
            base_kwh = sum(load_prof.get((is_we, h), load_prof.get((False, h), 0.0))
                           for h in range(24))
            factors[dd] = _cooling_factor(intercept, slope, acc_dd, base_kwh)
            acc_prev, prev_day = acc_dd, dd

        log.info("COOLING toegepast: factor vandaag=%.2f morgen=%.2f  (b=%.2f, clamp %.1f-%.1f)",
                 factors.get(today, 1.0), factors.get(tomorrow, 1.0),
                 slope, COOLING_FACTOR_MIN, COOLING_FACTOR_MAX)
        return factors
    except Exception as e:
        log.warning("COOLING factor-berekening faalde (genegeerd, factor 1.0): %s", e)
        return {}


# ---------------------------------------------------------------------------
# 5b.  HEAT PUMP LOAD CORRECTION
# ---------------------------------------------------------------------------

def predict_hp_correction_kwh(forecast_temp_c: float, ref_temp_c: float, hour: int) -> float:
    if hour not in HP_ACTIVE_HOURS:
        return 0.0
    setpoint = HP_SETPOINT_RAMP.get(hour, HP_SETPOINT_DAY_C)   # scheduled setpoint at this hour
    def _cop(t: float) -> float:
        return max(HP_COP_MIN, HP_COP_A + HP_COP_B * t)
    def _hp_kwh(t: float) -> float:
        thermal_kw = HP_UA_W_PER_K * max(0.0, setpoint - t) / 1000.0
        return thermal_kw / _cop(t)
    return _hp_kwh(forecast_temp_c) - _hp_kwh(ref_temp_c)


# ---------------------------------------------------------------------------
# 5c.  EV CHARGE SCHEDULE
# ---------------------------------------------------------------------------

def ev_charge_window(start_qtr_idx: int, prices: dict[int, float],
                     ev_soc: Optional[float], current_hour: int,
                     n_slots: Optional[int] = None) -> list[int]:
    """Absolute quarter-indices of the cheapest run that charges the EV from ev_soc to target
    before the BMW_READY_BY_HOUR deadline. Empty when no charge is needed.

    Shared by compute_ev_load_schedule() (to place the LP load) and run_ev_charging() (to gate
    when a probe may start), so the plan and the plug always agree on when charging happens.
    EV_CHARGE_CONTIGUOUS picks the shape: the unbroken run the plug actually does, or the
    cheapest quarters wherever they fall. n_slots (optional) bounds the horizon.
    """
    if ev_soc is None or ev_soc >= BMW_TARGET_SOC_PCT:
        return []

    energy_needed = (BMW_TARGET_SOC_PCT - ev_soc) / 100.0 * BMW_BATTERY_KWH
    if energy_needed < 0.1:
        return []

    qtrs_needed  = math.ceil(energy_needed / (BMW_CHARGE_POWER_KW * SLOT_H))
    deadline_qtr = ((BMW_READY_BY_HOUR if current_hour < BMW_READY_BY_HOUR
                     else BMW_READY_BY_HOUR + 24) * 4)

    candidates = []
    _t = tariff_for(date.today())
    i  = 0
    while start_qtr_idx + i < deadline_qtr and (n_slots is None or i < n_slots):
        abs_qtr = start_qtr_idx + i
        p       = prices.get(abs_qtr, 0.25)
        allin   = p + _t.energiebelasting_kwh + _t.inkoop_kwh
        candidates.append((allin, i))
        i += 1
    if not candidates:
        return []

    if EV_CHARGE_CONTIGUOUS:
        # Slide a window of the length the car needs over the slots left before the deadline
        # and keep the cheapest position. Short of a full window there is no choice left --
        # take everything that remains (the last-chance branch when the deadline is close).
        window   = min(qtrs_needed, len(candidates))
        best_at  = 0
        best_sum = float("inf")
        for start in range(len(candidates) - window + 1):
            total = sum(price for price, _ in candidates[start:start + window])
            if total < best_sum:
                best_sum, best_at = total, start
        chosen = {idx for _, idx in candidates[best_at:best_at + window]}
    else:
        candidates.sort(key=lambda x: x[0])
        chosen = {idx for _, idx in candidates[:qtrs_needed]}

    return sorted(start_qtr_idx + idx for idx in chosen)


def compute_ev_load_schedule(start_qtr_idx: int, n_slots: int,
                              prices: dict[int, float],
                              ev_soc: Optional[float],
                              current_hour: int,
                              charging_now: bool = False) -> list[float]:
    """Return per-quarter-slot EV charging energy (kWh/slot = kW × SLOT_H) before the
    BMW_READY_BY_HOUR deadline, placed on the same slots as ev_charge_window().

    charging_now: the car is drawing power right now (a committed session, also one started by
    hand). The plug then holds until the car is full, so the load is one unbroken run from the
    current slot -- not the cheapest window, which booked an 18:00 hand-started charge at 02:30
    and left the evening plan blind to 2.3 kW the house battery was really feeding (2026-11-22).
    """
    if ev_soc is None or ev_soc >= BMW_TARGET_SOC_PCT:
        return [0.0] * n_slots

    energy_needed = (BMW_TARGET_SOC_PCT - ev_soc) / 100.0 * BMW_BATTERY_KWH
    if energy_needed < 0.1:
        return [0.0] * n_slots

    qtrs_needed = math.ceil(energy_needed / (BMW_CHARGE_POWER_KW * SLOT_H))
    if charging_now:
        chosen_abs = list(range(start_qtr_idx, start_qtr_idx + min(qtrs_needed, n_slots)))
    else:
        chosen_abs = ev_charge_window(start_qtr_idx, prices, ev_soc, current_hour, n_slots)
    chosen      = {a - start_qtr_idx for a in chosen_abs}

    ev_kwh   = BMW_CHARGE_POWER_KW * SLOT_H  # kWh per active quarter slot
    schedule = [ev_kwh if i in chosen else 0.0 for i in range(n_slots)]
    log.info("EV schedule: need=%.2f kWh  qtrs=%d  shape=%s  slots=%s",
             energy_needed, qtrs_needed,
             "charging-now" if charging_now else ("contiguous" if EV_CHARGE_CONTIGUOUS else "cheapest"),
             chosen_abs)
    return schedule


# ---------------------------------------------------------------------------
# 5d.  PV-AWARE HELPERS
# ---------------------------------------------------------------------------

def find_discharge_target_slot(slots: list[HourSlot],
                                ev_load: list[float],
                                charge_price: float) -> Optional[int]:
    breakeven = charge_price * BAT_ROUNDTRIP_EFF
    for t, slot in enumerate(slots):
        net_pv = slot.pv_kwh - slot.load_kwh - ev_load[t]
        if net_pv >= PV_SURPLUS_THRESHOLD_KWH:
            log.info("Discharge target: slot t=%d  %s  reason=PV_SURPLUS  net_pv=%.2f kWh",
                     t, slot.dt.strftime("%d %H:00"), net_pv)
            return t
        if slot.import_price() < breakeven:
            log.info("Discharge target: slot t=%d  %s  reason=CHEAP_GRID  "
                     "price=%.4f < breakeven=%.4f",
                     t, slot.dt.strftime("%d %H:00"), slot.import_price(), breakeven)
            return t
    return None




def compute_load_until_pv_surplus(slots: list[HourSlot],
                                   ev_load: list[float],
                                   from_t: int) -> float:
    """Return total kWh the battery must deliver in LOAD_FIRST mode from slot from_t
    until the next slot where PV surplus >= PV_SURPLUS_THRESHOLD_KWH.

    Divide by BAT_DISCHARGE_EFF to get the required SoC reserve in kWh.
    When from_t is already inside a PV surplus window, returns 0.0 immediately
    (no bridging needed — PV already covers load).
    """
    total = 0.0
    for t in range(from_t, len(slots)):
        net_pv = slots[t].pv_kwh - slots[t].load_kwh - ev_load[t]
        if net_pv >= PV_SURPLUS_THRESHOLD_KWH:
            break
        total += max(0.0, slots[t].load_kwh + ev_load[t] - slots[t].pv_kwh)
    return total


def compute_soc_floor_schedule(slots: list[HourSlot], ev_load: list[float]) -> list[float]:
    """Return per-slot SoC floor (kWh) for soc_lb[0..n].

    For each SoC checkpoint t the floor is:
        BAT_MIN_KWH + SPH_STANDBY_KW × min(hours_until_next_PV_surplus(t), SPH_STANDBY_MAX_H)

    A slot at 23:00 (8.5 h to sunrise) therefore keeps ~3.7% more headroom than one
    at 05:30 (2 h to PV).  Because the value changes by at most SLOT_H × SPH_STANDBY_KW
    ≈ 0.018 kWh (0.11%) per slot the LP stays feasible — no large jumps.

    Implementation: O(n) backward scan to propagate the nearest PV surplus slot.
    """
    n = len(slots)
    hours_to_pv: list[float] = [SPH_STANDBY_MAX_H] * (n + 1)

    next_pv_t: Optional[int] = None
    for t in range(n - 1, -1, -1):
        net_pv = slots[t].pv_kwh - slots[t].load_kwh - ev_load[t]
        if net_pv >= PV_SURPLUS_THRESHOLD_KWH:
            next_pv_t = t
        hours_to_pv[t] = (
            min((next_pv_t - t) * SLOT_H, SPH_STANDBY_MAX_H)
            if next_pv_t is not None else SPH_STANDBY_MAX_H
        )

    # soc[n] sits beyond the last slot — inherit the last slot's distance
    hours_to_pv[n] = hours_to_pv[n - 1] if n > 0 else SPH_STANDBY_MAX_H

    return [BAT_MIN_KWH + SPH_STANDBY_KW * h for h in hours_to_pv]


def terminal_soc_value(slots: list[HourSlot], ev_load: list[float]) -> float:
    """€/kWh at the cells of the energy left in the battery after the last slot.

    0.0 when disabled or when the horizon has no deficit slot to judge it by.
    """
    if not TERMINAL_SOC_VALUE_ENABLED:
        return 0.0
    deficit_prices = [
        s.import_price() for t, s in enumerate(slots)
        if s.pv_kwh - s.load_kwh - ev_load[t] < 0
    ]
    if not deficit_prices:
        return 0.0
    p = float(np.percentile(deficit_prices, TERMINAL_SOC_VALUE_PERCENTILE))
    return max(0.0, p * BAT_DISCHARGE_EFF - BAT_WEAR_EUR_KWH)


def compute_max_worthwhile_charge_price(slots: list[HourSlot],
                                         ev_load: list[float],
                                         from_t: int,
                                         terminal_value: float = 0.0) -> float:
    # A kWh bought from the grid lands as BAT_CHARGE_EFF kWh at the cells, which the
    # terminal value prices; it is a floor for slots near the end of the horizon.
    terminal_price = (terminal_value * BAT_CHARGE_EFF - CHARGE_GRID_MIN_MARGIN_EUR_KWH
                      if terminal_value > 0 else 0.0)
    future_import_prices = [
        slots[t].import_price()
        for t in range(from_t + 1, len(slots))
        if slots[t].pv_kwh - slots[t].load_kwh - ev_load[t] < 0
    ]
    if not future_import_prices:
        return max(terminal_price, 0.0)
    return max(max(future_import_prices) * BAT_ROUNDTRIP_EFF - CHARGE_GRID_MIN_MARGIN_EUR_KWH,
               terminal_price)


# ---------------------------------------------------------------------------
# 6.  LP OPTIMISER
# ---------------------------------------------------------------------------

def optimise(  # noqa: C901
    start_qtr_idx: int,
    prices: dict[int, float],
    radiation: dict[str, dict],
    load_profile: dict[tuple[bool, int], float],
    initial_soc_pct: float,
    today: date,
    mode: str = "DYNAMIC_PRICE",
    ev_soc: Optional[float] = None,
    ref_temp_by_hour: Optional[dict[int, float]] = None,
    inday_load_factor: float = 1.0,
    cooling_factors: Optional[dict] = None,
    replay_date: Optional[date] = None,
    replay_forecast: str = "schedule",
    nowcast_pv: Optional[dict] = None,
    hp_profile: Optional[dict] = None,
    wp_plan: Optional[dict] = None,
    ev_charging_now: bool = False,
) -> tuple[list[HourSlot], str]:
    if ref_temp_by_hour is None:
        ref_temp_by_hour = {}
    if hp_profile is None:
        hp_profile = {}
    if cooling_factors is None:
        cooling_factors = {}
    if nowcast_pv is None:
        nowcast_pv = {}
    if wp_plan is None:
        wp_plan = {}

    dbg(2, DEBUG_OPT, "OPT",
        f"LP Optimiser  start_qtr_idx={start_qtr_idx}  "
        f"initial_soc={initial_soc_pct:.1f}%  mode={mode}  today={today}  "
        f"pv_curtail={'enabled' if PV_CURTAIL_ENABLED else 'disabled'}")

    tomorrow     = today + timedelta(days=1)
    current_hour = (start_qtr_idx % 96) // 4

    # Day MAX forecast temperature per horizon day: decides the season mode (heating vs cooling).
    # If a day is missing from the forecast, 99 C -> cooling mode (heat pump off): the safe default
    # is 'no phantom heating', exactly the bug this gate removes.
    day_max_temp: dict = {}
    for _iso, _entry in radiation.items():
        try:
            _dd = datetime.strptime(_iso[:13], "%Y-%m-%dT%H").date()
        except (ValueError, TypeError):
            continue
        _t = float(_entry.get("temp_c", -99.0))
        if _dd not in day_max_temp or _t > day_max_temp[_dd]:
            day_max_temp[_dd] = _t

    slots: list[HourSlot] = []
    for idx in range(start_qtr_idx, 192):
        d           = today if idx < 96 else tomorrow
        slot_in_day = idx % 96
        hour        = slot_in_day // 4
        qtr         = slot_in_day % 4
        dt          = datetime(d.year, d.month, d.day, hour, qtr * 15)

        raw_price = prices.get(idx)
        if raw_price is None:
            prev_p = prices.get(idx - 1)
            next_p = prices.get(idx + 1)
            if prev_p is not None and next_p is not None:
                raw_price = (prev_p + next_p) / 2.0
            else:
                raw_price = prices.get(idx - 96) or float(np.median(list(prices.values()) or [0.15]))

        iso_key       = dt.strftime("%Y-%m-%dT%H:00")
        rad_entry     = radiation.get(iso_key, {})
        forecast_temp = rad_entry.get("temp_c", 10.0)
        ref_temp      = ref_temp_by_hour.get(hour, 10.0)

        # PV per quarter slot: linear interpolation between hour midpoints
        pv            = estimate_pv_kwh_per_quarter(radiation, dt, qtr)

        # In-day nowcast overlay: replace the AROME PV with the fresh KNMI nowcast for the first
        # 0-4 h (where the nowcast is ~99.8% vs AROME ~94%), fading smoothly into AROME at the
        # seam. Falls back to AROME when the slot is missing from the nowcast.
        pv_src_override = None
        if nowcast_pv:
            nc = nowcast_pv.get(dt)
            # False zero: ~0 nowcast while the sun is up = missing satellite data (early morning,
            # before the first daylight run) -> ignore that slot and use AROME instead of zeroing
            # the morning.
            if nc is not None and nowcast_false_zero(nc, _solar_elevation_deg(dt)):
                nc = None
            if nc is not None:
                w = nowcast_blend_weight((idx - start_qtr_idx) * SLOT_H)
                if w > 0.0:
                    pv = w * nc + (1.0 - w) * pv
                    pv_src_override = "KNMI_NOWCAST" if w >= 0.999 else "NOWCAST_BLEND"

        # Clear-sky calibration: correct the AROME PV for the installation geometry (per sun
        # elevation). Only where the nowcast does NOT already overwrite (0-4 h = nowcast truth).
        # pv_clearsky = the reference.
        calib_r, pv_clearsky = pv_clearsky_calib(dt)
        pcs_east, pcs_west = pv_clearsky_split(dt)
        pv, pv_src_override = apply_pv_calibration(pv, calib_r, pv_src_override, _SHADE_MASK is not None)

        # #5 weekday/weekend-aware profile; #2 pessimism; #1 in-day factor (today only)
        db_load_h     = load_profile.get((d.weekday() >= 5, hour),
                                         load_profile.get((False, hour), BASE_LOAD_FALLBACK_W / 1000))
        load_scale    = inday_load_factor if d == today else 1.0
        db_load_h    *= load_scale
        # Season gate: heating day (day max <= 16 C) => heat pump on, air conditioning off; otherwise
        # the reverse. So the two models complement each other instead of double counting in the
        # shoulder season.
        heating_mode  = day_max_temp.get(d, 99.0) <= HEATING_MAX_TEMP_C
        # Temperature-blind base before the cooling factor, so the air conditioning share is the difference.
        cool_base_h   = db_load_h * LOAD_PESSIMISM
        cool_factor   = 1.0 if heating_mode else cooling_factors.get(d, 1.0)
        db_load_h    *= cool_factor                   # bounded temperature-aware scale (air conditioning)
        db_load_h    *= LOAD_PESSIMISM
        cooling_corr  = (db_load_h - cool_base_h) * SLOT_H
        hp_corr_h     = predict_hp_correction_kwh(forecast_temp, ref_temp, hour) if heating_mode else 0.0
        load          = max(0.05 * SLOT_H, (db_load_h + hp_corr_h) * SLOT_H)
        hp_correction = hp_corr_h * SLOT_H
        hp_reserved   = hp_reserved_kwh(hp_profile.get((d.weekday() >= 5, hour), 0.0),
                                        load_scale * cool_factor * LOAD_PESSIMISM,
                                        hp_correction, load)
        load, hp_reserved = apply_wp_plan(load, hp_reserved, wp_plan.get(dt))

        cc, ghi_r = get_slot_weather_attrs(radiation, dt)
        gti_e, gti_w, pv_src = get_pv_forecast_details(radiation, dt)
        if pv_src_override:
            pv_src = pv_src_override
        slot = HourSlot(dt=dt, price_eur_kwh=raw_price, pv_kwh=pv, load_kwh=load,
                        forecast_temp_c=forecast_temp, ref_temp_c=ref_temp,
                        cloud_cover_pct=cc, ghi_ratio=ghi_r,
                        gti_east_wm2=gti_e, gti_west_wm2=gti_w,
                        pv_source=pv_src, hp_correction_kwh=hp_correction,
                        hp_reserved_kwh=hp_reserved,
                        cooling_correction_kwh=cooling_corr,
                        pv_clearsky_kwh=(pv_clearsky or 0.0),
                        pv_clearsky_east_kwh=pcs_east,
                        pv_clearsky_west_kwh=pcs_west)
        slots.append(slot)
        dbg(3, DEBUG_OPT, "OPT",
            f"  Slot idx={idx:03d}  {dt.strftime('%d %H:%M')}  "
            f"price={raw_price:.4f}  allin={slot.import_price():.4f}  pv={pv:.3f}  load={load:.3f}  "
            f"hp_corr={hp_correction:+.4f}  T_fc={forecast_temp:.1f}C")

    if replay_date is not None:
        # Historical dry-run: replace the forecast-built pv/load/spot with the values actually
        # stored for those days (electricity_prices = spot). Lets us re-solve a past day's
        # exact inputs to test optimizer changes.
        #
        # Which forecast counts as "the" one depends on the question being asked, so
        # replay_forecast picks the table:
        #
        #   schedule  battery_schedule, rewritten every quarter, so each slot holds the
        #             forecast as it stood at that slot's own time. This is what the
        #             controller genuinely knew, and the right input for judging a control
        #             change.
        #   snapshot  predicted_grid_snapshot, written once at midnight, so the whole day
        #             carries the day-ahead forecast. The right input for rebuilding the
        #             dashboard's predicted line, which exists to show the forecast error:
        #             feeding it the in-day corrections would erase the very gap it measures.
        #             On 2026-07-23 the two disagree by 23% on load (15.8 vs 19.4 kWh).
        #
        # The horizon runs two days and a snapshot covers one, so day two comes from the next
        # day's snapshot -- made twelve hours later than the day being replayed, which is a
        # small look-ahead. It only tilts the value of the terminal SoC, and the alternative
        # (today's live weather for a day months past) is far worse.
        _src   = "predicted_grid_snapshot" if replay_forecast == "snapshot" else "battery_schedule"
        _dtcol = "slot_dt"
        _rdb = get_db(); _rc = _rdb.cursor()
        _rc.execute("SELECT ts, markttarief_kwh FROM electricity_prices WHERE ts>=%s AND ts<%s",
                    (str(today), str(today + timedelta(days=2))))
        _spot = {(t.date(), t.strftime('%H:%M')): float(v) for t, v in _rc.fetchall() if v is not None}
        _rc.execute(f"SELECT {_dtcol}, pv_kwh, load_kwh FROM {_src} WHERE {_dtcol}>=%s AND {_dtcol}<%s",
                    (str(today), str(today + timedelta(days=2))))
        _pl = {(d.date(), d.strftime('%H:%M')): (float(pv or 0), float(ld or 0)) for d, pv, ld in _rc.fetchall()}
        _rdb.close(); _nov = 0
        for _s in slots:
            _key = (_s.dt.date(), _s.dt.strftime('%H:%M'))
            if _key in _spot: _s.price_eur_kwh = _spot[_key]
            if _key in _pl:  _s.pv_kwh, _s.load_kwh = _pl[_key]; _nov += 1
        log.info("REPLAY %s: %d slots from stored spot + pv/load out of %s", replay_date, _nov, _src)
        if _nov == 0:
            # Silence here would leave the slots on live weather for a day long past, and the
            # run would look perfectly healthy while reconstructing the wrong day entirely.
            log.error("REPLAY %s: %s holds nothing for this day — refusing to replay it",
                      replay_date, _src)
            return [], "REPLAY_NO_DATA"
    if not slots:
        log.error("No slots built – empty schedule")
        return [], "MILP_FAILED"

    n = len(slots)
    log.info("LP: building problem  n=%d quarter slots  mode=%s  pv_curtail=%s", n, mode,
             "enabled" if PV_CURTAIL_ENABLED else "disabled")

    ev_load = compute_ev_load_schedule(start_qtr_idx, n, prices, ev_soc, current_hour,
                                       charging_now=ev_charging_now)
    # pv_surplus[t] in kW: max PV available for charging in slot t
    pv_surplus = [max(0.0, (slot.pv_kwh - slot.load_kwh - ev_load[t]) / SLOT_H)
                  for t, slot in enumerate(slots)]

    initial_soc_kwh_raw  = min(initial_soc_pct / 100.0 * BAT_CAPACITY_KWH, BAT_MAX_KWH)
    if initial_soc_kwh_raw < BAT_MIN_KWH:
        log.warning("SoC %.1f%% (%.2f kWh) is below absolute LP floor %.1f%% (%.2f kWh) — "
                    "clamping to floor for LP (BMS should have blocked discharge at this level)",
                    initial_soc_pct, initial_soc_kwh_raw,
                    BAT_MIN_SOC_PCT, BAT_MIN_KWH)
    initial_soc_kwh      = max(initial_soc_kwh_raw, BAT_MIN_KWH)
    current_charge_price = slots[0].import_price()
    discharge_target_t   = find_discharge_target_slot(slots, ev_load, current_charge_price)
    terminal_value       = terminal_soc_value(slots, ev_load)
    max_charge_price     = [compute_max_worthwhile_charge_price(slots, ev_load, t, terminal_value)
                            for t in range(n)]

    log.info("LP: discharge_target_t=%s  max_charge_price[0]=%.4f  terminal_soc_value=%.4f",
             discharge_target_t,
             max_charge_price[0] if max_charge_price else 0.0,
             terminal_value)

    # Variable layout (8n+1 total — passive_charge removed):
    #   [0..n-1]        charge_on      binary: 1=BATTERY_FIRST, 0=LOAD_FIRST
    #   [n..2n-1]       charge_kw      kW charged into battery
    #   [2n..3n-1]      bat_discharge  kW discharged from battery
    #   [3n..4n-1]      grid_import    kWh
    #   [4n..5n-1]      grid_export    kWh
    #   [5n..6n]        soc            kWh  (n+1 values, soc[0] = initial)
    #   [6n+1..7n]      pv_curtail     kWh curtailed PV
    #   [7n+1..8n]      bat_standby    binary (LP_STANDBY_ENABLED only)
    co_base  = 0
    ck_base  = n
    bd_base  = 2 * n
    gi_base  = 3 * n
    ge_base  = 4 * n
    soc_base = 5 * n
    ct_base  = 6 * n + 1
    sb_base  = 7 * n + 1
    total_vars = 8 * n + 1

    # Objective coefficients.
    # Grid import is priced at (import_price + CHARGE_GRID_MIN_MARGIN_EUR_KWH): the LP
    # only uses grid when the net benefit (future discharge revenue minus import cost)
    # exceeds the 2 ct/kWh minimum margin. This suppresses marginal daytime grid-supplement
    # charging where the only gain is slightly earlier PV export at the same low price.
    c_obj = np.zeros(total_vars)
    for t, slot in enumerate(slots):
        c_obj[gi_base + t] =  slot.import_price() + CHARGE_GRID_MIN_MARGIN_EUR_KWH
        c_obj[ge_base + t] = -slot.export_price()
        # Cell wear on the discharge leg. Replaces the 1e-4 tie-breaker that used to sit here:
        # same purpose (stop degenerate pointless discharge) but a price instead of a nudge, and
        # ~370x larger. Two unit traps: bd is kW so it needs SLOT_H, and the SoC update spends
        # bd*SLOT_H/BAT_DISCHARGE_EFF at the cells, which is what the cycle spec counts.
        # Discharge only, because the >=8000-cycle spec counts DISCHARGE cycles: charging both
        # legs would bill the same cycle twice. See common/battery_constants.py for the sums.
        c_obj[bd_base + t] += BAT_WEAR_EUR_KWH * SLOT_H / BAT_DISCHARGE_EFF
        net_demand_t = slot.load_kwh + ev_load[t] - slot.pv_kwh
        if net_demand_t >= 0:
            c_obj[co_base + t] += LP_CHARGE_INCENTIVE  # deficit/night: discourage spurious BATTERY_FIRST
        if max_charge_price[t] > 0 and slot.import_price() > max_charge_price[t]:
            c_obj[ck_base + t] += slot.import_price() - max_charge_price[t]
        if discharge_target_t is not None and t == discharge_target_t:
            c_obj[soc_base + t] += PV_ROOM_PENALTY_EUR_KWH / BAT_CAPACITY_KWH
        c_obj[ct_base + t] = 1e-6  # tiny curtailment penalty
        if LP_STANDBY_ENABLED and pv_surplus[t] == 0:
            # Prefer STANDBY over phantom LOAD_FIRST at night: both cost the same (grid covers
            # load), but STANDBY correctly models battery-at-rest while LOAD_FIRST physically
            # drains the battery. Tiny reward ensures LP always picks STANDBY when indifferent.
            c_obj[sb_base + t] -= 1e-4
    # Reward for the energy left at the end (soc[n] is in kWh at the cells). Constant offsets
    # do not matter to the LP, so rewarding the whole of soc[n] is the same as rewarding only
    # what lies above the floor.
    c_obj[soc_base + n] -= terminal_value

    # Equality constraints: energy balance + SoC update + initial SoC (2n+1 rows).
    # Energy balance per slot (kWh):
    #   -charge_kw*SLOT_H + bat_discharge*SLOT_H + grid_import - grid_export - pv_curtail = net_demand
    # SoC update (kWh):
    #   soc[t+1] - soc[t] = charge_kw*SLOT_H*eff - bat_discharge*SLOT_H/eff
    A_eq = np.zeros((2 * n + 1, total_vars))
    b_eq = np.zeros(2 * n + 1)
    for t, slot in enumerate(slots):
        net_demand = slot.load_kwh + ev_load[t] - slot.pv_kwh
        A_eq[t,     ck_base  + t    ] = -SLOT_H
        A_eq[t,     bd_base  + t    ] =  SLOT_H
        A_eq[t,     gi_base  + t    ] =  1.0
        A_eq[t,     ge_base  + t    ] = -1.0
        A_eq[t,     ct_base  + t    ] = -1.0
        b_eq[t] = net_demand
        A_eq[n + t, ck_base  + t    ] = -BAT_CHARGE_EFF * SLOT_H
        A_eq[n + t, bd_base  + t    ] =  SLOT_H / BAT_DISCHARGE_EFF
        A_eq[n + t, soc_base + t    ] = -1.0
        A_eq[n + t, soc_base + t + 1] =  1.0
        b_eq[n + t] = 0.0
    A_eq[2 * n, soc_base] = 1.0
    b_eq[2 * n]           = initial_soc_kwh

    # Flat 20% SoC floor — this is the LP *plan*. control_growatt writes registers
    # 30405/30406 (discharge cutoffs) = 19, which fire at actual ~19.9% (SPH truncation):
    # a 1% hardware backstop for a quarter that drains deeper than planned. No standby
    # reserve headroom needed; overnight load is covered by grid and the battery genuinely
    # stays at ~20% until PV arrives in the morning.
    _pct = lambda k: k / BAT_CAPACITY_KWH * 100
    log.info("SoC floor: plan %.1f%% (%.2f kWh); Seplos taper 17%%→15.2%%; "
             "30405/30406=19%% hardware backstop (fires ~19.9%%)",
             _pct(BAT_MIN_KWH), BAT_MIN_KWH)

    soc_lb = []
    soc_ub = []
    for t in range(n + 1):
        # t=0: clamp so the LP is always feasible if actual SoC is already below floor
        lo = min(BAT_MIN_KWH, initial_soc_kwh) if t == 0 else BAT_MIN_KWH
        soc_lb.append(lo)
        soc_ub.append(max(BAT_MAX_KWH, initial_soc_kwh) if t == 0 else BAT_MAX_KWH)

    # Variable bounds
    M = BAT_MAX_DISCHARGE_KW + BAT_MAX_CHARGE_KW  # big-M for LOAD_FIRST constraints

    lb_vars = np.zeros(total_vars)
    ub_vars = np.full(total_vars, np.inf)
    ub_vars[co_base : co_base + n] = 1.0              # charge_on: binary [0,1]
    ub_vars[ck_base : ck_base + n] = BAT_MAX_CHARGE_KW  # charge_kw: [0, 3 kW]
    ub_vars[bd_base : bd_base + n] = BAT_MAX_DISCHARGE_KW  # bat_discharge: [0, BAT_MAX_DISCHARGE_KW]
    for t in range(n + 1):
        lb_vars[soc_base + t] = soc_lb[t]
        ub_vars[soc_base + t] = soc_ub[t]
    for t, slot in enumerate(slots):
        ub_vars[ct_base + t] = (slot.pv_kwh
                                if (PV_CURTAIL_ENABLED and slot.export_price() < 0)
                                else 0.0)
    if LP_STANDBY_ENABLED:
        for t in range(n):
            # STANDBY allowed at any hour: at night it means "grid covers load, battery rests".
            # The LP uses STANDBY when preserving SOC is more valuable than using the battery
            # (e.g. overnight before the dawn SOC constraint at 06:00).
            ub_vars[sb_base + t] = 1.0

    integrality = np.zeros(total_vars)
    integrality[co_base : co_base + n] = 1
    if LP_STANDBY_ENABLED:
        integrality[sb_base : sb_base + n] = 1

    # Precompute per-slot LOAD_FIRST quantities
    lf_kw  = [max(0.0, (slot.load_kwh + ev_load[t] - slot.pv_kwh) / SLOT_H)
              for t, slot in enumerate(slots)]
    lf_kwh = [max(0.0,  slot.load_kwh + ev_load[t] - slot.pv_kwh)
              for t, slot in enumerate(slots)]

    # Inequality constraints per slot (3 base + 3 standby = 3n or 6n total):
    #
    # 1. ck ≤ eff_sur + BAT_MAX*co  (eff_sur = min(pv_surplus, BAT_MAX_CHARGE_KW))
    #    LOAD_FIRST (co=0): charge_kw ≤ min(pv_surplus, BAT_MAX) — PV-only charging
    #    BATTERY_FIRST (co=1): effectively uncapped (variable UB = BAT_MAX applies)
    #
    # 2. bd ≤ lf_kw + M*co      (LOAD_FIRST: cap discharge at demand; BATTERY_FIRST: uncapped)
    #
    # 3. gi ≤ lf_kwh + M*SLOT_H*co  (LOAD_FIRST: no grid import for charging)
    #
    # [standby only:]
    # 4. ck + BAT_MAX*sb ≤ BAT_MAX    → sb=1 forces ck = 0
    # 5. bd + BAT_MAX_D*sb ≤ BAT_MAX_D → sb=1 forces bd = 0
    # 6. co + sb ≤ 1                   → can't be both BATTERY_FIRST and STANDBY
    # Dawn SOC constraint: soc[t] >= 20% at each 06:00 slot in the horizon.
    # Prevents overnight LOAD_FIRST drain to the 14% lock level when PV=0.
    # Implemented as explicit A_ub rows (-soc[t] <= -dawn_kwh) for hard enforcement.
    _dawn_kwh   = BAT_CAPACITY_KWH * BAT_DAWN_SOC_PCT / 100.0
    _dawn_slots = [t for t, slot in enumerate(slots)
                   if slot.dt.hour == 6 and slot.dt.minute == 0]
    n_ineq = 3 * n + (3 * n if LP_STANDBY_ENABLED else 0) + len(_dawn_slots)
    A_ub = np.zeros((n_ineq, total_vars))
    b_ub = np.zeros(n_ineq)

    for t in range(n):
        sur     = pv_surplus[t]
        eff_sur = min(sur, BAT_MAX_CHARGE_KW)  # cap at max charge rate (HW limit)
        # 1. ck ≤ eff_sur + BAT_MAX*co  →  ck - BAT_MAX*co ≤ eff_sur
        A_ub[t,         ck_base + t] =  1.0
        A_ub[t,         co_base + t] = -BAT_MAX_CHARGE_KW
        b_ub[t]                      =  eff_sur
        # 2. bd ≤ lf_kw + M*co  →  bd - M*co ≤ lf_kw
        A_ub[n + t,     bd_base + t] =  1.0
        A_ub[n + t,     co_base + t] = -M
        b_ub[n + t]                  =  lf_kw[t]
        # 3. gi ≤ lf_kwh + M*SLOT_H*co  →  gi - M*SLOT_H*co ≤ lf_kwh
        A_ub[2*n + t,   gi_base + t] =  1.0
        A_ub[2*n + t,   co_base + t] = -M * SLOT_H
        b_ub[2*n + t]                =  lf_kwh[t]

    if LP_STANDBY_ENABLED:
        base = 3 * n
        for t in range(n):
            r = base + 3 * t
            # 6. ck + BAT_MAX*sb ≤ BAT_MAX
            A_ub[r,     ck_base + t] =  1.0
            A_ub[r,     sb_base + t] =  BAT_MAX_CHARGE_KW
            b_ub[r]                  =  BAT_MAX_CHARGE_KW
            # 7. bd + BAT_MAX_D*sb ≤ BAT_MAX_D
            A_ub[r + 1, bd_base + t] =  1.0
            A_ub[r + 1, sb_base + t] =  BAT_MAX_DISCHARGE_KW
            b_ub[r + 1]              =  BAT_MAX_DISCHARGE_KW
            # 8. co + sb ≤ 1
            A_ub[r + 2, co_base + t] =  1.0
            A_ub[r + 2, sb_base + t] =  1.0
            b_ub[r + 2]              =  1.0

    # Dawn SOC constraints: -soc[t_dawn] <= -_dawn_kwh  ↔  soc[t_dawn] >= _dawn_kwh
    _dawn_base = 3 * n + (3 * n if LP_STANDBY_ENABLED else 0)
    for i, t in enumerate(_dawn_slots):
        A_ub[_dawn_base + i, soc_base + t] = -1.0
        b_ub[_dawn_base + i]               = -_dawn_kwh
        log.info("Dawn SOC constraint: soc[%d] @ %s >= %.2f kWh (%.0f%%)",
                 t, slots[t].dt.strftime('%Y-%m-%d %H:%M'), _dawn_kwh, BAT_DAWN_SOC_PCT)

    _n_bin = n + (n if LP_STANDBY_ENABLED else 0)
    dbg(1, DEBUG_OPT, "OPT",
        f"MILP: {total_vars} vars ({_n_bin} binary, {n} curtail)  "
        f"{2*n+1} eq  {n_ineq} ineq  standby={'on' if LP_STANDBY_ENABLED else 'off'}")
    result = milp(
        c           = c_obj,
        constraints = [
            LinearConstraint(A_eq, lb=b_eq, ub=b_eq),
            LinearConstraint(A_ub, lb=-np.inf, ub=b_ub),
        ],
        integrality = integrality,
        bounds      = Bounds(lb=lb_vars, ub=ub_vars),
    )

    if not result.success:
        log.error("MILP solver failed (status=%d: %s) — falling back to LOAD_FIRST",
                  result.status, result.message)
        soc = initial_soc_pct
        for t, slot in enumerate(slots):
            slot.action         = "LOAD_FIRST"
            slot.soc_start_pct  = soc
            slot.soc_end_pct    = soc
            slot.ev_kwh         = ev_load[t]
            slot.pv_curtail_kwh = 0.0
            slot.bat_kwh        = 0.0
            net                 = slot.pv_kwh - slot.load_kwh - ev_load[t]
            slot.grid_kwh       = -net
            slot.cost_eur       = slot.grid_kwh * (slot.import_price() if net < 0 else slot.export_price())
            _fi, _fe = fixed_reference_for(slot.dt.date())
            slot.cost_fixed_eur = (0.0 if _fi is None
                                   else slot.grid_kwh * (_fi if net < 0 else _fe))
        return slots, "MILP_FAILED"

    x              = result.x
    charge_on      = x[co_base  : co_base + n]
    charge_kw_sol  = x[ck_base  : ck_base + n]
    bat_disch_sol  = x[bd_base  : bd_base + n]
    soc_kwh        = x[soc_base : soc_base + n + 1]
    pv_curtail_sol = x[ct_base  : ct_base + n]
    standby_sol    = (x[sb_base : sb_base + n] if LP_STANDBY_ENABLED else np.zeros(n))

    for t in _dawn_slots:
        log.info("Dawn check (LP solution): soc[%d] @ %s = %.3f kWh (%.1f%%) — constraint=%.2f kWh",
                 t, slots[t].dt.strftime('%Y-%m-%d %H:%M'),
                 soc_kwh[t], soc_kwh[t] / BAT_CAPACITY_KWH * 100.0, _dawn_kwh)

    obj_value = result.fun
    dbg(1, DEBUG_OPT, "OPT",
        f"MILP solved  objective=€{obj_value:.4f}  status={result.status}")
    log.info("MILP solved: objective=€%.4f  status=%d  mode=%s",
             obj_value, result.status, mode)

    # Classify action for each slot
    for t, slot in enumerate(slots):
        slot.ev_kwh         = ev_load[t]
        slot.pv_curtail_kwh = max(0.0, pv_curtail_sol[t])
        slot.action, slot.charge_kw = classify_slot(
            round(charge_on[t]), round(standby_sol[t]) if LP_STANDBY_ENABLED else 0,
            charge_kw_sol[t], bat_disch_sol[t], pv_surplus[t])

    curtailed_slots = [(t, s) for t, s in enumerate(slots)
                       if s.pv_curtail_kwh >= PV_CURTAIL_MIN_KWH]
    if curtailed_slots:
        log.info("%s: PV curtailment in %d quarter slot(s):", WIP, len(curtailed_slots))
        for t, s in curtailed_slots:
            log.info("  %s  curtail=%.3f/%.3f kWh  all-in=%.4f €/kWh  export_price=%.4f",
                     s.dt.strftime("%d %H:%M"), s.pv_curtail_kwh, s.pv_kwh,
                     s.import_price(), s.export_price())
    else:
        log.info("%s: no PV curtailment needed in this schedule", WIP)

    # Dispatch simulation — use LP values directly, no override heuristics
    action_counts: dict[str, int] = {}
    running_soc = initial_soc_kwh
    for t, slot in enumerate(slots):
        soc_before   = running_soc
        total_demand = slot.load_kwh + ev_load[t]
        effective_pv = slot.pv_kwh - slot.pv_curtail_kwh
        net          = effective_pv - total_demand

        if slot.action == "BATTERY_FIRST+CHARGE":
            room           = BAT_MAX_KWH - running_soc
            actual_kwh     = min(slot.charge_kw * SLOT_H,
                                 room / BAT_CHARGE_EFF,
                                 BAT_MAX_CHARGE_KW * SLOT_H)
            actual_kwh     = max(actual_kwh, 0.0)
            bat_stored     = actual_kwh * BAT_CHARGE_EFF
            running_soc    = min(running_soc + bat_stored, BAT_MAX_KWH)
            grid_net       = total_demand + actual_kwh - effective_pv
            gi             = max(grid_net, 0.0)
            ge             = max(-grid_net, 0.0)
            slot.charge_kw = actual_kwh / SLOT_H

        elif slot.action == "BATTERY_FIRST+DISCHARGE":
            bat_drained  = bat_disch_sol[t] * SLOT_H / BAT_DISCHARGE_EFF
            running_soc  = max(running_soc - bat_drained, BAT_MIN_KWH)
            delivered    = (soc_before - running_soc) * BAT_DISCHARGE_EFF
            grid_net     = total_demand - effective_pv - delivered
            gi           = max(grid_net, 0.0)
            ge           = max(-grid_net, 0.0)

        elif slot.action == "STANDBY":
            gi = max(-net, 0.0)
            ge = max(net,  0.0)

        else:  # LOAD_FIRST: battery covers deficit; full PV surplus → battery (automatic)
            if net >= 0:
                room          = BAT_MAX_KWH - running_soc
                bat_stored    = min(net * BAT_CHARGE_EFF, room,
                                    BAT_MAX_CHARGE_KW * SLOT_H * BAT_CHARGE_EFF)
                running_soc   = min(running_soc + bat_stored, BAT_MAX_KWH)
                bat_absorbed  = bat_stored / BAT_CHARGE_EFF if BAT_CHARGE_EFF > 0 else bat_stored
                gi, ge        = 0.0, max(net - bat_absorbed, 0.0)
                slot.charge_kw = bat_absorbed / SLOT_H
            else:
                deficit         = -net
                bat_available   = max(running_soc - BAT_MIN_KWH, 0.0)
                bat_deliverable = min(bat_available * BAT_DISCHARGE_EFF,
                                      BAT_MAX_DISCHARGE_KW * SLOT_H)
                bat_discharge_a = min(deficit, bat_deliverable)
                bat_drained     = (bat_discharge_a / BAT_DISCHARGE_EFF
                                   if BAT_DISCHARGE_EFF > 0 else bat_discharge_a)
                running_soc     = max(running_soc - bat_drained, BAT_MIN_KWH)
                gi, ge          = max(deficit - bat_discharge_a, 0.0), 0.0
                slot.charge_kw  = 0.0

        slot.soc_start_pct  = soc_before  / BAT_CAPACITY_KWH * 100.0
        slot.soc_end_pct    = running_soc / BAT_CAPACITY_KWH * 100.0
        slot.bat_kwh        = running_soc - soc_before
        slot.grid_kwh       = gi - ge
        slot.cost_eur       = gi * slot.import_price() - ge * slot.export_price()
        _fi, _fe = fixed_reference_for(slot.dt.date())
        slot.cost_fixed_eur = 0.0 if _fi is None else gi * _fi - ge * _fe

        # Tie-break: relabel a battery-at-rest slot to STANDBY. The dispatch sim has
        # the physical truth (bat_kwh); a charge/discharge label that moved no energy
        # (e.g. BATTERY_FIRST+CHARGE pinned at the SoC cap) is degenerate churn. STANDBY
        # is cost-identical here (grid covers any deficit) but stable across re-runs.
        if abs(slot.bat_kwh) < LP_IDLE_BAT_KWH and slot.action != "STANDBY":
            slot.action    = "STANDBY"
            slot.charge_kw = 0.0

        action_counts[slot.action] = action_counts.get(slot.action, 0) + 1
        curtail_str = f"  [curtail={slot.pv_curtail_kwh:.3f}kWh]" if slot.pv_curtail_kwh >= PV_CURTAIL_MIN_KWH else ""
        dbg(3, DEBUG_OPT, "OPT",
            f"  {slot.dt.strftime('%d %H:%M')}  {slot.action:<24}  "
            f"spot={slot.price_eur_kwh:.4f}  allin={slot.import_price():.4f}  "
            f"co={round(charge_on[t])}  sb={round(standby_sol[t])}  "
            f"ck={charge_kw_sol[t]:.2f}  bd={bat_disch_sol[t]:.2f}  "
            f"pv_sur={pv_surplus[t]:.3f}  pv_eff={effective_pv:.3f}  "
            f"soc={slot.soc_start_pct:.1f}→{slot.soc_end_pct:.1f}%  "
            f"grid={slot.grid_kwh:+.3f}  cost=€{slot.cost_eur:.4f}"
            + curtail_str)

    dbg(2, DEBUG_OPT, "OPT",
        "Actions: " + "  ".join(f"{k}={v}" for k, v in action_counts.items()))
    log.info("LP dispatch summary: %s",
             "  ".join(f"{k}={v}" for k, v in action_counts.items()))

    if DEBUG_OPT:
        _hdr = (f"{'t':>3}  {'dt':>12}  {'exp_p':>6}  {'imp_p':>6}  "
                f"{'pv_sur':>6}  {'ck_lp':>6}  {'stby':>4}  {'co':>2}  "
                f"{'floor':>6}  action")
        _rows = []
        for t, slot in enumerate(slots[:min(48, n)]):
            if pv_surplus[t] > 0.01:
                _rows.append(
                    f"{t:>3}  {slot.dt.strftime('%d %H:%M'):>12}  "
                    f"{slot.export_price():>6.4f}  {slot.import_price():>6.4f}  "
                    f"{pv_surplus[t]:>6.3f}  {charge_kw_sol[t]:>6.3f}  "
                    f"{round(standby_sol[t]):>4}  {round(charge_on[t]):>2}  "
                    f"{soc_lb[t]:>6.3f}  {slot.action}"
                )
        if _rows:
            dbg(1, DEBUG_OPT, "OPT", "PV-slot ck analysis (first 12 h):")
            dbg(1, DEBUG_OPT, "OPT", _hdr)
            for _r in _rows:
                dbg(1, DEBUG_OPT, "OPT", _r)

    # Baseline (no battery, no curtailment — comparison scenario). The EV belongs in the demand:
    # every constraint in the LP uses load_kwh + ev_load, so a baseline on load_kwh alone described
    # a house without the car and charged scenario A for the EV's entire import as a phantom loss
    # (up to ~10 kWh on a charging day). max() guards the negative "forecast only" ev_kwh marker.
    for slot in slots:
        _fi, _fe = fixed_reference_for(slot.dt.date())
        net = slot.pv_kwh - slot.load_kwh - max(0.0, slot.ev_kwh)
        if net >= 0:
            slot.baseline_grid_kwh       = -net
            slot.baseline_cost_eur       = slot.baseline_grid_kwh * slot.export_price()
            slot.baseline_cost_fixed_eur = (0.0 if _fe is None
                                            else slot.baseline_grid_kwh * _fe)
        else:
            slot.baseline_grid_kwh       = -net
            slot.baseline_cost_eur       = slot.baseline_grid_kwh * slot.import_price()
            slot.baseline_cost_fixed_eur = (0.0 if _fi is None
                                            else slot.baseline_grid_kwh * _fi)

    total_cost = sum(s.cost_eur for s in slots)
    dbg(1, DEBUG_OPT, "OPT",
        f"LP done: {len(slots)} slots  total_cost=€{total_cost:.4f}  "
        f"SoC {initial_soc_pct:.1f}% → {soc_kwh[-1]/BAT_CAPACITY_KWH*100:.1f}%")
    # pv_kwh reduced to effective value — must happen AFTER baseline (which uses full PV).
    for _s in slots:
        _s.pv_kwh = max(0.0, _s.pv_kwh - _s.pv_curtail_kwh)

    return slots, "OK"


# ---------------------------------------------------------------------------
# 6b.  ENERGY BALANCE VERIFICATION
# ---------------------------------------------------------------------------

def throughput_per_day(schedule: list[HourSlot]) -> tuple[float, float, float]:
    """(charged, discharged, days) in kWh/day at the CELLS, from the planned SoC track.

    Reported per day and per leg on purpose. The raw sum of |dSoC| over the horizon reads four
    times too big: the horizon is 48 h, and the sum counts charging AND discharging. Quoting that
    raw figure as "cycling" once suggested 37 kWh through a 16 kWh battery in a day, which is
    rightly unbelievable -- it was 9.3 kWh/day discharged, matching the 9.22 kWh/day the SPH
    counters have measured since february.
    """
    days = max(len(schedule) * SLOT_H / 24.0, 1e-9)
    up   = sum(max(0.0, s.soc_end_pct - s.soc_start_pct) for s in schedule) / 100.0 * BAT_CAPACITY_KWH
    down = sum(max(0.0, s.soc_start_pct - s.soc_end_pct) for s in schedule) / 100.0 * BAT_CAPACITY_KWH
    return up / days, down / days, days


def _verify_schedule_balance(schedule: list[HourSlot]) -> None:
    if not schedule:
        return
    total_pv      = sum(s.pv_kwh   for s in schedule)
    total_curtail = sum(s.pv_curtail_kwh for s in schedule)
    total_load    = sum(s.load_kwh + s.ev_kwh for s in schedule)
    total_grid    = sum(s.grid_kwh for s in schedule)
    soc_start     = schedule[0].soc_start_pct
    soc_end       = schedule[-1].soc_end_pct
    delta_bat     = (soc_end - soc_start) / 100.0 * BAT_CAPACITY_KWH
    # pv_kwh is already net of curtailment (curtailment subtracted in optimise)
    effective_pv  = total_pv
    gross_pv      = total_pv + total_curtail
    losses        = effective_pv + total_grid - total_load - delta_bat
    chg_day, dis_day, days = throughput_per_day(schedule)
    gross_cycle_kwh = (chg_day + dis_day) * days
    balance_threshold = max(1.0, 0.12 * gross_cycle_kwh)
    log.info("[BALANCE] GrossPV=%.2f  Curtail=%.2f  EffPV=%.2f  Grid=%+.2f  Load=%.2f  "
             "dBat=%+.2f  Losses=%.3f kWh  threshold=%.2f  (SoC %.1f%%→%.1f%%)",
             gross_pv, total_curtail, effective_pv,
             total_grid, total_load, delta_bat, losses,
             balance_threshold, soc_start, soc_end)
    log.info("[BATTERY] over %.1f day(s): %.2f kWh/day into the cells, %.2f kWh/day out "
             "= %.2f full cycles/day, wear %.3f EUR/day at %.5f EUR/kWh",
             days, chg_day, dis_day, dis_day / BAT_CAPACITY_KWH,
             dis_day * BAT_WEAR_EUR_KWH, BAT_WEAR_EUR_KWH)
    if losses < -0.05:
        log.warning("[BALANCE] Negative losses (%.3f kWh) – energy from nowhere", losses)
    elif abs(losses) > balance_threshold:
        log.warning("[BALANCE] Large imbalance (%.3f kWh > threshold %.2f kWh)", losses, balance_threshold)
    else:
        log.info("[BALANCE] OK (losses=%.3f kWh within threshold=%.2f kWh)", losses, balance_threshold)


# ---------------------------------------------------------------------------
# 6c.  COST SIMULATION
# ---------------------------------------------------------------------------

def _refill_price(schedule: list[HourSlot]) -> float:
    """€/kWh at which the battery would realistically be topped back up.

    The charge-weighted import price when the plan charges at all, else the mean of the cheapest
    quarter of the horizon. A flat mean over every slot is the wrong number: it prices battery
    energy at the moments the optimiser deliberately avoids, so a horizon that ends with a drained
    battery was over-penalised (€0.14 on a flat day, €0.30+ on a day with a real midday trough).
    """
    charged = [(s.bat_kwh, s.import_price()) for s in schedule if s.bat_kwh > 0.0]
    total   = sum(k for k, _ in charged)
    if total > 0.01:
        return sum(k * pr for k, pr in charged) / total
    prices = sorted(s.import_price() for s in schedule)
    cheap  = prices[: max(1, len(prices) // 4)]
    return sum(cheap) / len(cheap)


def simulate_and_report(schedule: list[HourSlot]) -> dict:
    a_cost = b_cost = c_cost = d_cost = 0.0
    a_import = a_export = b_import = b_export = 0.0
    c_import = c_export = d_import = d_export = 0.0
    pv_total = 0.0
    pv_curtailed = 0.0
    for s in schedule:
        pv_total     += s.pv_kwh
        pv_curtailed += s.pv_curtail_kwh
        a_cost += s.cost_eur
        if s.grid_kwh > 0:  a_import += s.grid_kwh
        else:               a_export -= s.grid_kwh
        b_cost += s.baseline_cost_eur
        if s.baseline_grid_kwh > 0:  b_import += s.baseline_grid_kwh
        else:                         b_export -= s.baseline_grid_kwh
        c_cost += s.cost_fixed_eur
        d_cost += s.baseline_cost_fixed_eur
        if s.baseline_grid_kwh > 0:  d_import += s.baseline_grid_kwh
        else:                         d_export -= s.baseline_grid_kwh
    # C runs the very same schedule as A, so its grid flows are A's by construction.
    c_import, c_export = a_import, a_export
    # SoC correction: the battery does not end where it started, and that difference is worth
    # money — A can simply have spent the battery. Price it at what refilling actually costs.
    soc_begin_kwh  = schedule[0].soc_start_pct  / 100.0 * BAT_CAPACITY_KWH
    soc_end_kwh    = schedule[-1].soc_end_pct   / 100.0 * BAT_CAPACITY_KWH
    delta_soc_kwh  = soc_end_kwh - soc_begin_kwh
    refill_price   = _refill_price(schedule)
    soc_correction = delta_soc_kwh * refill_price
    # Each scenario is corrected inside its OWN tariff world: pricing C's battery at the dynamic
    # market average dropped a dynamic number into the fixed-tariff column (€0.20 on 2026-08-18).
    ref_imp, _    = fixed_reference_for(schedule[0].dt.date())
    have_ref      = ref_imp is not None
    a_cost_adj    = a_cost - soc_correction
    c_cost_adj    = (c_cost - delta_soc_kwh * ref_imp) if have_ref else None

    # A vs D is the sum of two unrelated effects; reporting only the total invited reading a
    # tariff comparison as a battery verdict. Split it, and keep the total as the third line.
    saving_vs_baseline      = b_cost - a_cost_adj                       # battery, dynamic tariff
    tariff_effect           = (d_cost - b_cost)     if have_ref else None  # tariff regime, no battery
    saving_dynamic_vs_fixed = (d_cost - a_cost_adj) if have_ref else None  # both effects together
    pv_gross     = pv_total + pv_curtailed   # pv_kwh is already net of curtailment
    pv_effective = pv_total
    log.info("┌─ LP Cost Simulation (%d quarter slots = %.1fh) ────────────────────────────────┐",
             len(schedule), len(schedule) * SLOT_H)
    log.info("│  A) Dynamic+LP+curtail  %+8.4f € | imp=%6.2f exp=%6.2f kWh  bat=%5.2fkWh Δ=%+5.2fkWh │",
             a_cost_adj, a_import, a_export, soc_end_kwh, delta_soc_kwh)
    log.info("│  B) Dynamic+no-battery  %+8.4f € | imp=%6.2f exp=%6.2f kWh                            │",
             b_cost, b_import, b_export)
    if have_ref:
        log.info("│  C) Fixed+LP+curtail    %+8.4f € | imp=%6.2f exp=%6.2f kWh  bat=%5.2fkWh Δ=%+5.2fkWh │",
                 c_cost_adj, c_import, c_export, soc_end_kwh, delta_soc_kwh)
        log.info("│  D) Fixed+no-battery    %+8.4f € | imp=%6.2f exp=%6.2f kWh                            │",
                 d_cost, d_import, d_export)
    log.info("│  Battery on dynamic     (A vs B): €%+.4f                                              │", saving_vs_baseline)
    if have_ref:
        log.info("│  Tariff regime, no accu (B vs D): €%+.4f   (fixed reference %.3f €/kWh)                │", tariff_effect, ref_imp)
        log.info("│  Combined               (A vs D): €%+.4f   = battery + tariff, NOT a battery verdict  │", saving_dynamic_vs_fixed)
    else:
        log.info("│  C/D skipped: no fixed reference in energy_tariffs.ref_fixed_* for this period         │")
    log.info("│  SoC correction: Δ%+.2f kWh at %.4f €/kWh (charge-weighted) = €%+.4f on A              │", delta_soc_kwh, refill_price, -soc_correction)
    log.info("│  PV: %.2f kWh gross − %.2f curtailed = %.2f kWh available to house+battery             │", pv_gross, pv_curtailed, pv_effective)
    log.info("└────────────────────────────────────────────────────────────────────────────────────────┘")
    return {
        "horizon_hours": len(schedule) * SLOT_H,
        "a_cost": a_cost, "a_import": a_import, "a_export": a_export,
        "b_cost": b_cost, "b_import": b_import, "b_export": b_export,
        # NULL rather than a number when no reference quote was checked for this period, so the
        # cost_simulation history cannot be read as a comparison that never happened.
        "c_cost": c_cost if have_ref else None,
        "c_import": c_import if have_ref else None,
        "c_export": c_export if have_ref else None,
        "d_cost": d_cost if have_ref else None,
        "d_import": d_import if have_ref else None,
        "d_export": d_export if have_ref else None,
        "saving_vs_baseline": saving_vs_baseline,
        "saving_dynamic_vs_fixed": saving_dynamic_vs_fixed,
        # a_cost/c_cost above stay RAW so the cost_simulation columns keep their meaning; the
        # SoC-adjusted figures the report prints are additional keys.
        "tariff_effect": tariff_effect,
        "a_cost_adj": a_cost_adj, "c_cost_adj": c_cost_adj,
        "refill_price": refill_price, "delta_soc_kwh": delta_soc_kwh,
        "pv_total": pv_total,
        "pv_curtailed": pv_curtailed,
    }


# ---------------------------------------------------------------------------
# 7.  BMW EV SMART CHARGING
# ---------------------------------------------------------------------------

def _read_mqtt_topic(topic: str, parser, timeout_s: float = 5.0, on_connect_extra=None) -> dict:
    """Connect to broker, wait for one message on topic, parse it, return result.
    on_connect_extra(c, ud, flags, rc, props) replaces the plain subscribe (e.g. subscribe + /get)."""
    result: dict = {}
    done: list   = []

    def on_connect(c, _ud, _flags, rc, _props=None):
        if rc == 0:
            if on_connect_extra:
                on_connect_extra(c, _ud, _flags, rc, _props)
            else:
                c.subscribe(topic)
        else:
            done.append(True)

    def on_message(c, _ud, msg):
        try:
            parser(msg, result)
        except Exception:
            pass
        done.append(True)
        c.disconnect()

    try:
        c = paho_mqtt.Client(callback_api_version=paho_mqtt.CallbackAPIVersion.VERSION2)
    except AttributeError:
        c = paho_mqtt.Client()
    if MQTT_BROKER_USER:
        c.username_pw_set(MQTT_BROKER_USER, MQTT_BROKER_PASS)
    c.on_connect = on_connect
    c.on_message = on_message
    try:
        c.connect(MQTT_BROKER_HOST, MQTT_BROKER_PORT, keepalive=10)
        c.loop_start()
        deadline = time.time() + timeout_s
        while not done and time.time() < deadline:
            time.sleep(0.1)
        c.loop_stop()
    except Exception as e:
        log.warning("MQTT read failed (topic=%s): %s", topic, e)
    return result


def read_bmw_state_mqtt() -> tuple[Optional[float], Optional[str], Optional[str]]:
    def parser(msg, result):
        data = json.loads(msg.payload.decode())
        soc  = data.get("vehicle_drivetrain_electricEngine_charging_level")
        if soc is not None:
            result["soc"] = float(soc)
        result["charging_status"] = data.get("vehicle_drivetrain_electricEngine_charging_status")
        result["connector"]       = data.get("vehicle_drivetrain_electricEngine_charging_connectorStatus")
    r = _read_mqtt_topic(BMW_MQTT_STATE_TOPIC, parser)
    return r.get("soc"), r.get("charging_status"), r.get("connector")


def read_bmw_location_mqtt() -> tuple[Optional[float], Optional[float]]:
    def parser(msg, result):
        data = json.loads(msg.payload.decode())
        result["lat"] = float(data["latitude"])
        result["lon"] = float(data["longitude"])
    r = _read_mqtt_topic(BMW_MQTT_LOCATION_TOPIC, parser)
    return r.get("lat"), r.get("lon")


def read_bmw_soc_stamp() -> tuple[Optional[float], Optional[datetime]]:
    """SoC plus the local time read_bmw saw it take a new value (None = unknown)."""
    def parser(msg, result):
        data = json.loads(msg.payload.decode())
        soc  = data.get("vehicle_drivetrain_electricEngine_charging_level")
        if soc is not None:
            result["soc"] = float(soc)
        stamp = data.get("vehicle_drivetrain_electricEngine_charging_level_changed_at")
        if stamp:
            at = datetime.fromisoformat(stamp)
            result["changed_at"] = at.astimezone().replace(tzinfo=None) if at.tzinfo else at
    r = _read_mqtt_topic(BMW_MQTT_STATE_TOPIC, parser)
    return r.get("soc"), r.get("changed_at")


def manual_soc_if_reliable(soc: Optional[float], changed_at: Optional[datetime],
                           since: datetime) -> Optional[float]:
    """PURE: the BMW SoC when it took a new value at most EV_MANUAL_SOC_GRACE_MIN before the
    manual press (or after it), else None -> use the 4 h fallback."""
    if soc is None or changed_at is None:
        return None
    if changed_at < since - timedelta(minutes=EV_MANUAL_SOC_GRACE_MIN):
        return None
    return soc


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6_371_000.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    return R * 2 * math.asin(math.sqrt(a))


def ev_at_home() -> Optional[bool]:
    """True = at home, False = confirmed away, None = location unknown (do not block)."""
    lat, lon = read_bmw_location_mqtt()
    if lat is None or lon is None:
        log.warning("EV location unknown — skipping location check")
        return None
    dist = _haversine_m(lat, lon, BMW_HOME_LAT, BMW_HOME_LON)
    at_home = dist <= BMW_HOME_RADIUS_M
    log.info("EV location: %.6f,%.6f  distance=%.0fm  at_home=%s", lat, lon, dist, at_home)
    return at_home


def parse_ev_manual_home(payload: str, now: datetime) -> Optional[datetime]:
    """PURE: the press time from the EV_MANUAL_TOPIC payload (ISO timestamp, as HA's now()),
    or None when empty, unreadable or older than EV_MANUAL_MAX_AGE_H."""
    try:
        since = datetime.fromisoformat(payload.strip())
    except (AttributeError, ValueError):
        return None
    if since.tzinfo is not None:
        since = since.astimezone().replace(tzinfo=None)      # local naive, like the rest
    if now - since > timedelta(hours=EV_MANUAL_MAX_AGE_H):
        return None
    return since


def read_ev_manual_home(now: datetime) -> Optional[datetime]:
    """Press time of the manual 'car is home' signal, or None. An expired signal is cleared."""
    def parser(msg, result):
        result["payload"] = msg.payload.decode()
    raw = _read_mqtt_topic(EV_MANUAL_TOPIC, parser, timeout_s=2.0).get("payload")
    if not raw:
        return None
    since = parse_ev_manual_home(raw, now)
    if since is None:
        log.info("EV: manual home signal expired or unreadable (%r) — clearing", raw)
        clear_ev_manual_home()
    return since


def clear_ev_manual_home() -> None:
    """Delete the retained manual signal (an empty retained payload removes it)."""
    try:
        try:
            c = paho_mqtt.Client(callback_api_version=paho_mqtt.CallbackAPIVersion.VERSION2)
        except AttributeError:
            c = paho_mqtt.Client()
        if MQTT_BROKER_USER:
            c.username_pw_set(MQTT_BROKER_USER, MQTT_BROKER_PASS)
        c.connect(MQTT_BROKER_HOST, MQTT_BROKER_PORT, keepalive=10)
        c.loop_start()
        c.publish(EV_MANUAL_TOPIC, payload=b"", qos=1, retain=True).wait_for_publish(5)
        c.loop_stop()
        c.disconnect()
    except Exception as e:
        log.warning("EV: clearing manual home signal failed: %s", e)


def ev_manual_soc_equiv(charged_s: float) -> float:
    """PURE: a 'SoC' that makes ev_charge_window()/compute_ev_load_schedule() plan exactly the
    quarters still assumed needed: EV_MANUAL_WINDOW_H minus what has charged so far (min. one).
    It can be below 0 -- it is an energy equivalent, not a real state of charge."""
    total_q = round(EV_MANUAL_WINDOW_H / SLOT_H)
    left_q  = max(1, total_q - int(charged_s // (SLOT_H * 3600)))
    kwh     = left_q * BMW_CHARGE_POWER_KW * SLOT_H - 1e-6     # -1e-6: ceil() must not add a quarter
    return BMW_TARGET_SOC_PCT - kwh / BMW_BATTERY_KWH * 100.0


def parse_z2m_switch(payload) -> tuple:
    """PURE: a zigbee2mqtt switch payload -> (state 'on'/'off'/None, power W or None).
    Lower-case state, so the callers keep comparing with 'on' as they did with HA."""
    try:
        d = json.loads(payload)
    except Exception:
        return None, None
    if not isinstance(d, dict):
        return None, None
    st = d.get("state")
    state = st.lower() if isinstance(st, str) and st.upper() in ("ON", "OFF") else None
    try:
        power = float(d.get("power"))
    except (TypeError, ValueError):
        power = None
    return state, power


def _z2m_get(topic: str, timeout_s: float = 5.0) -> tuple:
    """Ask a z2m device for a fresh state (<topic>/get) and return parse_z2m_switch of the reply,
    (None, None) when none arrives in time."""
    def ask(c, _ud, _flags, rc, _props=None):
        if rc == 0:
            c.subscribe(topic)
            c.publish(f"{topic}/get", json.dumps({"state": "", "power": ""}))

    def parse(msg, result):
        result["v"] = parse_z2m_switch(msg.payload)

    res = _read_mqtt_topic(topic, parse, timeout_s, on_connect_extra=ask)
    return res.get("v", (None, None))


def get_ev_plug_state() -> Optional[str]:
    state, _ = _z2m_get(EV_PLUG_TOPIC)
    if state is None:
        log.warning("EV plug: no state from %s", EV_PLUG_TOPIC)
    return state


def get_ev_plug_power() -> Optional[float]:
    _, power = _z2m_get(EV_PLUG_TOPIC)
    if power is None:
        log.warning("EV plug: no power from %s", EV_PLUG_TOPIC)
    return power


def set_ev_plug(turn_on: bool) -> bool:
    """Switch the plug: publish {"state": "ON"/"OFF"} to <topic>/set. True once the broker has it."""
    try:
        try:
            c = paho_mqtt.Client(callback_api_version=paho_mqtt.CallbackAPIVersion.VERSION2)
        except AttributeError:
            c = paho_mqtt.Client()
        if MQTT_BROKER_USER:
            c.username_pw_set(MQTT_BROKER_USER, MQTT_BROKER_PASS)
        c.connect(MQTT_BROKER_HOST, MQTT_BROKER_PORT, keepalive=10)
        c.loop_start()
        info = c.publish(f"{EV_PLUG_TOPIC}/set", json.dumps({"state": "ON" if turn_on else "OFF"}), qos=1)
        info.wait_for_publish(5)
        ok = info.is_published()
        c.loop_stop()
        c.disconnect()
        return ok
    except Exception as e:
        log.warning("EV plug: switching failed: %s", e)
    return False


def set_ev_plug_control_flag(set_control: bool) -> bool:
    """Mark in battery_schedule that optimizer controls the plug.

    Setting marks the slots around now; clearing clears EVERY marked slot. The ownership check
    looks back 30 h, so a clear limited to +-3 h left older marks behind and the optimizer kept
    "owning" the plug for a day -- switching off a plug the user had turned on by hand (2026-11-01).
    """
    # Own short-lived connection on purpose: the 60 s poll loop between main() runs has no open conn.
    # closing() releases it even when execute() raises.
    try:
        with contextlib.closing(get_db()) as conn, contextlib.closing(conn.cursor()) as cursor:
            _set_plug_flag(cursor, set_control)
            conn.commit()
        return True
    except Exception as e:
        log.warning("EV plug control flag update failed: %s", e)
        return False


def _set_plug_flag(cursor, set_control: bool) -> None:
    if set_control:
        now = datetime.now()
        cursor.execute(
            "UPDATE battery_schedule SET ev_plug_control = 1 "
            "WHERE slot_dt >= %s AND slot_dt <= %s",
            (now - timedelta(hours=3), now + timedelta(hours=3))
        )
    else:
        cursor.execute("UPDATE battery_schedule SET ev_plug_control = 0 "
                       "WHERE ev_plug_control = 1")


def ev_plug_is_optimizer_controlled() -> bool:
    """Check if optimizer has control (persistent flag in battery_schedule DB)."""
    try:
        with contextlib.closing(get_db()) as conn, contextlib.closing(conn.cursor()) as cursor:
            now = datetime.now()
            cursor.execute(
                "SELECT COUNT(*) FROM battery_schedule "
                "WHERE slot_dt >= %s AND slot_dt <= %s AND ev_plug_control = 1 "
                "LIMIT 1",
                (now - timedelta(hours=30), now + timedelta(hours=3))
            )
            result = cursor.fetchone()
        return bool(result and result[0] > 0)
    except Exception as e:
        log.warning("EV plug control flag check failed: %s", e)
        return False


def ev_plug_on() -> bool:
    """Switch the plug on and claim ownership -- only if HA accepted the command, so a failed
    switch never leaves an ownership mark behind."""
    if not set_ev_plug(True):
        log.warning("EV: plug ON failed — not claiming control")
        return False
    set_ev_plug_control_flag(True)
    return True


# --- EV probe/charge-session state -------------------------------------------------------
# The optimiser is one long-running process (while True: main(); sleep-poll), so this latch
# survives across the per-quarter main() calls and the 60s poll loop.
_ev_session_started   = False   # latch: real charging seen (power/INIT) -> never interrupt it
_ev_probe_on_since    = None    # ts the plug was switched on to probe (None = not probing)
_ev_probe_retry_after = None    # ts before which no new probe is attempted (after a failed one)
_ev_charge_since      = None    # ts the session was committed (manual mode counts down from it)
_ev_low_since         = None    # ts plug power first dropped below EV_DONE_POWER_W (manual mode)


def _ev_reset_session() -> None:
    """Forget the current charge session (car left, or the BMW reported CHARGINGENDED)."""
    global _ev_session_started, _ev_probe_on_since, _ev_probe_retry_after
    global _ev_charge_since, _ev_low_since
    _ev_session_started   = False
    _ev_probe_on_since    = None
    _ev_probe_retry_after = None
    _ev_charge_since      = None
    _ev_low_since         = None


def _ev_probe_tick(charging_status: Optional[str], power_only: bool = False) -> Optional[float]:
    """One evaluation of a running probe (plug is on, session not yet ended). Owns the plug and
    the latch only -- it never plans load (that is run_ev_charging's return value).

      * power > EV_PROBE_POWER_W (or the BMW reports INITIALIZATION/CHARGINGACTIVE) -> the car
        is charging: latch the session so it is never interrupted again.
      * still idle (~0 W, NOCHARGING) after EV_PROBE_WINDOW_S -> nothing was plugged in: switch
        the socket off and space out the next attempt.
      * belt-and-suspenders: never abort while charging_status is anything but NOCHARGING, so a
        slow handshake mid-INITIALIZATION is never cut (that is what caused the CHARGINGERROR).

    power_only (manual mode): the BMW status is ignored, so an idle probe is abandoned on power
    alone, after the longer EV_MANUAL_PROBE_WINDOW_S.

    Returns the measured plug power (W) for logging, or None if unavailable.
    """
    global _ev_session_started, _ev_probe_on_since, _ev_probe_retry_after, _ev_charge_since
    power_w  = get_ev_plug_power()
    charging = (power_w is not None and power_w > EV_PROBE_POWER_W) \
               or charging_status in ("INITIALIZATION", "CHARGINGACTIVE")

    if charging:
        if not _ev_session_started:
            log.info("EV: charging confirmed (%.0fW, %s) — session committed, holding plug",
                     power_w or 0, charging_status)
        _ev_session_started = True
        _ev_probe_on_since  = None
        if _ev_charge_since is None:
            _ev_charge_since = time.time()
        return power_w

    if _ev_session_started:
        return power_w                      # committed session briefly idle -> never interrupt

    if _ev_probe_on_since is None:
        _ev_probe_on_since = time.time()    # plug came on outside our probe -> treat as one now
        return power_w

    waited = time.time() - _ev_probe_on_since
    window = EV_MANUAL_PROBE_WINDOW_S if power_only else EV_PROBE_WINDOW_S
    if waited >= window and (power_only or charging_status == "NOCHARGING"):
        if ev_plug_is_optimizer_controlled():
            log.info("EV: probe idle %.0fs (%.0fW, NOCHARGING) — nothing plugged in, "
                     "plug OFF, retry in %ds", waited, power_w or 0, EV_PROBE_RETRY_S)
            set_ev_plug(False)
            set_ev_plug_control_flag(False)
        _ev_probe_on_since    = None
        _ev_probe_retry_after = time.time() + EV_PROBE_RETRY_S
    return power_w


def _ev_done_tick(power_w: Optional[float]) -> bool:
    """Manual mode: True once a committed session has drawn < EV_DONE_POWER_W for EV_DONE_HOLD_S
    (the car is full). Called every minute by the poll loop and once per quarter."""
    global _ev_low_since
    if not _ev_session_started or power_w is None or power_w >= EV_DONE_POWER_W:
        _ev_low_since = None
        return False
    if _ev_low_since is None:
        _ev_low_since = time.time()
    return time.time() - _ev_low_since >= EV_DONE_HOLD_S


def _ev_finish_manual(power_w: Optional[float]) -> None:
    """Manual session done: plug off (if we own it), signal cleared, session forgotten."""
    if ev_plug_is_optimizer_controlled():
        log.info("EV manual: load low (%.0fW for %ds) — charging done, plug OFF",
                 power_w or 0, EV_DONE_HOLD_S)
        set_ev_plug(False)
        set_ev_plug_control_flag(False)
    else:
        log.info("EV manual: load low — done, but plug controlled by HA/remote — skipping OFF")
    clear_ev_manual_home()
    _ev_reset_session()


def _ev_manual_plug_on_tick() -> tuple[Optional[float], bool]:
    """Manual mode with the plug on: commit/abandon the probe on power, end a finished session.
    Returns (plug power W, session finished now)."""
    power_w = _ev_probe_tick(None, power_only=True)
    if _ev_session_started and _ev_done_tick(power_w):
        _ev_finish_manual(power_w)
        return power_w, True
    return power_w, False


def _run_ev_manual(current_hour: int, start_qtr_idx: int, prices: dict[int, float],
                   since: datetime) -> tuple[bool, Optional[float]]:
    """run_ev_charging() while the manual 'car is home' signal is set (location, SoC and BMW
    charging status ignored). Returns (charging, SoC-equivalent for the LP window)."""
    global _ev_session_started, _ev_probe_on_since
    charged_s = time.time() - _ev_charge_since if _ev_charge_since else 0.0
    real_soc  = manual_soc_if_reliable(*read_bmw_soc_stamp(), since)
    soc_eq    = real_soc if real_soc is not None else ev_manual_soc_equiv(charged_s)
    plug      = get_ev_plug_state()
    log.info("EV manual: car marked home at %s  plug=%s  %s", since.strftime("%d %H:%M"), plug,
             f"SoC {real_soc:.0f}% (fresh)" if real_soc is not None else
             "SoC unknown — assumed remaining %.1f h"
             % ((BMW_TARGET_SOC_PCT - soc_eq) / 100.0 * BMW_BATTERY_KWH / BMW_CHARGE_POWER_KW))

    if plug == "on":
        power_w, finished = _ev_manual_plug_on_tick()
        if finished:
            return False, None                 # car is full -> no load and no forecast
        if _ev_session_started:
            log.info("EV manual: charging (%.0fW) — planning load, holding plug", power_w or 0)
            return True, soc_eq
        log.info("EV manual: plug on, probing (%.0fW) — no load planned yet", power_w or 0)
        return False, soc_eq

    _ev_session_started = False
    if real_soc is not None and real_soc >= BMW_SOC_START_THRESHOLD_PCT:
        log.info("EV manual: SoC %.0f%% >= %.0f%% — no charge needed", real_soc,
                 BMW_SOC_START_THRESHOLD_PCT)
        return False, real_soc
    if _ev_probe_retry_after is not None and time.time() < _ev_probe_retry_after:
        log.info("EV manual: waiting %.0fs before next probe attempt",
                 _ev_probe_retry_after - time.time())
        return False, soc_eq

    window = ev_charge_window(start_qtr_idx, prices, soc_eq, current_hour)
    if not window or start_qtr_idx not in window:
        log.info("EV manual: not in cheapest %d-quarter window yet (starts %s, now=%d) — waiting",
                 len(window), window[0] if window else "—", start_qtr_idx)
        return False, soc_eq
    if plug != "off":
        log.warning("EV manual: cheapest window reached but plug=%s — not switching", plug)
        return False, soc_eq

    log.info("EV manual: cheapest window reached (now=%d) — plug ON, probing for power",
             start_qtr_idx)
    if ev_plug_on():
        _ev_probe_on_since = time.time()
    return False, soc_eq


def run_ev_charging(current_hour: int, start_qtr_idx: int,
                    prices: dict[int, float]) -> tuple[bool, Optional[float]]:
    global _ev_session_started, _ev_probe_on_since, _ev_probe_retry_after
    log.info("EV charge check...")

    manual_since = read_ev_manual_home(datetime.now())
    if manual_since is not None:
        return _run_ev_manual(current_hour, start_qtr_idx, prices, manual_since)

    at_home = ev_at_home()
    if at_home is False:
        plug_state = get_ev_plug_state()
        if plug_state == "on" and ev_plug_is_optimizer_controlled():
            log.info("EV: car not at home — turning plug OFF")
            set_ev_plug(False)
            set_ev_plug_control_flag(False)
        elif plug_state == "on":
            log.info("EV: car not at home, but plug controlled by HA/remote — skipping OFF")
        else:
            log.info("EV: car not at home — skipping charge")
        _ev_reset_session()
        return False, None
    if at_home is None:
        log.info("EV: location unknown — skipping location check")

    soc, charging_status, _ = read_bmw_state_mqtt()

    if soc is None and charging_status is None:
        log.warning("EV: MQTT read failed — plug unchanged")
        plug_state = get_ev_plug_state()
        return plug_state == "on", None

    plug_state = get_ev_plug_state()
    log.info("EV: SoC=%s%%  charging_status=%s  plug=%s",
             f"{soc:.0f}" if soc is not None else "?", charging_status, plug_state)

    # BMW reports done -> stop if optimizer controls the plug (car already stopped; no interrupt)
    if charging_status == "CHARGINGENDED":
        if plug_state == "on" and ev_plug_is_optimizer_controlled():
            log.info("EV: CHARGINGENDED — turning plug OFF")
            set_ev_plug(False)
            set_ev_plug_control_flag(False)
        elif plug_state == "on":
            log.info("EV: CHARGINGENDED, but plug controlled by HA/remote — skipping OFF")
        else:
            log.info("EV: CHARGINGENDED, plug already off")
        _ev_reset_session()
        return False, None   # car is done -> no EV load AND no forecast, even if SoC still reads stale

    # Near full -> no new cycle; if plug already on, let it run until CHARGINGENDED
    if soc is not None and soc >= BMW_SOC_START_THRESHOLD_PCT:
        if plug_state == "on":
            log.info("EV: SoC=%.0f%% >= %.0f%%, plug on — keeping on until CHARGINGENDED",
                     soc, BMW_SOC_START_THRESHOLD_PCT)
            return True, soc
        log.info("EV: SoC=%.0f%% >= %.0f%% threshold — no new cycle",
                 soc, BMW_SOC_START_THRESHOLD_PCT)
        return False, soc

    # Plug already on -> commit-or-hold via the probe tick; only report load when charging.
    if plug_state == "on":
        power_w = _ev_probe_tick(charging_status)
        if _ev_session_started:
            log.info("EV: charging (%.0fW, SoC=%.0f%%) — planning load, holding plug",
                     power_w or 0, soc or 0)
            return True, soc
        log.info("EV: plug on, probing (%.0fW, %s, SoC=%.0f%%) — no load planned yet",
                 power_w or 0, charging_status, soc or 0)
        return False, soc

    # Plug off from here on -> no active session
    _ev_session_started = False

    if soc is None:
        log.warning("EV: SoC unknown — plug unchanged")
        return False, None

    # Space out repeated failed probes
    if _ev_probe_retry_after is not None and time.time() < _ev_probe_retry_after:
        log.info("EV: waiting %.0fs before next probe attempt (SoC=%.0f%%)",
                 _ev_probe_retry_after - time.time(), soc)
        return False, soc

    # Only start when we are inside the cheapest run that reaches the target (the LP's window)
    window = ev_charge_window(start_qtr_idx, prices, soc, current_hour)
    if not window or start_qtr_idx not in window:
        log.info("EV: not in cheapest charge window yet (window starts %s, now=%d, SoC=%.0f%%) — waiting",
                 window[0] if window else "—", start_qtr_idx, soc)
        return False, soc

    # Plug unreachable in HA (e.g. Tuya offline) -> do not claim it; that left a stale ownership
    # mark all night on 2026-11-01 while the car charged on a plug HA could not see.
    if plug_state != "off":
        log.warning("EV: cheapest window reached but plug=%s — not switching", plug_state)
        return False, soc

    # In the cheapest window -> switch the socket on and start probing (power confirms next ticks)
    log.info("EV: cheapest window reached (SoC=%.0f%%, now=%d) — plug ON, probing for power",
             soc, start_qtr_idx)
    if ev_plug_on():
        _ev_probe_on_since = time.time()
    return False, soc


# ---------------------------------------------------------------------------
# 8.  MAIN
# ---------------------------------------------------------------------------

def rolling_replay(
    start_qtr: int,
    end_qtr: int,
    initial_soc_pct: float,
    optimise_kwargs: dict,
) -> list:
    """Rolling-horizon dry-run: mimic the real 15-min control loop on a past day.

    Each quarter: re-solve the LP from the live SoC (like a production run), take the
    CURRENT slot's planned action, advance the SoC by that one executed slot, then step
    forward. This is the realistic executed trajectory (MPC), which a single solve cannot
    reproduce. Analysis only - never writes to the DB.

    Both stores of energy have to move with the replay, not just the house battery. The car's
    SoC used to stay frozen at its midnight value for all 96 solves, so every solve was told
    the car still needed its full charge and kept picking the cheapest quarters for it. Taking
    slot 0 of each of those solves charged the car over and over: on 2026-07-23 the projection
    carried 16.1 kWh of EV load across 28 slots from 00:45 to 18:00, against the 7.1 kWh the
    car actually needed, and the phantom import put roughly 3 euro on the predicted line.
    """
    soc, cum = initial_soc_pct, 0.0
    okw      = dict(optimise_kwargs)          # local copy -- ev_soc advances per step
    ev_soc   = okw.pop("ev_soc", None)
    ev_total = 0.0
    results: list = []
    log.info("ROLL === rolling replay  qtr %d->%d  soc0=%.1f%%  ev_soc=%s ===",
             start_qtr, end_qtr, soc,
             f"{ev_soc:.0f}%" if ev_soc is not None else "n/a")
    for qtr in range(start_qtr, end_qtr):
        schedule, _ = optimise(start_qtr_idx=qtr, initial_soc_pct=soc, ev_soc=ev_soc, **okw)
        if not schedule:
            break
        s0 = schedule[0]
        action  = s0.action
        cost    = s0.cost_eur
        grid    = s0.grid_kwh
        new_soc = s0.soc_end_pct
        cum += cost
        results.append((s0.dt, action, s0.pv_kwh, s0.load_kwh, grid, cost))
        log.info("ROLL  %s  %-24s  soc %.1f->%.1f  cost %+.4f  cum %+.4f",
                 s0.dt.strftime("%m-%d %H:%M"), action, soc, new_soc, cost, cum)
        soc = new_soc
        # The car charges on its own schedule, whatever the battery was told to do.
        if ev_soc is not None and s0.ev_kwh > 0.0:
            ev_soc    = min(ev_soc + s0.ev_kwh / BMW_BATTERY_KWH * 100.0, BMW_TARGET_SOC_PCT)
            ev_total += s0.ev_kwh
    log.info("ROLL === done: %d slots, cum_cost=EUR %+.4f, end_soc=%.1f%%, ev_charged=%.2f kWh ===",
             end_qtr - start_qtr, cum, soc, ev_total)
    return results


def decide_soc_floor(current_pct, base_pct, taper_socs, hours_since_update):
    """Pure ratchet decision for the adaptive SoC floor.

    taper_socs = SoC values of recent vmin/vdelta taper events. We only raise when there was a taper
    at the BOTTOM (within SOC_FLOOR_PROX_PCT of the current floor) and the rate limiter allows it.
    Returns (new_floor, action) with action in {None, 'raise', 'cap'}. Down NEVER happens
    automatically (by hand after a calibration)."""
    if hours_since_update is not None and hours_since_update < SOC_FLOOR_MIN_INTERVAL_H:
        return current_pct, None
    at_floor = [s for s in taper_socs if s is not None and s <= current_pct + SOC_FLOOR_PROX_PCT]
    if not at_floor:
        return current_pct, None
    if current_pct >= SOC_FLOOR_CAP_PCT:
        return current_pct, 'cap'
    return min(SOC_FLOOR_CAP_PCT, current_pct + SOC_FLOOR_STEP_PCT), 'raise'


def apply_adaptive_floor(conn):
    """Read the adaptive SoC floor from the DB, ratchet it on a bottom taper, and return the
    (possibly raised) floor %. State in battery_soc_floor (1 row)."""
    import re as _re
    cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS battery_soc_floor (
        id TINYINT PRIMARY KEY, floor_pct FLOAT NOT NULL, base_pct FLOAT NOT NULL,
        updated_at DATETIME, reason VARCHAR(255)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
    cur.execute("INSERT IGNORE INTO battery_soc_floor (id,floor_pct,base_pct,updated_at,reason) "
                "VALUES (1,%s,%s,NOW(),'init')", (SOC_FLOOR_BASE_PCT, SOC_FLOOR_BASE_PCT))
    conn.commit()
    cur.execute("SELECT floor_pct, TIMESTAMPDIFF(MINUTE, updated_at, NOW())/60.0 FROM battery_soc_floor WHERE id=1")
    row = cur.fetchone()
    floor = float(row[0]); hrs = float(row[1]) if row[1] is not None else None
    cur.execute("""SELECT message FROM alert_latch
                   WHERE active=1 AND alert_key IN ('vmin_taper','vdelta_taper')
                   AND ts >= NOW() - INTERVAL 20 MINUTE""")
    socs = []
    for (msg,) in cur.fetchall():
        m = _re.search(r"soc[=\s]+([0-9.]+)", msg or "", _re.I)
        if m:
            socs.append(float(m.group(1)))
    new, action = decide_soc_floor(floor, SOC_FLOOR_BASE_PCT, socs, hrs)
    if action == 'raise':
        reason = f"bodem-taper bij SoC {min(socs):.1f}% -> vloer {floor:.0f}%->{new:.0f}%"
        cur.execute("UPDATE battery_soc_floor SET floor_pct=%s, updated_at=NOW(), reason=%s WHERE id=1", (new, reason))
        conn.commit()
        log.warning("Adaptieve SoC-vloer VERHOOGD: %s (reset handmatig na top-balancering)", reason)
        try:
            from common.battery_alert import alert_trigger
            alert_trigger('soc_floor_raised', reason + " — reset handmatig na top-balancering")
        except Exception as exc:
            log.warning("alert_trigger(soc_floor_raised) faalde: %s", exc)
        return new
    if action == 'cap':
        cur.execute("UPDATE battery_soc_floor SET updated_at=NOW(), reason=%s WHERE id=1",
                    (f"op cap {SOC_FLOOR_CAP_PCT:.0f}% en blijft taperen", ))
        conn.commit()
        log.warning("Adaptieve SoC-vloer op CAP %.0f%% terwijl de bodem nog tapert — top-balanceer / check cel #16", SOC_FLOOR_CAP_PCT)
        try:
            from common.battery_alert import alert_trigger
            alert_trigger('soc_floor_cap', f"SoC-vloer op cap {SOC_FLOOR_CAP_PCT:.0f}% en blijft taperen — top-balancering/service nodig")
        except Exception:
            pass
        return floor
    return floor


def _eur_or_na(v: Optional[float]) -> str:
    """'€+1.2345', or 'n/a' when there is no value (e.g. no fixed reference for the period)."""
    return "n/a" if v is None else f"€{v:.4f}"


# Stale SoC (2026-11-22): read_current_state() takes the newest SoC however old it is. On 2026-10-06
# read_seplos was silent for 6.7 h and every run planned from the 15:25 value. Planning goes on (there
# is no better SoC: the SPH's is a whole-percent guess), but it is logged and raised as an alert.
SOC_MAX_AGE_MIN = float(os.getenv("SOC_MAX_AGE_MIN", "30"))
SOC_STALE_KEY   = "soc_stale"
_soc_stale_latched: Optional[bool] = None     # None = not yet read from alert_latch


def soc_stale_step(ts: Optional[datetime], now: datetime, latched: bool,
                   max_age_min: float = SOC_MAX_AGE_MIN) -> tuple[Optional[float], Optional[str]]:
    """PURE: (age in minutes or None, action) for the SoC timestamp. action 'trigger' when the
    SoC turned stale, 'clear' when it is fresh again after an alert, else None. A missing
    timestamp counts as stale (no SoC at all)."""
    age = None if ts is None else (now - ts).total_seconds() / 60
    stale = age is None or age > max_age_min
    if stale and not latched:
        return age, "trigger"
    if not stale and latched:
        return age, "clear"
    return age, None


def check_soc_freshness(ts: Optional[datetime], now: datetime) -> None:
    """Warn when the SoC the plan starts from is old, and raise/clear the alert on the transition."""
    global _soc_stale_latched
    try:
        from common.battery_alert import alert_trigger, alert_clear, alert_active
        if _soc_stale_latched is None:
            _soc_stale_latched = alert_active(SOC_STALE_KEY)
        age, action = soc_stale_step(ts, now, _soc_stale_latched)
        if age is None or age > SOC_MAX_AGE_MIN:
            log.warning("SoC is %s old (limit %.0f min) — planning from a stale SoC; is read_seplos running?",
                        "unknown" if age is None else f"{age:.0f} min", SOC_MAX_AGE_MIN)
        if action == "trigger":
            alert_trigger(SOC_STALE_KEY, "Accu-SoC is al " + ("onbekend" if age is None else f"{age:.0f} min")
                          + " niet bijgewerkt — optimizer plant op een oude waarde (draait read_seplos?)")
            _soc_stale_latched = True
        elif action == "clear":
            alert_clear(SOC_STALE_KEY, f"Accu-SoC weer actueel ({age:.0f} min oud)")
            _soc_stale_latched = False
    except Exception as exc:
        log.warning("SoC freshness check failed: %s", exc)


def main(dry_run: bool = False, replay_at: Optional[datetime] = None, rolling_range: Optional[tuple] = None, snapshot_date: Optional[date] = None):
    global BAT_MIN_SOC_PCT, BAT_MIN_KWH, _SHADE_MASK
    log.info("=== Battery Optimizer LP %s start%s ===", WIP, "  [DRY-RUN]" if dry_run else "")

    now           = datetime.now()
    if rolling_range is not None:
        replay_at = rolling_range[0]   # reuse replay machinery for today/soc/dry_run
    if snapshot_date is not None:
        replay_at = datetime.combine(snapshot_date, datetime.min.time())  # full-day solve for backfill
    today         = now.date()
    current_hour  = now.hour
    start_qtr_idx = now.hour * 4 + now.minute // 15  # 0..95 within the day
    if replay_at is not None:
        dry_run       = True          # replay writes nothing to the DB
        today         = replay_at.date()
        start_qtr_idx = replay_at.hour * 4 + replay_at.minute // 15  # start at the given moment

    try:
        conn = get_db()
    except Exception as exc:
        log.error("Cannot connect to MariaDB: %s", exc)
        sys.exit(1)

    load_tariffs_from_db(conn)

    # Adaptive SoC floor (live only, not in replay/snapshot): ratchet up on bottom tapers; reset the
    # LP floor globals before optimise() reads them.
    if replay_at is None and snapshot_date is None:
        BAT_MIN_SOC_PCT = apply_adaptive_floor(conn)
        BAT_MIN_KWH = BAT_CAPACITY_KWH * BAT_MIN_SOC_PCT / 100.0
        log.info("SoC-vloer actief: %.1f%% (basis %.1f%%, cap %.1f%%)", BAT_MIN_SOC_PCT, SOC_FLOOR_BASE_PCT, SOC_FLOOR_CAP_PCT)

    state   = read_current_state(conn)
    if replay_at is None and snapshot_date is None:
        check_soc_freshness(state.get("ts"), now)
    soc_pct = state.get("seplos_soc_pct")
    if not soc_pct or soc_pct < 5.0:
        log.warning("Invalid SOC reading (%.1f) — using fallback 50%%", soc_pct or 0)
        soc_pct = 50.0
    if replay_at is not None:
        _sc = conn.cursor()
        _sc.execute("SELECT AVG(seplos_soc_pct) FROM energy WHERE ts>=%s AND ts<%s",
                    (replay_at, replay_at + timedelta(minutes=15)))
        _r = _sc.fetchone()[0]; _sc.close()
        if _r: soc_pct = float(_r)
        log.info("REPLAY: initial SoC %.1f%% at %s (actual)", soc_pct, replay_at)
    log.info("Current SoC: %.1f%%", soc_pct)

    prices    = fetch_all_prices(today)
    _tomorrow = today + timedelta(days=1)
    backfill_prices_from_db(conn, prices, today, _tomorrow)
    store_day_prices_to_db(conn, {q: v for q, v in prices.items() if q < 96}, today)
    store_day_prices_to_db(conn, {q - 96: v for q, v in prices.items() if q >= 96}, _tomorrow)
    fetch_store_gas_price(conn, today)
    fetch_store_gas_price(conn, _tomorrow)
    radiation, ref_temp_by_hour = fetch_weather()

    if dry_run:
        log.info("DRY-RUN: EV plug check skipped")
        ev_is_charging, ev_soc = False, None
        if replay_at is not None:
            # A replay must start from the car the day actually had, the same way the house
            # battery already does above. Leaving it None backfills a day with no car at all,
            # which is just the opposite error: on 2026-07-23 the car really drew 7.1 kWh.
            ev_soc = read_ev_soc_at(conn, replay_at)
            log.info("REPLAY: initial EV SoC %s at %s (actual)",
                     f"{ev_soc:.0f}%" if ev_soc is not None else "unknown", replay_at)
        ev_soc_real = ev_soc
    else:
        # start_qtr_idx gates the probe to the same cheapest window the LP schedules the load in
        ev_is_charging, ev_soc = run_ev_charging(current_hour, start_qtr_idx, prices)
        ev_soc_real = ev_soc    # keep the real SoC for the forecast display (LP goes weightless below)
        if not ev_is_charging:
            ev_soc = None   # budget EV load in the LP only once charging is confirmed (power>1000W)
    if ev_is_charging:
        log.info("EV is charging — included in LP load profile")

    base_load    = read_avg_consumption(conn)
    load_prof    = build_load_profile(conn, base_load)
    hp_prof      = build_hp_profile(conn)       # heat pump share of load_prof, for display only
    inday_factor = compute_inday_load_factor(conn, load_prof, now)
    cooling_facs = compute_cooling_factors(conn, load_prof, now, radiation)  # begrensd; {} = temp-blind
    nowcast_pv   = load_nowcast_overlay(conn, now)  # fresh KNMI nowcast for the 0-4 h PV overlay
    _SHADE_MASK  = load_shade_mask(conn, now, refit=(replay_at is None and snapshot_date is None and not dry_run))
    wp_plan      = load_wp_plan(conn, now) if replay_at is None else {}   # live heat pump plan, not in replays

    mode = "DYNAMIC_PRICE"
    log.info("Optimizer mode: %s", mode)

    log.info("PV curtailment: %s", "enabled" if PV_CURTAIL_ENABLED else "disabled")

    okw_base = dict(prices=prices, radiation=radiation, load_profile=load_prof, today=today,
                    mode=mode, ev_soc=ev_soc, ref_temp_by_hour=ref_temp_by_hour,
                    inday_load_factor=inday_factor, cooling_factors=cooling_facs,
                    nowcast_pv=nowcast_pv, hp_profile=hp_prof,
                    # The predicted line (rolling snapshot) must see the planned heat pump too: without
                    # it the snapshot kept the 14-day historical WP share, 36 kWh of load on 2026-11-19
                    # against 26 with the plan, ~3 euro too high on the dashboard.
                    wp_plan=wp_plan, ev_charging_now=ev_is_charging)

    if rolling_range is not None:
        end_q = round((rolling_range[1] - datetime.combine(today, datetime.min.time())).total_seconds() / 900)
        rolling_replay(
            start_qtr       = start_qtr_idx,
            end_qtr         = end_q,
            initial_soc_pct = soc_pct,
            optimise_kwargs = {**okw_base, "replay_date": today},
        )
        conn.close()
        return

    schedule, solver_status = optimise(
        start_qtr_idx    = start_qtr_idx,
        prices           = prices,
        radiation        = radiation,
        load_profile     = load_prof,
        initial_soc_pct  = soc_pct,
        today            = today,
        mode             = mode,
        ev_soc           = ev_soc,
        ref_temp_by_hour = ref_temp_by_hour,
        inday_load_factor = inday_factor,
        cooling_factors   = cooling_facs,
        replay_date       = replay_at.date() if replay_at else None,
        nowcast_pv        = nowcast_pv,
        hp_profile        = hp_prof,
        wp_plan           = wp_plan,
        ev_charging_now   = ev_is_charging,
    )

    if not schedule:
        log.warning("Empty schedule – nothing to do")
        conn.close()
        return

    _verify_schedule_balance(schedule)

    if snapshot_date is not None:
        # Rebuild the predicted line from the forecast the day was actually planned with,
        # not from the corrections that arrived during it — see the replay_forecast note in
        # optimise(). Without this a backfilled day quietly outperforms a live one.
        store_rolling_predicted_snapshot(conn, snapshot_date, soc_pct,
                                         {**okw_base, "replay_date": snapshot_date,
                                          "replay_forecast": "snapshot"}, overwrite=True)
        conn.close()
        return

    total_cost    = sum(s.cost_eur for s in schedule)
    total_curtail = sum(s.pv_curtail_kwh for s in schedule)
    log.info("Schedule: %d quarter slots  total_cost=€%.4f  pv_curtailed=%.3f kWh",
             len(schedule), total_cost, total_curtail)

    next_slot = schedule[0]
    for s in schedule[:8]:  # show first 2 hours (8 quarters)
        curtail_str = f"  curtail={s.pv_curtail_kwh:.3f}kWh" if s.pv_curtail_kwh >= PV_CURTAIL_MIN_KWH else ""
        log.info("  %s  %-24s  spot=%.4f  all-in=%.4f  charge_kw=%.2f  "
                 "pv=%.3f  soc=%.0f→%.0f%%  grid=%+.3f kWh  cost=€%.4f%s",
                 s.dt.strftime("%d %H:%M"), s.action,
                 s.price_eur_kwh, s.import_price(), s.charge_kw,
                 s.pv_kwh,
                 s.soc_start_pct, s.soc_end_pct,
                 s.grid_kwh, s.cost_eur, curtail_str)

    log.info("Next slot: action=%s  %s  all-in=%.4f €/kWh  SoC %.0f→%.0f%%",
             next_slot.action, next_slot.dt.strftime("%Y-%m-%d %H:%M"),
             next_slot.import_price(), next_slot.soc_start_pct, next_slot.soc_end_pct)

    sim_results = simulate_and_report(schedule)

    if dry_run:
        log.info("DRY-RUN: DB writes skipped (schedule, applied, simulation)")
        _print_full_schedule(schedule)
    else:
        # Forecast-only: stamp the intended charge window into ev_kwh so the dashboard shows WHEN
        # a charge is planned, without weighting the plan. optimise() and simulate_and_report() ran
        # with ev_soc=None (weightless), so grid/cost/battery are untouched; here we only fill the
        # display column. Once a session is actually charging, ev_soc is passed through and counted
        # above, and this branch is skipped.
        if (not ev_is_charging and ev_soc_real is not None
                and ev_soc_real < BMW_SOC_START_THRESHOLD_PCT):
            _win = ev_charge_window(start_qtr_idx, prices, ev_soc_real, current_hour, len(schedule))
            if _win:
                _ev_slot = BMW_CHARGE_POWER_KW * SLOT_H
                _wset    = set(_win)
                for _t, _s in enumerate(schedule):
                    if start_qtr_idx + _t in _wset:
                        _s.ev_kwh = -_ev_slot   # NEGATIVE = forecast (display only), so it is
                                                # distinguishable from a real committed charge
                                                # (positive) and never confused for one when clearing.
                log.info("EV forecast: planned start %s, %d qtr(s), %.2f kWh (display only)",
                         schedule[_win[0] - start_qtr_idx].dt.strftime("%d %H:%M"),
                         len(_win), len(_win) * _ev_slot)
        write_schedule_to_db(conn, schedule, solver_status)
        mark_slot_applied(conn, next_slot.dt)
        write_simulation_to_db(conn, sim_results)
        store_rolling_predicted_snapshot(conn, today, soc_pct,
                                         {**okw_base, "replay_date": None}, overwrite=False)

    conn.close()
    log.info("=== Battery Optimizer LP %s done%s  cost=€%.4f  saving_vs_baseline=€%.4f  "
             "saving_vs_fixed=%s  pv_curtailed=%.2f kWh ===",
             WIP, "  [DRY-RUN]" if dry_run else "",
             sim_results["a_cost"], sim_results["saving_vs_baseline"],
             _eur_or_na(sim_results["saving_dynamic_vs_fixed"]), sim_results["pv_curtailed"])


def _print_full_schedule(schedule: list[HourSlot]) -> None:
    print("\n── Full schedule (dry-run) ────────────────────────────────────────────────")
    print(f"{'Slot':<13} {'Action':<24} {'Spot':>7} {'All-in':>7} {'PV':>6} {'Curtail':>7} "
          f"{'Load':>6} {'SoC%':>9} {'Grid':>7} {'Cost':>8}")
    for s in schedule:
        curtail = f"{s.pv_curtail_kwh:.3f}" if s.pv_curtail_kwh >= PV_CURTAIL_MIN_KWH else "   —  "
        print(f"{s.dt.strftime('%d %H:%M'):<13} {s.action:<24} "
              f"{s.price_eur_kwh:>7.4f} {s.import_price():>7.4f} "
              f"{s.pv_kwh:>6.3f} {curtail:>7} "
              f"{s.load_kwh:>6.3f} "
              f"{s.soc_start_pct:>4.0f}→{s.soc_end_pct:<4.0f} "
              f"{s.grid_kwh:>+7.3f} {s.cost_eur:>8.4f}")
    print("───────────────────────────────────────────────────────────────────────────\n")


def _sleep_until_next_quarter():
    """Sleep until the next 15-min boundary. Poll EV plug every 60s."""
    EV_POLL_INTERVAL_S = 60
    now        = datetime.now()
    qtr_min    = (now.minute // 15) * 15 + 15
    if qtr_min >= 60:
        next_qtr = (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    else:
        next_qtr = now.replace(minute=qtr_min, second=0, microsecond=0)
    deadline = next_qtr.timestamp()
    log.info("Sleeping until %s (EV poll every %ds)", next_qtr.strftime("%H:%M:%S"), EV_POLL_INTERVAL_S)

    while time.time() < deadline:
        remaining = deadline - time.time()
        time.sleep(min(EV_POLL_INTERVAL_S, max(1, remaining)))

        plug_state = get_ev_plug_state()
        if plug_state != "on":
            continue

        if read_ev_manual_home(datetime.now()) is not None:
            power_w, _ = _ev_manual_plug_on_tick()
            log.info("EV poll (manual): %.0fW %s", power_w or 0,
                     "charging" if _ev_session_started else "probing/idle")
            continue

        soc, charging_status, _ = read_bmw_state_mqtt()

        if charging_status == "CHARGINGENDED":
            if ev_plug_is_optimizer_controlled():
                log.info("EV poll: CHARGINGENDED — turning plug OFF")
                set_ev_plug(False)
                set_ev_plug_control_flag(False)
            else:
                log.info("EV poll: CHARGINGENDED, but plug controlled by HA/remote — skipping OFF")
            _ev_reset_session()
            continue

        # Commit the session once power flows, or abandon an idle probe -- but never interrupt a
        # committed/initialising session (that belt-and-suspenders lives in _ev_probe_tick).
        power_w = _ev_probe_tick(charging_status)
        log.info("EV poll: SoC=%s%% %.0fW %s",
                 f"{soc:.0f}" if soc is not None else "?", power_w or 0,
                 "charging" if _ev_session_started else "probing")


if __name__ == "__main__":
    _dry_run = "--dry-run" in sys.argv
    _replay  = None
    for _i, _a in enumerate(sys.argv):
        if _a == "--replay" and _i + 1 < len(sys.argv):
            _rv = sys.argv[_i + 1]
            _replay = datetime.fromisoformat(_rv if "T" in _rv else _rv + "T00:00")
    _rolling = None
    for _i, _a in enumerate(sys.argv):
        if _a == "--rolling-replay" and _i + 2 < len(sys.argv):
            _rs, _re = sys.argv[_i + 1], sys.argv[_i + 2]
            _rolling = (datetime.fromisoformat(_rs if "T" in _rs else _rs + "T00:00"),
                        datetime.fromisoformat(_re if "T" in _re else _re + "T00:00"))
    _snapshot = None
    for _i, _a in enumerate(sys.argv):
        if _a == "--snapshot" and _i + 1 < len(sys.argv):
            _snapshot = date.fromisoformat(sys.argv[_i + 1])

    log.info("=== Battery Optimizer LP %s self-scheduling loop started%s ===",
             WIP, "  [DRY-RUN]" if _dry_run else "")
    log.info("%s: PV curtailment %s",
             WIP, "ENABLED" if PV_CURTAIL_ENABLED else "disabled")

    log.info("%s: PV estimate via KNMI GTI (PANEL_PR_GTI=%.2f)  fallback=OM GHI (PANEL_EFF_CAL=%.2f)",
             WIP, PANEL_PR_GTI, PANEL_EFF_CAL)

    if _snapshot is not None:
        log.info("=== SNAPSHOT backfill for %s ===", _snapshot)
        main(snapshot_date=_snapshot)
    elif _rolling is not None:
        log.info("=== ROLLING REPLAY: %s -> %s (no DB writes) ===", _rolling[0], _rolling[1])
        main(rolling_range=_rolling)
    elif _replay is not None:
        log.info("=== REPLAY: historical dry-run for %s (no DB writes) ===", _replay)
        main(replay_at=_replay)
    elif _dry_run:
        # Single run and exit — not production mode
        main(dry_run=True)
    else:
        while True:
            try:
                main()
            except Exception as exc:
                log.error("main() raised: %s — will retry next quarter", exc, exc_info=True)
            _sleep_until_next_quarter()
