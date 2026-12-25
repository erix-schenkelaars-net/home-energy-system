#!/usr/bin/env python3
"""
test_battery_optimizer_pub.py
==============================
Scenario tests + unit tests for battery_optimizer_LP_quarter.py.

Run with:  python -m pytest test_battery_optimizer_pub.py -v
           python -m pytest test_battery_optimizer_pub.py -v --cov=battery_optimizer_LP_quarter --cov-report=term-missing

The LP optimizer is called with mocked data — no DB, no real API, no solar API.
Quarter-hour slots: start_hour * 4 = start_qtr_idx.
"""

import contextlib
import os
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

# ─────────────────────────────────────────────────────────────────────────────
# 1.  Inject env-vars
# ─────────────────────────────────────────────────────────────────────────────
os.environ.update({
    "DB_HOST":        "localhost",
    "DB_USER":        "test_user",
    "DB_PASSWORD":    "test_pass",
    "DB_NAME":        "test_db",
    "DB_TABLE":       "test_table",
    "SYSTEM_LAT":     "52.0",
    "SYSTEM_LON":     "5.0",
    "BMW_HOME_LAT":   "52.0",
    "BMW_HOME_LON":   "5.0",
    "MQTT_BROKER":    "localhost",
    "MQTT_USERNAME":  "",
    "MQTT_PASSWORD":  "",
    "HA_URL":         "http://localhost:8123",
    "HA_TOKEN":       "test_token",
    "BMW_VIN":        "TEST_VIN",
    "BMW_USERNAME":   "test@example.com",
    "BMW_PASSWORD":   "test_pass",
})

# ─────────────────────────────────────────────────────────────────────────────
# 2.  Stub heavy packages
# ─────────────────────────────────────────────────────────────────────────────
from unittest.mock import MagicMock, patch
for _mod_name in (
    "mysql", "mysql.connector",
    "paho", "paho.mqtt", "paho.mqtt.client", "paho.mqtt.publish",
    "dotenv",
    "requests",
    "anthropic",
    "bimmer_connected",
    "bimmer_connected.account",
    "bimmer_connected.models.vehicle",
):
    sys.modules.setdefault(_mod_name, MagicMock())

# ─────────────────────────────────────────────────────────────────────────────
# 3.  Import module directly so pytest-cov can track coverage
# ─────────────────────────────────────────────────────────────────────────────
import logging
logging.disable(logging.CRITICAL)

_here = str(Path(__file__).resolve().parent)
if _here not in sys.path:
    sys.path.insert(0, _here)

import battery_optimizer_LP_quarter as mod  # noqa: E402

logging.disable(logging.NOTSET)
logging.getLogger("battery_optimizer_LP_quarter").setLevel(logging.CRITICAL)

# ─────────────────────────────────────────────────────────────────────────────
# 4.  Test fixtures
# ─────────────────────────────────────────────────────────────────────────────
TODAY    = date(2026, 5, 8)
TOMORROW = TODAY + timedelta(days=1)

# Realistic May clear-sky profile (kWh/h, 6.24 kWp Eindhoven)
_MAY_CS_H = {
     5: 0.04,  6: 0.18,  7: 0.48,  8: 0.95,  9: 1.50,
    10: 2.05, 11: 2.55, 12: 2.90, 13: 3.00, 14: 2.85,
    15: 2.50, 16: 1.95, 17: 1.35, 18: 0.78, 19: 0.35,
    20: 0.10, 21: 0.02,
}
mod._CLEARSKY_PROFILE = {128: _MAY_CS_H, 129: _MAY_CS_H}  # doy 128 = 8 May

_CS_GHI = {
     5:  50,  6: 160,  7: 360,  8: 580,  9: 730,
    10: 840, 11: 920, 12: 960, 13: 970, 14: 940,
    15: 880, 16: 790, 17: 670, 18: 520, 19: 360,
    20: 185, 21:  65,
}

LOAD_NORM = {h: 0.40 for h in range(24)}           # 400 W base load
LOAD_HIGH = {h: (0.90 if 6 <= h <= 22 else 0.50)   # heat pump active
             for h in range(24)}
REF_TEMP  = {h: 10.0 for h in range(24)}


def _build_radiation(cloud_today, cloud_tomorrow=None, temp=12.0, use_knmi=True):
    if cloud_tomorrow is None:
        cloud_tomorrow = cloud_today
    r = {}
    for d, cloud_d in [(TODAY, cloud_today), (TOMORROW, cloud_tomorrow)]:
        ds = d.strftime("%Y-%m-%d")
        for h in range(24):
            key   = f"{ds}T{h:02d}:00"
            cloud = cloud_d.get(h, 0.0)
            ghi_c = _CS_GHI.get(h, 0.0)
            ratio = max(0.0, 1.0 - 0.85 * cloud / 100.0) if ghi_c > 0 else 0.0
            r.setdefault(key, {})["temp_c"] = temp
            if use_knmi:
                r[key]["cloud"] = cloud
            nkey = (f"{ds}T{h+1:02d}:00" if h < 23
                    else f"{(d + timedelta(days=1)).strftime('%Y-%m-%d')}T00:00")
            r.setdefault(nkey, {})
            om_ghi = ghi_c * ratio
            r[nkey]["direct"]  = r[nkey].get("direct",  0.0) + om_ghi * 0.85
            r[nkey]["diffuse"] = r[nkey].get("diffuse", 0.0) + om_ghi * 0.15
    return r


def cloud_flat(pct):
    return {h: pct for h in range(24)}


def cloud_profile(lst):
    return {h: v for h, v in enumerate(lst)}


def prices_make(base=0.22, cheap=0.13, peak=0.33,
                cheap_h=None, peak_h=None, overrides=None):
    if cheap_h is None: cheap_h = [2, 3, 4, 5]
    if peak_h  is None: peak_h  = [17, 18, 19, 20]
    p = {}
    # LP uses quarter-hour slots: idx 0 = 00:00, idx 4 = 01:00, idx 12 = 03:00, etc.
    # Cover the full 2-day (192-slot) horizon so cheap/peak hours map to the right time.
    for idx in range(192):
        h = (idx // 4) % 24  # hour-of-day from quarter-slot index
        if h in cheap_h:
            p[idx] = cheap
        elif h in peak_h:
            p[idx] = peak
        else:
            p[idx] = base
    if overrides:
        p.update(overrides)
    return p


def run_scenario(soc, rad, prices, ev_soc=None, start_h=0,
                 mode="DYNAMIC_PRICE", load=None):
    if load is None:
        load = LOAD_NORM
    return mod.optimise(
        start_qtr_idx    = start_h * 4,   # quarter-hour index
        prices           = prices,
        radiation        = rad,
        load_profile     = load,
        initial_soc_pct  = soc,
        today            = TODAY,
        mode             = mode,
        ev_soc           = ev_soc,
        ref_temp_by_hour = REF_TEMP,
    )


def _stats(slots):
    total_pv   = sum(s.pv_kwh   for s in slots)
    total_grid = sum(s.grid_kwh for s in slots)
    total_cost = sum(s.cost_eur for s in slots)
    total_ev   = sum(s.ev_kwh   for s in slots)
    acts       = set(s.action   for s in slots)
    min_soc    = min(s.soc_start_pct for s in slots)
    max_soc    = max(s.soc_end_pct   for s in slots)
    return total_pv, total_grid, total_cost, total_ev, min_soc, max_soc, acts


# ─────────────────────────────────────────────────────────────────────────────
# Helper: each scenario is run once in setUpClass and results shared
# ─────────────────────────────────────────────────────────────────────────────
class _ScenarioBase(unittest.TestCase):
    slots = None
    st    = None

    @classmethod
    def _run(cls, **kwargs):
        cls.slots, cls.st = run_scenario(**kwargs)
        cls.pv, cls.grid, cls.cost, cls.ev, cls.min_soc, cls.max_soc, cls.acts = _stats(cls.slots)


# ══════════════════════════════════════════════════════════════════════════════
# S01: Sunny day, low battery (25%), no EV
# ══════════════════════════════════════════════════════════════════════════════
class TestS01SunnyLowSoc(_ScenarioBase):

    @classmethod
    def setUpClass(cls):
        cls._run(soc=25.0, rad=_build_radiation(cloud_flat(8)),
                 prices=prices_make())

    def test_solver_ok(self):
        self.assertEqual(self.st, "OK")

    def test_soc_never_below_minimum(self):
        self.assertGreaterEqual(self.min_soc, mod.BAT_MIN_SOC_PCT)

    def test_soc_never_above_maximum(self):
        self.assertLessEqual(self.max_soc, mod.BAT_MAX_SOC_PCT)

    def test_at_least_one_charge_action(self):
        self.assertTrue(any("CHARGE" in a for a in self.acts))

    def test_pv_production_significant(self):
        self.assertGreater(self.pv, 15.0)

    def test_soc_increases(self):
        self.assertGreater(self.max_soc, 25.0)


# ══════════════════════════════════════════════════════════════════════════════
# S02: Fully cloudy day (100%), half battery (50%), no EV
# ══════════════════════════════════════════════════════════════════════════════
class TestS02CloudyHalfSoc(_ScenarioBase):

    @classmethod
    def setUpClass(cls):
        cls._run(soc=50.0, rad=_build_radiation(cloud_flat(100)),
                 prices=prices_make())

    def test_solver_ok(self):
        self.assertEqual(self.st, "OK")

    def test_soc_never_below_minimum(self):
        self.assertGreaterEqual(self.min_soc, mod.BAT_MIN_SOC_PCT)

    def test_soc_never_above_maximum(self):
        self.assertLessEqual(self.max_soc, mod.BAT_MAX_SOC_PCT)

    def test_pv_low_when_cloudy(self):
        # OM fallback gives ~15% radiation even at 100% cloud over 48h
        self.assertLess(self.pv, 16.0)

    def test_grid_or_pv_covers_load(self):
        # When fully cloudy, optimizer must cover load somehow (not just sit empty)
        self.assertGreater(len(self.slots), 0)


# ══════════════════════════════════════════════════════════════════════════════
# S03: Sunny day, nearly full battery (87%), start at 10:00
# ══════════════════════════════════════════════════════════════════════════════
class TestS03NearlyFullSoc(_ScenarioBase):

    @classmethod
    def setUpClass(cls):
        cls._run(soc=87.0, rad=_build_radiation(cloud_flat(5)),
                 prices=prices_make(base=0.22, cheap=0.21, peak=0.25),
                 start_h=10)

    def test_solver_ok(self):
        self.assertEqual(self.st, "OK")

    def test_soc_never_exceeds_maximum(self):
        self.assertLessEqual(self.max_soc, mod.BAT_MAX_SOC_PCT)

    def test_pv_significant(self):
        self.assertGreater(self.pv, 10.0)


# ══════════════════════════════════════════════════════════════════════════════
# S04: Mixed cloud cover, 60% SoC
# ══════════════════════════════════════════════════════════════════════════════
class TestS04MixedCloud(_ScenarioBase):

    @classmethod
    def setUpClass(cls):
        mixed = cloud_profile([
            0, 0, 0, 0, 0, 0, 90, 90, 20, 20, 70, 70,
            15, 15, 60, 60, 80, 80, 70, 70, 0, 0, 0, 0,
        ])
        cls._run(soc=60.0, rad=_build_radiation(mixed), prices=prices_make())

    def test_solver_ok(self):
        self.assertEqual(self.st, "OK")

    def test_soc_constraints_respected(self):
        self.assertGreaterEqual(self.min_soc, mod.BAT_MIN_SOC_PCT)
        self.assertLessEqual(self.max_soc, mod.BAT_MAX_SOC_PCT)

    def test_pv_in_plausible_range_48h(self):
        self.assertGreater(self.pv, 8.0)
        self.assertLess(self.pv, 50.0)


# ══════════════════════════════════════════════════════════════════════════════
# S05: Night start (22:00), EV home (30%), very low SoC (22%)
# ══════════════════════════════════════════════════════════════════════════════
class TestS05NightEvLowSoc(_ScenarioBase):

    @classmethod
    def setUpClass(cls):
        cls._run(soc=22.0, rad=_build_radiation(cloud_flat(100)),
                 prices=prices_make(cheap_h=[2, 3, 4, 5]),
                 ev_soc=30.0, start_h=22)

    def test_solver_ok(self):
        self.assertEqual(self.st, "OK")

    def test_soc_constraints_respected(self):
        self.assertGreaterEqual(self.min_soc, mod.BAT_MIN_SOC_PCT)
        self.assertLessEqual(self.max_soc, mod.BAT_MAX_SOC_PCT)

    def test_ev_charged(self):
        self.assertGreater(self.ev, 0.5)

    def test_charge_action_present(self):
        self.assertTrue(any("CHARGE" in a for a in self.acts))

    def test_charged_in_overnight_hours(self):
        # LP may spread cheap charging across any overnight hour (0-7 both nights)
        night_charge = [s for s in self.slots
                        if s.dt.hour in range(0, 8) and s.charge_kw > 0.1]
        self.assertGreater(len(night_charge), 0, "Expected overnight charging with low SoC and EV")


# ══════════════════════════════════════════════════════════════════════════════
# S06: EV nearly full (96%), half SoC (55%)
# ══════════════════════════════════════════════════════════════════════════════
class TestS06EvNearlyFull(_ScenarioBase):

    @classmethod
    def setUpClass(cls):
        cls._run(soc=55.0, rad=_build_radiation(cloud_flat(40)),
                 prices=prices_make(), ev_soc=96.0)

    def test_solver_ok(self):
        self.assertEqual(self.st, "OK")

    def test_soc_never_below_minimum(self):
        self.assertGreaterEqual(self.min_soc, mod.BAT_MIN_SOC_PCT)

    def test_ev_barely_charged(self):
        self.assertLess(self.ev, mod.BMW_CHARGE_POWER_KW * 1.1)


# ══════════════════════════════════════════════════════════════════════════════
# S07: Sunny + EV home (40%) + low SoC (25%)
# ══════════════════════════════════════════════════════════════════════════════
class TestS07SunnyEvHome(_ScenarioBase):

    @classmethod
    def setUpClass(cls):
        cls._run(soc=25.0, rad=_build_radiation(cloud_flat(10)),
                 prices=prices_make(), ev_soc=40.0)

    def test_solver_ok(self):
        self.assertEqual(self.st, "OK")

    def test_soc_constraints_respected(self):
        self.assertGreaterEqual(self.min_soc, mod.BAT_MIN_SOC_PCT)
        self.assertLessEqual(self.max_soc, mod.BAT_MAX_SOC_PCT)

    def test_ev_charged_significantly(self):
        self.assertGreater(self.ev, 2.0)

    def test_battery_also_charged(self):
        self.assertGreater(self.max_soc, 50.0)

    def test_pv_significant(self):
        self.assertGreater(self.pv, 10.0)


# ══════════════════════════════════════════════════════════════════════════════
# S08: High evening price (€0.40), 80% SoC — DYNAMIC_PRICE
# ══════════════════════════════════════════════════════════════════════════════
class TestS08EveningPeakDynamic(_ScenarioBase):

    @classmethod
    def setUpClass(cls):
        cls._run(soc=80.0, rad=_build_radiation(cloud_flat(100)),
                 prices=prices_make(base=0.22, cheap=0.05, peak=0.40,
                                    cheap_h=[2, 3, 4, 5], peak_h=[17, 18, 19, 20]),
                 mode="DYNAMIC_PRICE")

    def test_solver_ok(self):
        self.assertEqual(self.st, "OK")

    def test_soc_constraints_respected(self):
        self.assertGreaterEqual(self.min_soc, mod.BAT_MIN_SOC_PCT)
        self.assertLessEqual(self.max_soc, mod.BAT_MAX_SOC_PCT)

    def test_charged_in_cheap_hours(self):
        cheap_charge = [s for s in self.slots
                        if s.dt.hour in [2, 3, 4, 5] and "CHARGE" in s.action]
        self.assertGreater(len(cheap_charge), 0)

    def test_low_grid_draw_during_peak_hours(self):
        peak_slots = [s for s in self.slots
                      if s.dt.hour in [17, 18, 19, 20] and s.dt.date() == TODAY]
        if peak_slots:
            avg_grid = sum(s.grid_kwh for s in peak_slots) / len(peak_slots)
            self.assertLess(avg_grid, 0.30)


# ══════════════════════════════════════════════════════════════════════════════
# S09: Negative spot price (€-0.20) at night, 40% SoC
# ══════════════════════════════════════════════════════════════════════════════
class TestS09NegativePrice(_ScenarioBase):

    @classmethod
    def setUpClass(cls):
        cls._run(soc=40.0, rad=_build_radiation(cloud_flat(100)),
                 prices=prices_make(cheap=-0.20, cheap_h=[3, 4, 5]))

    def test_solver_ok(self):
        self.assertEqual(self.st, "OK")

    def test_soc_constraints_respected(self):
        self.assertGreaterEqual(self.min_soc, mod.BAT_MIN_SOC_PCT)
        self.assertLessEqual(self.max_soc, mod.BAT_MAX_SOC_PCT)

    def test_charges_at_negative_price(self):
        # DYNAMIC_PRICE mode: check any charging happens
        charge_slots = [s for s in self.slots if "CHARGE" in s.action]
        self.assertGreater(len(charge_slots), 0, "LP should charge at negative all-in price")

    def test_significant_charge_at_negative_price(self):
        neg_slots = [s for s in self.slots
                     if s.dt.hour in [3, 4, 5] and "CHARGE" in s.action]
        if neg_slots:
            total_kw = sum(s.charge_kw for s in neg_slots)
            self.assertGreater(total_kw, mod.BAT_MIN_CHARGE_KW * len(neg_slots) * 0.5)


# ══════════════════════════════════════════════════════════════════════════════
# S10: Minimum SoC (20%) + expensive prices — DYNAMIC_PRICE
# ══════════════════════════════════════════════════════════════════════════════
class TestS10MinimumSoc(_ScenarioBase):

    @classmethod
    def setUpClass(cls):
        cls._run(soc=20.0, rad=_build_radiation(cloud_flat(100)),
                 prices=prices_make(base=0.40, cheap=0.38, peak=0.45),
                 mode="DYNAMIC_PRICE")

    def test_solver_ok(self):
        self.assertEqual(self.st, "OK")

    def test_soc_hard_floor_respected(self):
        self.assertGreaterEqual(self.min_soc, mod.BAT_MIN_SOC_PCT,
                                "HARD constraint: SoC must never go below minimum")

    def test_actual_discharge_below_minimum_impossible(self):
        # LP may label slots as DISCHARGE but SoC constraint prevents actual discharge
        # Verify no slot's soc_end drops below the hard floor
        violations = [s for s in self.slots if s.soc_end_pct < mod.BAT_MIN_SOC_PCT - 0.1]
        self.assertEqual(violations, [], "SoC must never drop below hard minimum even if action=DISCHARGE")

    def test_all_slot_soc_ends_above_minimum(self):
        violations = [s for s in self.slots if s.soc_end_pct < mod.BAT_MIN_SOC_PCT]
        self.assertEqual(violations, [])


# ══════════════════════════════════════════════════════════════════════════════
# S11: Maximum SoC (89.5%) + cheap prices
# ══════════════════════════════════════════════════════════════════════════════
class TestS11MaximumSoc(_ScenarioBase):

    @classmethod
    def setUpClass(cls):
        cls._run(soc=89.5, rad=_build_radiation(cloud_flat(100)),
                 prices=prices_make(base=0.10, cheap=0.08, peak=0.15))

    def test_solver_ok(self):
        self.assertEqual(self.st, "OK")

    def test_soc_hard_ceiling_respected(self):
        self.assertLessEqual(self.max_soc, mod.BAT_MAX_SOC_PCT + 0.1,
                             "HARD constraint: SoC must never exceed maximum")

    def test_all_slot_soc_ends_within_ceiling(self):
        violations = [s for s in self.slots
                      if s.soc_end_pct > mod.BAT_MAX_SOC_PCT + 0.1]
        self.assertEqual(violations, [])


# ══════════════════════════════════════════════════════════════════════════════
# S12: MILP infeasibility regression — full battery + EV at night
# ══════════════════════════════════════════════════════════════════════════════
class TestS12MilpFeasibility(_ScenarioBase):

    @classmethod
    def setUpClass(cls):
        cls._run(soc=89.0, rad=_build_radiation(cloud_flat(100)),
                 prices=prices_make(base=0.30, cheap=0.29, peak=0.35),
                 ev_soc=20.0, start_h=22)

    def test_solver_ok_not_failed(self):
        self.assertEqual(self.st, "OK",
                         "Infeasibility regression: solver must not return MILP_FAILED")

    def test_soc_constraints_respected(self):
        self.assertGreaterEqual(self.min_soc, mod.BAT_MIN_SOC_PCT)
        self.assertLessEqual(self.max_soc, mod.BAT_MAX_SOC_PCT + 0.1)

    def test_schedule_not_empty(self):
        self.assertGreater(len(self.slots), 0)


# ══════════════════════════════════════════════════════════════════════════════
# S13: KNMI fallback — radiation without 'cloud' key (OM GHI path)
# ══════════════════════════════════════════════════════════════════════════════
class TestS13KnmiFallback(_ScenarioBase):

    @classmethod
    def setUpClass(cls):
        cls._run(soc=50.0, rad=_build_radiation(cloud_flat(20), use_knmi=False),
                 prices=prices_make())

    def test_no_crash(self):
        self.assertEqual(self.st, "OK")

    def test_soc_constraints_respected(self):
        self.assertGreaterEqual(self.min_soc, mod.BAT_MIN_SOC_PCT)

    def test_pv_produced_via_om_path(self):
        self.assertGreater(self.pv, 5.0)

    def test_daytime_slots_with_pv(self):
        daytime_pv = [s for s in self.slots
                      if 8 <= s.dt.hour <= 16 and s.pv_kwh > 0.01]
        self.assertGreaterEqual(len(daytime_pv), 5)


# ══════════════════════════════════════════════════════════════════════════════
# S14: Strong negative all-in price (€-0.17) at 13-16h
# ══════════════════════════════════════════════════════════════════════════════
class TestS14NegativeAllIn(_ScenarioBase):

    @classmethod
    def setUpClass(cls):
        cls._run(
            soc=40.0, rad=_build_radiation(cloud_flat(90)),
            mode="DYNAMIC_PRICE",   # DYNAMIC_PRICE chases negative prices actively
            prices=prices_make(
                base=0.30, cheap=0.30, peak=0.30,
                overrides={13: -0.30, 14: -0.30, 15: -0.30, 16: -0.30,
                           37: -0.30, 38: -0.30, 39: -0.30, 40: -0.30},
            )
        )

    def test_solver_ok(self):
        self.assertEqual(self.st, "OK")

    def test_soc_constraints_respected(self):
        self.assertGreaterEqual(self.min_soc, mod.BAT_MIN_SOC_PCT)
        self.assertLessEqual(self.max_soc, mod.BAT_MAX_SOC_PCT)

    def test_charging_happens_overall(self):
        # LP should charge aggressively given strong negative-price incentive
        total_charge = sum(s.bat_kwh for s in self.slots if s.bat_kwh > 0)
        self.assertGreater(total_charge, 1.0, "Expected significant net charging in negative-price scenario")

    def test_overall_cost_reduced_vs_no_action(self):
        # In DYNAMIC_PRICE with -€0.30 windows, LP should earn money overall
        self.assertLess(self.cost, 10.0, "LP cost should be well below unoptimised baseline")


# ══════════════════════════════════════════════════════════════════════════════
# S15: Pre-discharge for PV space — 85% SoC, sunny tomorrow
# ══════════════════════════════════════════════════════════════════════════════
class TestS15PredischargeForPv(_ScenarioBase):

    @classmethod
    def setUpClass(cls):
        cls._run(soc=85.0, start_h=20,
                 rad=_build_radiation(cloud_flat(100), cloud_flat(5)),
                 prices=prices_make())

    def test_solver_ok(self):
        self.assertEqual(self.st, "OK")

    def test_soc_constraints_respected(self):
        self.assertGreaterEqual(self.min_soc, mod.BAT_MIN_SOC_PCT)
        self.assertLessEqual(self.max_soc, mod.BAT_MAX_SOC_PCT)

    def test_pv_absorbed_tomorrow(self):
        self.assertGreater(self.pv, 10.0)

    def test_soc_reduced_before_pv_window(self):
        overnight = [s for s in self.slots
                     if (s.dt.date() == TODAY and s.dt.hour >= 20)
                     or (s.dt.date() == TOMORROW and s.dt.hour < 7)]
        if overnight:
            pre_pv_min = min(s.soc_end_pct for s in overnight)
            self.assertLess(pre_pv_min, 75.0,
                            "SoC should drop overnight to make room for tomorrow's PV")


# ══════════════════════════════════════════════════════════════════════════════
# S16: Extreme negative all-in (€-0.47/kWh) + PV curtailment — DYNAMIC_PRICE
# ══════════════════════════════════════════════════════════════════════════════
class TestS16ExtremePvCurtailment(_ScenarioBase):

    @classmethod
    def setUpClass(cls):
        cls._run(soc=85.0,
                 rad=_build_radiation(cloud_flat(50)),
                 prices=prices_make(
                     base=0.22, cheap=0.22, peak=0.22,
                     overrides={10: -0.60, 11: -0.60, 12: -0.60, 13: -0.60,
                                34: -0.60, 35: -0.60, 36: -0.60, 37: -0.60},
                 ),
                 mode="DYNAMIC_PRICE")

    def test_solver_ok(self):
        self.assertEqual(self.st, "OK")

    def test_soc_constraints_respected(self):
        self.assertGreaterEqual(self.min_soc, mod.BAT_MIN_SOC_PCT)
        self.assertLessEqual(self.max_soc, mod.BAT_MAX_SOC_PCT)

    def test_pv_curtailed_or_costs_negative(self):
        # Either PV is curtailed in negative hours, or the LP earns money by charging
        curtailed = [s for s in self.slots
                     if s.pv_curtail_kwh >= mod.PV_CURTAIL_MIN_KWH]
        neg_charge = [s for s in self.slots if s.charge_kw > 0.1]
        # At least one strategy must be active
        self.assertTrue(len(curtailed) > 0 or len(neg_charge) > 0)

    def test_lp_earns_money_overall(self):
        self.assertLess(self.cost, -0.5,
                        f"LP should earn >€0.50 in extreme negative price scenario (got €{self.cost:.3f})")


# ══════════════════════════════════════════════════════════════════════════════
# Unit tests for pure utility functions
# ══════════════════════════════════════════════════════════════════════════════
class TestSocConstraintConstants(unittest.TestCase):

    def test_bat_min_soc_is_20(self):
        self.assertEqual(mod.BAT_MIN_SOC_PCT, 20.0)

    def test_bat_min_soc_discharge_is_18(self):
        self.assertEqual(mod.BAT_MIN_SOC_DISCHARGE_PCT, 18.0)

    def test_bat_max_soc_is_within_bms_limit(self):
        # Seplos BMS trips at 89.8%; optimizer uses 89.5% max
        self.assertGreaterEqual(mod.BAT_MAX_SOC_PCT, 85.0)
        self.assertLessEqual(mod.BAT_MAX_SOC_PCT, 92.0)

    def test_bat_max_charge_kw_reasonable(self):
        self.assertGreater(mod.BAT_MAX_CHARGE_KW, 0.0)
        self.assertLessEqual(mod.BAT_MAX_CHARGE_KW, 5.0)

    def test_bat_capacity_kwh_reasonable(self):
        self.assertGreater(mod.BAT_CAPACITY_KWH, 10.0)
        self.assertLessEqual(mod.BAT_CAPACITY_KWH, 20.0)

    def test_slot_h_is_quarter_hour(self):
        self.assertAlmostEqual(mod.SLOT_H, 0.25)

    def test_pv_curtail_enabled_is_bool(self):
        self.assertIsInstance(mod.PV_CURTAIL_ENABLED, bool)

    def test_min_soc_below_max_soc(self):
        self.assertLess(mod.BAT_MIN_SOC_PCT, mod.BAT_MAX_SOC_PCT)

    def test_bat_min_charge_kw_positive(self):
        self.assertGreater(mod.BAT_MIN_CHARGE_KW, 0.0)

    # test_charge_grid_min_margin_is_02 lived here and pinned the value at 0.02. Removed rather
    # than re-pinned: the margin moved to 0.005 on measured evidence (see TestChargeGridMargin,
    # which states the reason), and a bare "is this number still that number" test in a class
    # about SoC constraints just has to be edited every time the evidence changes.
    def test_charge_grid_min_margin_positive_and_small(self):
        self.assertGreater(mod.CHARGE_GRID_MIN_MARGIN_EUR_KWH, 0.0)
        self.assertLess(mod.CHARGE_GRID_MIN_MARGIN_EUR_KWH, 0.10)


class TestComputeMaxWorthwhileChargePrice(unittest.TestCase):
    """Unit tests for compute_max_worthwhile_charge_price; verifies margin is applied."""

    def _make_slot(self, spot, pv_kwh=0.0, load_kwh=0.5):
        slot = mod.HourSlot(dt=datetime(2026, 5, 8, 12, 0))
        slot.price_eur_kwh = spot
        slot.pv_kwh = pv_kwh
        slot.load_kwh = load_kwh
        return slot

    def test_margin_subtracted_from_roundtrip_threshold(self):
        # Two future deficit slots (load > pv); max import price drives the threshold.
        slots = [
            self._make_slot(spot=0.20, load_kwh=0.5, pv_kwh=0.0),  # t=0 current
            self._make_slot(spot=0.30, load_kwh=0.5, pv_kwh=0.0),  # t=1 deficit
            self._make_slot(spot=0.40, load_kwh=0.5, pv_kwh=0.0),  # t=2 deficit, higher
        ]
        ev_load = [0.0, 0.0, 0.0]
        result = mod.compute_max_worthwhile_charge_price(slots, ev_load, from_t=0)

        tariff = mod.tariff_for(date(2026, 5, 8))
        max_future_all_in = mod.ec.all_in_import(0.40, tariff)
        expected = max_future_all_in * mod.BAT_ROUNDTRIP_EFF - mod.CHARGE_GRID_MIN_MARGIN_EUR_KWH
        self.assertAlmostEqual(result, expected, places=6)

    def test_surplus_slot_excluded_from_threshold(self):
        # Surplus slot (pv > load) must NOT drive the max price.
        slots = [
            self._make_slot(spot=0.20, load_kwh=0.5, pv_kwh=0.0),  # t=0 current
            self._make_slot(spot=0.50, load_kwh=0.1, pv_kwh=0.9),  # t=1 SURPLUS — excluded
            self._make_slot(spot=0.30, load_kwh=0.5, pv_kwh=0.0),  # t=2 deficit
        ]
        ev_load = [0.0, 0.0, 0.0]
        result = mod.compute_max_worthwhile_charge_price(slots, ev_load, from_t=0)

        tariff = mod.tariff_for(date(2026, 5, 8))
        # Only t=2 (spot=0.30) should count; t=1 surplus slot is excluded.
        max_future_all_in = mod.ec.all_in_import(0.30, tariff)
        expected = max_future_all_in * mod.BAT_ROUNDTRIP_EFF - mod.CHARGE_GRID_MIN_MARGIN_EUR_KWH
        self.assertAlmostEqual(result, expected, places=6)

    def test_no_deficit_slots_returns_zero(self):
        # All future slots have PV surplus → no deficit → return 0.0.
        slots = [
            self._make_slot(spot=0.20, load_kwh=0.1, pv_kwh=0.9),  # t=0 surplus
            self._make_slot(spot=0.50, load_kwh=0.1, pv_kwh=0.9),  # t=1 surplus
        ]
        ev_load = [0.0, 0.0]
        result = mod.compute_max_worthwhile_charge_price(slots, ev_load, from_t=0)
        self.assertEqual(result, 0.0)

    def test_margin_makes_threshold_strictly_less_than_raw_roundtrip(self):
        # Threshold must be strictly below (max_future × eff) so 2 ct margin is real.
        slots = [
            self._make_slot(spot=0.10, load_kwh=0.5, pv_kwh=0.0),
            self._make_slot(spot=0.35, load_kwh=0.5, pv_kwh=0.0),
        ]
        ev_load = [0.0, 0.0]
        result = mod.compute_max_worthwhile_charge_price(slots, ev_load, from_t=0)

        tariff = mod.tariff_for(date(2026, 5, 8))
        raw_roundtrip = mod.ec.all_in_import(0.35, tariff) * mod.BAT_ROUNDTRIP_EFF
        self.assertLess(result, raw_roundtrip)
        self.assertAlmostEqual(raw_roundtrip - result,
                               mod.CHARGE_GRID_MIN_MARGIN_EUR_KWH, places=6)

    def test_terminal_value_is_floor_without_future_deficits(self):
        # Last slot of the horizon: no future deficit, but the terminal value still prices it.
        slots = [self._make_slot(spot=0.10, load_kwh=0.5, pv_kwh=0.0)]
        result = mod.compute_max_worthwhile_charge_price(slots, [0.0], from_t=0,
                                                         terminal_value=0.20)
        expected = 0.20 * mod.BAT_CHARGE_EFF - mod.CHARGE_GRID_MIN_MARGIN_EUR_KWH
        self.assertAlmostEqual(result, expected, places=6)

    def test_terminal_value_does_not_lower_threshold(self):
        slots = [
            self._make_slot(spot=0.10, load_kwh=0.5, pv_kwh=0.0),
            self._make_slot(spot=0.35, load_kwh=0.5, pv_kwh=0.0),
        ]
        base = mod.compute_max_worthwhile_charge_price(slots, [0.0, 0.0], from_t=0)
        with_tv = mod.compute_max_worthwhile_charge_price(slots, [0.0, 0.0], from_t=0,
                                                          terminal_value=0.01)
        self.assertAlmostEqual(base, with_tv, places=9)


class TestTerminalSocValue(unittest.TestCase):
    """terminal_soc_value: what a kWh left at the cells after the horizon is worth."""

    def _make_slot(self, spot, pv_kwh=0.0, load_kwh=0.5):
        slot = mod.HourSlot(dt=datetime(2026, 5, 8, 12, 0))
        slot.price_eur_kwh = spot
        slot.pv_kwh = pv_kwh
        slot.load_kwh = load_kwh
        return slot

    def test_percentile_of_deficit_prices(self):
        slots = [self._make_slot(spot=s) for s in (0.10, 0.20, 0.30, 0.40, 0.50)]
        slots.append(self._make_slot(spot=0.01, pv_kwh=0.9, load_kwh=0.1))  # surplus: ignored
        ev = [0.0] * len(slots)
        prices = sorted(s.import_price() for s in slots[:5])
        p25 = float(mod.np.percentile(prices, mod.TERMINAL_SOC_VALUE_PERCENTILE))
        expected = p25 * mod.BAT_DISCHARGE_EFF - mod.BAT_WEAR_EUR_KWH
        self.assertAlmostEqual(mod.terminal_soc_value(slots, ev), expected, places=6)

    def test_no_deficit_slots_gives_zero(self):
        slots = [self._make_slot(spot=0.30, pv_kwh=0.9, load_kwh=0.1)]
        self.assertEqual(mod.terminal_soc_value(slots, [0.0]), 0.0)

    def test_never_negative(self):
        slots = [self._make_slot(spot=-0.50)]
        self.assertGreaterEqual(mod.terminal_soc_value(slots, [0.0]), 0.0)

    def test_switch_off_gives_zero(self):
        slots = [self._make_slot(spot=0.30)]
        with patch.object(mod, "TERMINAL_SOC_VALUE_ENABLED", False):
            self.assertEqual(mod.terminal_soc_value(slots, [0.0]), 0.0)


# ══════════════════════════════════════════════════════════════════════════════
# S18: Cheap hours at the very end of the horizon (the 26 Dec 2026 case)
# ══════════════════════════════════════════════════════════════════════════════
def _end_of_horizon_prices():
    # Flat 0.25 for two days, cheap 0.08 for the last three hours (day 2, 21:00-23:45).
    # No tomorrow beyond it: only a terminal value can make charging there worthwhile.
    return prices_make(base=0.25, cheap=0.25, peak=0.25,
                       overrides={idx: 0.08 for idx in range(180, 192)})


def _late_charge(slots):
    return [s for s in slots
            if s.dt.date() > TODAY and s.dt.hour >= 21
            and s.action == "BATTERY_FIRST+CHARGE"]


class TestS18TerminalValueChargesAtHorizonEnd(_ScenarioBase):
    @classmethod
    def setUpClass(cls):
        cls._run(soc=20.0, rad=_build_radiation(cloud_flat(100)),
                 prices=_end_of_horizon_prices())

    def test_solver_ok(self):
        self.assertEqual(self.st, "OK")

    def test_charges_in_cheap_final_hours(self):
        self.assertGreater(len(_late_charge(self.slots)), 0,
                           "cheap slots at the horizon end should be used to charge")

    def test_soc_constraints_respected(self):
        self.assertGreaterEqual(self.min_soc, mod.BAT_MIN_SOC_PCT)
        self.assertLessEqual(self.max_soc, mod.BAT_MAX_SOC_PCT)


class TestS18bTerminalValueSwitchedOff(_ScenarioBase):
    """With TERMINAL_SOC_VALUE=0 the old behaviour returns: no charge at the end."""

    @classmethod
    def setUpClass(cls):
        with patch.object(mod, "TERMINAL_SOC_VALUE_ENABLED", False):
            cls._run(soc=20.0, rad=_build_radiation(cloud_flat(100)),
                     prices=_end_of_horizon_prices())

    def test_no_charge_in_final_hours(self):
        self.assertEqual(_late_charge(self.slots), [])


# ══════════════════════════════════════════════════════════════════════════════
# S17: Tight price spread — 2 ct/kWh margin prevents base-rate grid charging
# ══════════════════════════════════════════════════════════════════════════════
class TestS17MarginPreventsBaseRateCharge(_ScenarioBase):
    """
    No PV (100 % cloud), 50 % SoC.
    cheap=0.03, base=0.18, peak=0.22.

    With CHARGE_GRID_MIN_MARGIN_EUR_KWH = 0.02:
      effective_base_import = all_in(0.18) + 0.02
      max_worthwhile        = all_in(0.22) × BAT_ROUNDTRIP_EFF − 0.02
    The margin makes effective base import exceed max_worthwhile, so the LP
    must NOT charge from grid during base-rate hours.
    Cheap hours (0.03, effective ≈ 0.15) remain well below the threshold.
    """
    CHEAP_H = {2, 3, 4, 5}
    PEAK_H  = {17, 18, 19, 20}

    @classmethod
    def setUpClass(cls):
        cls._run(
            soc=50.0,
            rad=_build_radiation(cloud_flat(100)),
            prices=prices_make(base=0.18, cheap=0.03, peak=0.22,
                               cheap_h=list(cls.CHEAP_H),
                               peak_h=list(cls.PEAK_H)),
            mode="DYNAMIC_PRICE",
        )

    def test_solver_ok(self):
        self.assertEqual(self.st, "OK")

    def test_soc_constraints_respected(self):
        self.assertGreaterEqual(self.min_soc, mod.BAT_MIN_SOC_PCT)
        self.assertLessEqual(self.max_soc, mod.BAT_MAX_SOC_PCT)

    def test_charging_still_happens_at_cheap_hours(self):
        # Cheap hours (0.03) are well below the threshold — LP must still charge there.
        cheap_slots = [s for s in self.slots
                       if s.dt.hour in self.CHEAP_H
                       and s.action == "BATTERY_FIRST+CHARGE"]
        self.assertGreater(len(cheap_slots), 0,
                           "LP should charge at cheap hours even with 2ct margin")

    def test_no_grid_charging_at_base_rate(self):
        # Base rate (0.18) + 2ct margin → effective import exceeds max_worthwhile(peak=0.22).
        # No BATTERY_FIRST+CHARGE expected outside cheap/peak windows.
        # Note: "DISCHARGE" also contains "CHARGE" so we match the exact action name.
        base_h = set(range(24)) - self.CHEAP_H - self.PEAK_H
        base_charge = [s for s in self.slots
                       if s.dt.hour in base_h
                       and s.action == "BATTERY_FIRST+CHARGE"]
        self.assertEqual(
            base_charge, [],
            f"LP must not charge from grid at base rate with 2ct margin; "
            f"found: {[(s.dt, s.action, s.charge_kw) for s in base_charge]}"
        )


class TestHourSlotDefaults(unittest.TestCase):

    def test_default_action_is_load_first(self):
        slot = mod.HourSlot(dt=datetime(2026, 1, 1, 12, 0))
        self.assertEqual(slot.action, "LOAD_FIRST")

    def test_default_soc_fields_zero(self):
        slot = mod.HourSlot(dt=datetime(2026, 1, 1, 12, 0))
        self.assertEqual(slot.soc_start_pct, 0.0)
        self.assertEqual(slot.soc_end_pct,   0.0)

    def test_default_pv_and_grid_zero(self):
        slot = mod.HourSlot(dt=datetime(2026, 1, 1, 12, 0))
        self.assertEqual(slot.pv_kwh,   0.0)
        self.assertEqual(slot.grid_kwh, 0.0)

    def test_slot_has_ev_kwh_field(self):
        slot = mod.HourSlot(dt=datetime(2026, 1, 1, 12, 0))
        self.assertEqual(slot.ev_kwh, 0.0)

    def test_slot_has_curtail_field(self):
        slot = mod.HourSlot(dt=datetime(2026, 1, 1, 12, 0))
        self.assertEqual(slot.pv_curtail_kwh, 0.0)


class TestCoolingFit(unittest.TestCase):
    """The airco temp-aware fit: a slope on cooling-degree-hours, with guardrails.

    The whole point of the guardrails is that a bad fit degrades to temp-blind (factor 1.0),
    never to garbage. The 16 June 2026 case, where the raw regression extrapolated to -1.1 kWh
    of daily load, is carried here as a regression.
    """

    def _acc(self, pairs):
        # pairs: list of (day_offset, cdh_accumulator) -> {date: acc}
        base = date(2026, 6, 1)
        return {base + timedelta(days=o): v for o, v in pairs}

    def test_a_clean_upward_fit_returns_a_positive_slope(self):
        today = date(2026, 6, 20)
        acc = self._acc([(d, float(d)) for d in range(6)])          # acc 0..5
        act = {date(2026, 6, 1) + timedelta(days=d): 15 + 2 * d for d in range(6)}  # load rises with acc
        fit = mod._cooling_fit(act, acc, today)
        self.assertIsNotNone(fit)
        intercept, slope = fit
        self.assertGreater(slope, 0)

    def test_too_few_days_falls_back(self):
        """Under four fit days there is nothing to trust -> None -> caller uses factor 1.0."""
        today = date(2026, 6, 20)
        acc = self._acc([(0, 1.0), (1, 2.0)])
        act = {date(2026, 6, 1): 15.0, date(2026, 6, 2): 16.0}
        self.assertIsNone(mod._cooling_fit(act, acc, today))

    def test_no_spread_in_degree_hours_falls_back(self):
        """All-equal cooling-degree-hours -> zero variance -> no slope to fit -> None."""
        today = date(2026, 6, 20)
        acc = self._acc([(d, 3.0) for d in range(6)])               # identical acc
        act = {date(2026, 6, 1) + timedelta(days=d): 15 + d for d in range(6)}
        self.assertIsNone(mod._cooling_fit(act, acc, today))

    def test_a_negative_slope_falls_back(self):
        """More cooling degrees -> less load is physically nonsensical, so reject the fit."""
        today = date(2026, 6, 20)
        acc = self._acc([(d, float(d)) for d in range(6)])
        act = {date(2026, 6, 1) + timedelta(days=d): 25 - 2 * d for d in range(6)}  # load falls as acc rises
        self.assertIsNone(mod._cooling_fit(act, acc, today))


class TestCoolingFactorApplied(unittest.TestCase):
    """The factor must actually reach the load through optimise(), not merely exist as a number.

    This is the test that was missing. The nine helper tests around this one exercise the fit and
    the clamp in isolation and stay green even if optimise() never applies the factor -- which is
    exactly the wiring bug that shipped (the production call omitted the cooling_factors kwarg).
    A unit test on the ingredients proves nothing about whether they reach the dish; this drives
    optimise() end to end.
    """

    def _cooled(self, factors):
        # temp=25 -> day-max > 16 -> cooling mode, so the airco factor is actually in effect
        # (below the seasonal gate it would be forced to 1.0 and this would test nothing).
        return mod.optimise(
            start_qtr_idx=0, prices=prices_make(), radiation=_build_radiation(cloud_flat(50), temp=25.0),
            load_profile=LOAD_NORM, initial_soc_pct=50.0, today=TODAY,
            ref_temp_by_hour=REF_TEMP, cooling_factors=factors)[0]

    def test_a_factor_below_one_reduces_todays_load(self):
        base   = self._cooled({})                       # no cooling
        cooled = self._cooled({TODAY: 0.8})             # 20% temp-aware reduction
        bl = sum(s.load_kwh for s in base   if s.dt.date() == TODAY)
        cl = sum(s.load_kwh for s in cooled if s.dt.date() == TODAY)
        self.assertLess(cl, bl)                         # measurably lower — the whole point

    def test_the_correction_column_is_populated_and_signed(self):
        cooled = self._cooled({TODAY: 0.8})
        corr = sum(s.cooling_correction_kwh for s in cooled if s.dt.date() == TODAY)
        self.assertLess(corr, 0)                        # factor < 1 -> negative (less load)

    def test_no_factor_leaves_the_correction_exactly_zero(self):
        """Default {} must be a true no-op, so a day without a cooling signal is untouched."""
        base = self._cooled({})
        self.assertEqual(sum(s.cooling_correction_kwh for s in base), 0.0)

    def test_only_the_named_day_is_scaled(self):
        """A factor for today must not bleed into tomorrow's slots."""
        cooled = self._cooled({TODAY: 0.8})            # tomorrow deliberately absent
        tom = sum(s.cooling_correction_kwh for s in cooled if s.dt.date() != TODAY)
        self.assertEqual(tom, 0.0)


class TestSeasonalGate(unittest.TestCase):
    """One threshold on the day's max forecast temp splits heating from cooling, so the two
    corrections complement rather than double-count. The bug this closes: the heat-pump UA model
    read every sub-20C hour as heating, so it reserved phantom heating on cool summer mornings."""

    def _run(self, temp, factors):
        return mod.optimise(
            start_qtr_idx=0, prices=prices_make(), radiation=_build_radiation(cloud_flat(50), temp=temp),
            load_profile=LOAD_NORM, initial_soc_pct=50.0, today=TODAY,
            ref_temp_by_hour=REF_TEMP, cooling_factors=factors)[0]

    def test_a_warm_day_reserves_no_heat_pump_load(self):
        """Day-max 25C > 16 -> cooling mode -> WP correction must be zero (no summer heating)."""
        slots = self._run(temp=25.0, factors={})
        self.assertEqual(sum(s.hp_correction_kwh for s in slots), 0.0)

    def test_a_warm_day_applies_the_airco_factor(self):
        warm_cooled = self._run(temp=25.0, factors={TODAY: 0.8})
        corr = sum(s.cooling_correction_kwh for s in warm_cooled if s.dt.date() == TODAY)
        self.assertLess(corr, 0)                       # airco active in cooling mode

    def test_a_cold_day_keeps_the_heat_pump_correction(self):
        """Day-max 5C <= 16 -> heating mode. Forecast 5C differs from the 10C reference, so the UA
        model produces a real, non-zero correction (a delta needs the two temps to differ)."""
        slots = self._run(temp=5.0, factors={})
        self.assertNotEqual(sum(s.hp_correction_kwh for s in slots), 0.0)

    def test_a_cold_day_suppresses_the_airco_factor(self):
        """In heating mode the statistical cooling factor is forced to 1.0 so it cannot fight the
        physical heating model — no cooling correction on a winter day even if a factor is given."""
        cold_cooled = self._run(temp=10.0, factors={TODAY: 0.8})
        self.assertEqual(sum(s.cooling_correction_kwh for s in cold_cooled), 0.0)


class TestHpSetpointSchedule(unittest.TestCase):
    """The HP heating-load model uses the setpoint actually scheduled at each hour (night 19 gated
    out, 05:00 ramp 20.0/20.5, 21.0 by 07:00), not a flat value -- so the UA*dT term is right across
    the morning ramp and the day."""

    def test_night_hours_are_gated_out(self):
        self.assertEqual(mod.predict_hp_correction_kwh(5.0, 10.0, 3), 0.0)   # 03:00, outside 05-18
        self.assertEqual(mod.predict_hp_correction_kwh(5.0, 10.0, 20), 0.0)  # 20:00, setback

    def test_early_morning_is_now_in_the_window(self):
        """05:00 and 06:00 used to be missed (window was 07-18) -- the WP's morning peak."""
        self.assertNotEqual(mod.predict_hp_correction_kwh(2.0, 10.0, 5), 0.0)
        self.assertNotEqual(mod.predict_hp_correction_kwh(2.0, 10.0, 6), 0.0)

    def test_day_setpoint_exceeds_the_morning_ramp(self):
        """Same temps, higher scheduled setpoint -> larger heating correction. Day (21) > 06:00
        (20.5) > 05:00 (20.0)."""
        c5 = mod.predict_hp_correction_kwh(5.0, 10.0, 5)    # setpoint 20.0
        c6 = mod.predict_hp_correction_kwh(5.0, 10.0, 6)    # setpoint 20.5
        c_day = mod.predict_hp_correction_kwh(5.0, 10.0, 10)  # setpoint 21.0
        self.assertTrue(c_day > c6 > c5 > 0.0)


class TestCoolingFactor(unittest.TestCase):
    """The clamp is the safety rail around the raw temp-aware/temp-blind ratio."""

    def test_the_16_june_degeneracy_is_clamped(self):
        """Raw fit gave temp-aware -1.1 kWh against a temp-blind 14.1 -> ratio -0.08.
        Un-clamped that hands the LP a negative daily load; clamped it becomes the floor."""
        # intercept/slope reconstructed so that intercept + slope*acc = -1.1
        factor = mod._cooling_factor(intercept=-1.1, slope=0.0, acc_day=0.0, base_kwh=14.1)
        self.assertAlmostEqual(factor, mod.COOLING_FACTOR_MIN)
        self.assertGreater(factor, 0)                               # never negative

    def test_a_hot_day_is_capped_at_the_ceiling(self):
        factor = mod._cooling_factor(intercept=10.0, slope=5.0, acc_day=20.0, base_kwh=15.0)
        self.assertAlmostEqual(factor, mod.COOLING_FACTOR_MAX)      # (10+100)/15 -> clamp

    def test_a_normal_ratio_passes_through(self):
        factor = mod._cooling_factor(intercept=6.0, slope=0.5, acc_day=10.0, base_kwh=10.0)
        self.assertAlmostEqual(factor, 1.1)                        # (6+5)/10, inside the band

    def test_zero_baseline_is_neutral(self):
        """No profile to scale against -> factor 1.0, never a divide-by-zero."""
        self.assertEqual(mod._cooling_factor(10.0, 1.0, 5.0, 0.0), 1.0)

    def test_the_clamp_band_is_sane(self):
        self.assertLess(mod.COOLING_FACTOR_MIN, 1.0)
        self.assertGreater(mod.COOLING_FACTOR_MAX, 1.0)


# ══════════════════════════════════════════════════════════════════════════════
# Rolling replay: the car's charge must move with the replay, not just the battery
# ══════════════════════════════════════════════════════════════════════════════
class TestRollingReplayAdvancesEvSoc(unittest.TestCase):
    """The predicted line on the dashboard comes from this replay, so a store of energy that
    never fills up shows as money the day never spent.

    With the car's SoC frozen at its midnight value, every solve is told the car still needs
    its whole charge and keeps reserving the cheapest quarters for it; because the replay
    executes slot 0 of each solve, the car is charged over and over. On 2026-07-23 that put
    16.1 kWh of EV load into the projection across 28 slots spanning 00:45 to 18:00, against
    the 7.1 kWh the car really needed, and roughly 3 euro of phantom import on the line.
    """

    START_SOC_PCT = 8.0

    def _spy_replay(self, ev_soc, n_qtrs=20):
        """Run the real replay against the real optimiser, recording what each solve was told."""
        seen: list = []
        real = mod.optimise

        def spy(**kw):
            seen.append(kw.get("ev_soc"))
            return real(**kw)

        okw = dict(prices=prices_make(), radiation=_build_radiation(cloud_flat(8)),
                   load_profile=LOAD_NORM, today=TODAY, mode="DYNAMIC_PRICE",
                   ev_soc=ev_soc, ref_temp_by_hour=REF_TEMP)
        with patch.object(mod, "optimise", side_effect=spy):
            mod.rolling_replay(start_qtr=0, end_qtr=n_qtrs, initial_soc_pct=50.0,
                               optimise_kwargs=okw)
        return seen

    def test_the_first_solve_gets_the_starting_charge(self):
        seen = self._spy_replay(self.START_SOC_PCT)
        self.assertEqual(seen[0], self.START_SOC_PCT)

    def test_the_car_fills_up_as_the_replay_runs(self):
        """The regression: every entry used to be the midnight value."""
        seen = self._spy_replay(self.START_SOC_PCT)
        self.assertGreater(max(seen), self.START_SOC_PCT,
                           "the car was charged but the next solve was not told about it")

    def test_the_car_is_never_charged_past_its_target(self):
        seen = self._spy_replay(self.START_SOC_PCT)
        self.assertLessEqual(max(seen), mod.BMW_TARGET_SOC_PCT)

    def test_no_more_energy_than_the_car_can_hold(self):
        seen     = self._spy_replay(self.START_SOC_PCT)
        need_kwh = (mod.BMW_TARGET_SOC_PCT - self.START_SOC_PCT) / 100.0 * mod.BMW_BATTERY_KWH
        drawn    = (max(seen) - self.START_SOC_PCT) / 100.0 * mod.BMW_BATTERY_KWH
        self.assertLessEqual(drawn, need_kwh + 1e-6)

    def test_a_full_car_is_left_alone(self):
        seen = self._spy_replay(mod.BMW_TARGET_SOC_PCT)
        self.assertEqual(set(seen), {mod.BMW_TARGET_SOC_PCT})

    def test_no_car_at_all_stays_none(self):
        """A missing BMW reading must not become a 0% car that the replay then charges."""
        seen = self._spy_replay(None)
        self.assertEqual(set(seen), {None})


class TestReplayForecastSource(unittest.TestCase):
    """Which stored forecast a replay re-solves against decides what the predicted line means.

    battery_schedule is rewritten every quarter, so each slot holds the forecast as it stood at
    that slot's own time -- what the controller knew, and the right input for judging a control
    change. predicted_grid_snapshot is written once at midnight, so it carries the day-ahead
    forecast the day was actually planned with. Rebuilding the dashboard line from the first
    would quietly erase the forecast error the line exists to show: on 2026-07-23 the two
    disagree by 23% on load, 15.8 against 19.4 kWh.
    """

    PV_MARK   = 1.234
    LOAD_MARK = 0.567

    OMIT = object()          # call optimise() without the kwarg, to test its default

    def _replay(self, forecast, with_rows):
        seen: list = []
        cur  = MagicMock()
        cur.execute.side_effect = lambda sql, params=None: seen.append(sql)
        if with_rows:
            pl = [(datetime(TODAY.year, TODAY.month, TODAY.day, q // 4, (q % 4) * 15),
                   self.PV_MARK, self.LOAD_MARK) for q in range(96)]
            cur.fetchall.side_effect = [[], pl]
        else:
            cur.fetchall.side_effect = [[], []]
        conn = MagicMock()
        conn.cursor.return_value = cur
        kw = dict(start_qtr_idx=0, prices=prices_make(),
                  radiation=_build_radiation(cloud_flat(8)), load_profile=LOAD_NORM,
                  initial_soc_pct=50.0, today=TODAY, ref_temp_by_hour=REF_TEMP,
                  replay_date=TODAY)
        if forecast is not self.OMIT:
            kw["replay_forecast"] = forecast
        with patch.object(mod, "get_db", return_value=conn):
            slots, status = mod.optimise(**kw)
        return seen, slots, status

    def test_snapshot_reads_the_midnight_forecast(self):
        seen, _, _ = self._replay("snapshot", with_rows=True)
        self.assertTrue(any("predicted_grid_snapshot" in s for s in seen))
        self.assertFalse(any("battery_schedule" in s for s in seen))

    def test_schedule_reads_what_the_controller_knew(self):
        seen, _, _ = self._replay("schedule", with_rows=True)
        self.assertTrue(any("battery_schedule" in s for s in seen))
        self.assertFalse(any("predicted_grid_snapshot" in s for s in seen))

    def test_the_default_is_the_controller_view(self):
        """--rolling-replay judges control changes, so left alone it must see what control saw."""
        seen, _, _ = self._replay(self.OMIT, with_rows=True)
        self.assertTrue(any("battery_schedule" in s for s in seen))
        self.assertFalse(any("predicted_grid_snapshot" in s for s in seen))

    def test_the_stored_values_actually_land_on_the_slots(self):
        _, slots, _ = self._replay("snapshot", with_rows=True)
        marked = [s for s in slots if abs(s.pv_kwh - self.PV_MARK) < 1e-9]
        self.assertEqual(len(marked), 96)
        self.assertTrue(all(abs(s.load_kwh - self.LOAD_MARK) < 1e-9 for s in marked))

    def test_an_empty_source_refuses_instead_of_using_live_weather(self):
        """Silence would reconstruct a different day entirely and still look healthy."""
        _, slots, status = self._replay("snapshot", with_rows=False)
        self.assertEqual(status, "REPLAY_NO_DATA")
        self.assertEqual(slots, [])


class TestEvChargeShape(unittest.TestCase):
    """The plug charges in one unbroken run, so the LP may be told to model it that way.

    run_ev_charging() switches the plug on once and holds it until the BMW reports
    CHARGINGENDED -- there is no path that pauses a charge. Cherry-picking scattered cheap
    quarters therefore prices the charge below anything reachable and books the car's draw in
    slots the controller never uses. EV_CHARGE_CONTIGUOUS selects between the two models.
    """

    SOC       = 8.0     # the 2026-07-23 case: a nearly empty car, 13 quarters needed
    CHEAP     = 0.05
    DEAR      = 0.50

    def _two_pocket_prices(self):
        """Cheap at both ends of the window, dear in between -- the shapes must disagree."""
        return {q: (self.CHEAP if q < 6 or 30 <= q < 36 else self.DEAR) for q in range(192)}

    def _chosen(self, contiguous, prices=None, start_qtr=0, hour=0):
        with patch.object(mod, "EV_CHARGE_CONTIGUOUS", contiguous):
            sched = mod.compute_ev_load_schedule(
                start_qtr_idx=start_qtr, n_slots=96,
                prices=prices if prices is not None else self._two_pocket_prices(),
                ev_soc=self.SOC, current_hour=hour)
        return [i for i, kwh in enumerate(sched) if kwh > 0.0]

    def test_the_default_matches_the_plug(self):
        """A stack that charges contiguously must not model itself as pausing by default."""
        self.assertTrue(mod.EV_CHARGE_CONTIGUOUS)

    def test_contiguous_gives_one_unbroken_run(self):
        idx = self._chosen(True)
        self.assertEqual(idx, list(range(idx[0], idx[0] + len(idx))))

    def test_cheapest_splits_across_the_pockets(self):
        """The regression the switch exists for: this is what the LP used to always do."""
        idx = self._chosen(False)
        self.assertNotEqual(idx, list(range(idx[0], idx[0] + len(idx))))

    def test_both_shapes_deliver_the_same_energy(self):
        self.assertEqual(len(self._chosen(True)), len(self._chosen(False)))

    def test_cheating_is_cheaper_on_paper(self):
        prices = self._two_pocket_prices()
        cheap  = sum(prices[i] for i in self._chosen(False, prices))
        runrun = sum(prices[i] for i in self._chosen(True,  prices))
        self.assertLess(cheap, runrun,
                        "scattered picking should undercut the reachable price -- that is the point")

    def test_a_flat_day_makes_the_shapes_agree(self):
        flat = {q: 0.22 for q in range(192)}
        self.assertEqual(len(self._chosen(True, flat)), len(self._chosen(False, flat)))

    def test_too_little_time_left_takes_what_remains(self):
        """Past the last-chance point there is nothing to choose; charge every slot left."""
        idx = self._chosen(True, start_qtr=32, hour=8)
        self.assertEqual(idx, [0, 1, 2, 3])          # 32..35, up to the 09:00 deadline

    def test_a_full_car_is_never_scheduled(self):
        for shape in (True, False):
            with patch.object(mod, "EV_CHARGE_CONTIGUOUS", shape):
                sched = mod.compute_ev_load_schedule(0, 96, self._two_pocket_prices(),
                                                     mod.BMW_TARGET_SOC_PCT, 0)
            self.assertEqual(sum(sched), 0.0)

    def test_an_unknown_car_is_never_scheduled(self):
        for shape in (True, False):
            with patch.object(mod, "EV_CHARGE_CONTIGUOUS", shape):
                sched = mod.compute_ev_load_schedule(0, 96, self._two_pocket_prices(), None, 0)
            self.assertEqual(sum(sched), 0.0)


class TestReadEvSocAt(unittest.TestCase):
    """A backfilled day has to start from the car that day actually had.

    A replay is a dry run, and a dry run skips the BMW read, so a backfill used to reconstruct
    the day with no car at all -- simply the opposite of the frozen-car error. 2026-07-23 really
    drew 7.1 kWh into the car overnight.
    """

    WHEN = datetime(2026, 7, 23, 0, 0)

    def _conn(self, row):
        cur  = MagicMock()
        cur.fetchone.return_value = row
        conn = MagicMock()
        conn.cursor.return_value = cur
        return conn, cur

    def test_a_reading_comes_back_as_a_float(self):
        conn, _ = self._conn((8,))
        self.assertEqual(mod.read_ev_soc_at(conn, self.WHEN), 8.0)

    def test_no_reading_is_none_and_not_zero(self):
        """None reads as 'no car'. Zero would read as an empty car and get itself charged."""
        conn, _ = self._conn(None)
        self.assertIsNone(mod.read_ev_soc_at(conn, self.WHEN))

    def test_a_null_column_is_none(self):
        conn, _ = self._conn((None,))
        self.assertIsNone(mod.read_ev_soc_at(conn, self.WHEN))

    def test_it_looks_backwards_never_forwards(self):
        """The next reading already holds the charge the replay is meant to plan."""
        conn, cur = self._conn((8,))
        mod.read_ev_soc_at(conn, self.WHEN, lookback_h=6)
        sql, params = cur.execute.call_args[0]
        self.assertIn("ts <= %s", sql)
        self.assertIn("ORDER BY ts DESC", sql)
        self.assertEqual(params[0], self.WHEN)
        self.assertEqual(params[1], self.WHEN - timedelta(hours=6))

    def test_it_writes_nothing(self):
        conn, cur = self._conn((8,))
        mod.read_ev_soc_at(conn, self.WHEN)
        self.assertNotIn("INSERT", cur.execute.call_args[0][0].upper())
        conn.commit.assert_not_called()


class TestEvProbeCharging(unittest.TestCase):
    """Power-first EV control: probe the socket in the cheapest window, commit on real power,
    and never interrupt a running or initialising session.

    connectorStatus is useless on this car (proven live 2026-07-29: it stayed DISCONNECTED all
    through INITIALIZATION -> CHARGINGACTIVE, and cutting mid-INITIALIZATION caused CHARGINGERROR
    + a physical reconnect). So power is the truth and a committed session is latched.
    """

    def setUp(self):
        mod._ev_reset_session()

    def _run(self, *, soc=80.0, status="NOCHARGING", plug="on", power=0.0,
             optimizer_owns=True, at_home=True, hour=0, start_qtr=0, prices=None,
             switch_ok=True):
        if prices is None:
            prices = {q: 0.22 for q in range(192)}   # flat -> cheapest window starts now
        with contextlib.ExitStack() as st:
            st.enter_context(patch.object(mod, "read_ev_manual_home", return_value=None))
            st.enter_context(patch.object(mod, "ev_at_home", return_value=at_home))
            st.enter_context(patch.object(mod, "read_bmw_state_mqtt",
                                          return_value=(soc, status, None)))
            st.enter_context(patch.object(mod, "get_ev_plug_state", return_value=plug))
            st.enter_context(patch.object(mod, "get_ev_plug_power", return_value=power))
            st.enter_context(patch.object(mod, "ev_plug_is_optimizer_controlled",
                                          return_value=optimizer_owns))
            self.set_sw = st.enter_context(patch.object(mod, "set_ev_plug",
                                                       return_value=switch_ok))
            self.flag = st.enter_context(patch.object(mod, "set_ev_plug_control_flag"))
            return mod.run_ev_charging(hour, start_qtr, prices)

    def _turned_off(self):
        return any(c.args == (False,) for c in self.set_sw.call_args_list)

    def _turned_on(self):
        return any(c.args == (True,) for c in self.set_sw.call_args_list)

    # -- plug already on --
    def test_idle_plug_plans_no_load(self):
        # the original phantom bug: plug on, ~0 W, NOCHARGING -> no EV load, and plug left alone
        self.assertEqual(self._run(power=0.0), (False, 80.0))
        self.assertFalse(self._turned_off())

    def test_power_over_threshold_commits_and_plans(self):
        self.assertEqual(self._run(power=2000.0), (True, 80.0))
        self.assertTrue(mod._ev_session_started)

    def test_initialization_commits(self):
        self.assertEqual(self._run(power=0.0, status="INITIALIZATION"), (True, 80.0))
        self.assertTrue(mod._ev_session_started)

    def test_committed_session_never_interrupted(self):
        mod._ev_session_started = True
        # a live session momentarily reads 0 W / NOCHARGING between cycles -> must NOT be cut
        self.assertEqual(self._run(power=0.0, status="NOCHARGING"), (True, 80.0))
        self.assertFalse(self._turned_off())

    def test_idle_probe_aborts_after_window(self):
        mod._ev_probe_on_since = 0.0             # switched on "long ago" (epoch)
        res = self._run(power=0.0, status="NOCHARGING")
        self.assertEqual(res, (False, 80.0))
        self.assertTrue(self._turned_off())
        self.assertIsNotNone(mod._ev_probe_retry_after)

    def test_probe_not_aborted_while_not_nocharging(self):
        mod._ev_probe_on_since = 0.0             # past the window
        # a non-NOCHARGING status (slow handshake / error retry) must never be cut
        res = self._run(power=0.0, status="CHARGINGERROR")
        self.assertEqual(res, (False, 80.0))
        self.assertFalse(self._turned_off())

    def test_charging_ended_turns_off_and_resets(self):
        mod._ev_session_started = True
        res = self._run(status="CHARGINGENDED")
        self.assertEqual(res, (False, None))   # done -> no load AND no forecast (even if SoC stale)
        self.assertTrue(self._turned_off())
        self.assertFalse(mod._ev_session_started)

    def test_not_home_turns_off_and_resets(self):
        mod._ev_session_started = True
        res = self._run(at_home=False, plug="on")
        self.assertEqual(res, (False, None))
        self.assertTrue(self._turned_off())
        self.assertFalse(mod._ev_session_started)

    # -- plug off --
    def test_in_cheapest_window_starts_probe(self):
        res = self._run(plug="off", power=0.0)   # flat prices -> window starts now
        self.assertEqual(res, (False, 80.0))
        self.assertTrue(self._turned_on())
        self.assertIsNotNone(mod._ev_probe_on_since)

    def test_outside_cheapest_window_waits(self):
        # dear now, cheap later -> cheapest 3-slot run is [12,13,14], not slot 0
        prices = {q: (0.05 if 12 <= q <= 14 else 0.50) for q in range(192)}
        res = self._run(plug="off", prices=prices, start_qtr=0, hour=0)
        self.assertEqual(res, (False, 80.0))
        self.assertFalse(self._turned_on())

    def test_retry_spacing_blocks_immediate_reprobe(self):
        mod._ev_probe_retry_after = 9e18         # far in the future
        res = self._run(plug="off")
        self.assertEqual(res, (False, 80.0))
        self.assertFalse(self._turned_on())

    def test_soc_at_or_above_threshold_no_new_cycle(self):
        res = self._run(plug="off", soc=96.0)
        self.assertEqual(res, (False, 96.0))
        self.assertFalse(self._turned_on())

    def test_unavailable_plug_is_not_claimed(self):
        # 2026-11-01: Tuya offline all night -> every quarter "plug ON" + ownership mark, which
        # later made the poll switch off a plug the user had turned on by hand
        res = self._run(plug="unavailable", power=None)
        self.assertEqual(res, (False, 80.0))
        self.assertFalse(self._turned_on())
        self.flag.assert_not_called()
        self.assertIsNone(mod._ev_probe_on_since)

    def test_failed_switch_on_claims_nothing(self):
        res = self._run(plug="off", switch_ok=False)
        self.assertEqual(res, (False, 80.0))
        self.assertTrue(self._turned_on())
        self.flag.assert_not_called()
        self.assertIsNone(mod._ev_probe_on_since)

    def test_successful_switch_on_claims_control(self):
        self._run(plug="off")
        self.flag.assert_called_once_with(True)


class TestEvChargingNowAnchored(unittest.TestCase):
    """A charge that is running now is booked from the current slot, not in the cheapest window."""

    def _prices(self):
        # 03:00-04:00 is the cheapest hour of the night, 18:00 is dear
        return {q: (0.05 if (q % 96) // 4 == 3 else 0.20) for q in range(192)}

    def test_hand_started_charge_books_from_now(self):
        sched = mod.compute_ev_load_schedule(72, 120, self._prices(), 60.0, 18, charging_now=True)
        on = [i for i, v in enumerate(sched) if v > 0]
        need = mod.math.ceil(0.40 * mod.BMW_BATTERY_KWH / (mod.BMW_CHARGE_POWER_KW * mod.SLOT_H))
        self.assertEqual(on, list(range(need)))            # 18:00 onwards, one unbroken run

    def test_planned_charge_still_takes_cheapest_window(self):
        sched = mod.compute_ev_load_schedule(72, 120, self._prices(), 60.0, 18)
        first = 72 + next(i for i, v in enumerate(sched) if v > 0)
        self.assertGreaterEqual(first, 96 + 3 * 4 - 4)     # in the cheap night hours, not at 18:00
        self.assertEqual(sched[0], 0.0)


class TestSocStale(unittest.TestCase):
    """2026-10-06: read_seplos silent 6.7 h; the optimizer must warn and alert once, then clear."""

    now = datetime(2026, 11, 22, 12, 0)

    def test_fresh_is_quiet(self):
        self.assertEqual(mod.soc_stale_step(self.now - timedelta(minutes=5), self.now, False), (5.0, None))

    def test_turns_stale_triggers_once(self):
        ts = self.now - timedelta(minutes=45)
        self.assertEqual(mod.soc_stale_step(ts, self.now, False)[1], "trigger")
        self.assertIsNone(mod.soc_stale_step(ts, self.now, True)[1])

    def test_missing_ts_is_stale(self):
        self.assertEqual(mod.soc_stale_step(None, self.now, False), (None, "trigger"))

    def test_fresh_again_clears(self):
        self.assertEqual(mod.soc_stale_step(self.now - timedelta(minutes=2), self.now, True)[1], "clear")

    def test_check_raises_alert_on_transition_only(self):
        import common.battery_alert as ba
        with patch.object(ba, "alert_active", return_value=False), \
             patch.object(ba, "alert_trigger") as trig, patch.object(ba, "alert_clear") as clr, \
             patch.object(mod, "_soc_stale_latched", None):
            old = self.now - timedelta(hours=2)
            mod.check_soc_freshness(old, self.now)
            mod.check_soc_freshness(old, self.now)
            self.assertEqual(trig.call_count, 1)
            mod.check_soc_freshness(self.now - timedelta(minutes=1), self.now)
            self.assertEqual(clr.call_count, 1)


class TestEurOrNa(unittest.TestCase):
    """The closing log line must not raise a logging error when there is no fixed reference."""

    def test_formats(self):
        self.assertEqual(mod._eur_or_na(None), "n/a")
        self.assertEqual(mod._eur_or_na(-5.4248), "€-5.4248")


class TestEnsureScheduleTable(unittest.TestCase):
    """Column migrations are idempotent (IF NOT EXISTS) and include the plug-ownership column."""

    def test_add_column_if_not_exists_incl_plug_control(self):
        conn = MagicMock()
        mod.ensure_schedule_table(conn)
        sqls = [c.args[0] for c in conn.cursor.return_value.execute.call_args_list]
        alters = [q for q in sqls if q.startswith("ALTER TABLE")]
        self.assertTrue(alters)
        self.assertTrue(all("ADD COLUMN IF NOT EXISTS" in q for q in alters))
        self.assertTrue(any("ev_plug_control" in q for q in alters))
        self.assertFalse(any("MODIFY COLUMN" in q for q in sqls))


class TestLoaderCursorClosed(unittest.TestCase):
    """A failing query in the per-run loaders still closes the cursor and degrades to {}."""

    def test_cursor_closed_on_failure(self):
        for fn in (mod.load_nowcast_overlay, mod.load_wp_plan):
            conn = MagicMock()
            conn.cursor.return_value.execute.side_effect = RuntimeError("db gone")
            with patch.object(mod, "PV_NOWCAST_OVERLAY", True), patch.object(mod, "WP_PLAN_IN_LOAD", True):
                self.assertEqual(fn(conn, datetime(2026, 11, 22, 12, 0)), {})
            conn.cursor.return_value.close.assert_called_once()


class TestEvPlugControlFlag(unittest.TestCase):
    """The ownership check looks back 30 h, so clearing must clear every mark, not +-3 h."""

    def _sql(self, set_control):
        with patch.object(mod.mysql.connector, "connect") as connect:
            self.assertTrue(mod.set_ev_plug_control_flag(set_control))
            return connect.return_value.cursor.return_value.execute.call_args.args

    def test_connection_closed_when_query_fails(self):
        for fn, args in ((mod.set_ev_plug_control_flag, (True,)),
                         (mod.ev_plug_is_optimizer_controlled, ())):
            with patch.object(mod.mysql.connector, "connect") as connect:
                connect.return_value.cursor.return_value.execute.side_effect = RuntimeError("db gone")
                self.assertFalse(fn(*args))
                connect.return_value.close.assert_called_once()

    def test_clear_removes_every_mark(self):
        args = self._sql(False)
        self.assertIn("SET ev_plug_control = 0", args[0])
        self.assertIn("WHERE ev_plug_control = 1", args[0])
        self.assertNotIn("slot_dt", args[0])

    def test_set_marks_slots_around_now(self):
        sql, (lo, hi) = self._sql(True)
        self.assertIn("SET ev_plug_control = 1", sql)
        self.assertEqual(hi - lo, mod.timedelta(hours=6))


class TestEvManualHome(unittest.TestCase):
    """Long press on button 2 of the 4-button remote = 'the car is home' (the BMW does not report
    its location reliably). Location, SoC and BMW charging status are then ignored: a 4-hour
    window, plug power alone drives the session, plug off and signal cleared once the car is full.
    """

    NOW = datetime(2026, 10, 26, 18, 0)

    def setUp(self):
        mod._ev_reset_session()
        self.soc_stamp = (75.0, None)          # SoC never seen changing -> not trusted

    def _run(self, *, plug="off", power=0.0, prices=None, start_qtr=0, hour=0,
             optimizer_owns=True):
        if prices is None:
            prices = {q: 0.22 for q in range(192)}
        with contextlib.ExitStack() as st:
            st.enter_context(patch.object(mod, "read_ev_manual_home", return_value=self.NOW))
            st.enter_context(patch.object(mod, "read_bmw_soc_stamp", return_value=self.soc_stamp))
            self.at_home = st.enter_context(patch.object(mod, "ev_at_home", return_value=False))
            self.bmw = st.enter_context(patch.object(mod, "read_bmw_state_mqtt",
                                                     return_value=(99.0, "CHARGINGENDED", None)))
            st.enter_context(patch.object(mod, "get_ev_plug_state", return_value=plug))
            st.enter_context(patch.object(mod, "get_ev_plug_power", return_value=power))
            st.enter_context(patch.object(mod, "ev_plug_is_optimizer_controlled",
                                          return_value=optimizer_owns))
            self.set_sw = st.enter_context(patch.object(mod, "set_ev_plug"))
            st.enter_context(patch.object(mod, "set_ev_plug_control_flag"))
            self.clear = st.enter_context(patch.object(mod, "clear_ev_manual_home"))
            return mod.run_ev_charging(hour, start_qtr, prices)

    def _switched(self, on):
        return any(c.args == (on,) for c in self.set_sw.call_args_list)

    # -- the signal --
    def test_parse_iso_timestamp_from_ha(self):
        since = mod.parse_ev_manual_home("2026-10-26T17:30:00+01:00", self.NOW)
        self.assertIsNotNone(since)
        self.assertIsNone(since.tzinfo)

    def test_parse_rejects_empty_garbage_and_expired(self):
        self.assertIsNone(mod.parse_ev_manual_home("", self.NOW))
        self.assertIsNone(mod.parse_ev_manual_home("on", self.NOW))
        self.assertIsNone(mod.parse_ev_manual_home("2026-10-25T17:00:00", self.NOW))   # > 24 h

    # -- the window --
    def test_unknown_soc_plans_a_four_hour_window(self):
        soc_eq = mod.ev_manual_soc_equiv(0)
        self.assertEqual(len(mod.ev_charge_window(0, {q: 0.22 for q in range(192)}, soc_eq, 0)), 16)

    def test_window_counts_down_while_charging(self):
        soc_eq = mod.ev_manual_soc_equiv(3600)                       # 1 h charged
        self.assertEqual(len(mod.ev_charge_window(0, {q: 0.22 for q in range(192)}, soc_eq, 0)), 12)
        soc_eq = mod.ev_manual_soc_equiv(10 * 3600)                  # never below one quarter
        self.assertEqual(len(mod.ev_charge_window(0, {q: 0.22 for q in range(192)}, soc_eq, 0)), 1)

    # -- a fresh SoC beats the 4 h fallback --
    def test_soc_changed_around_press_is_trusted(self):
        since = self.NOW
        self.assertEqual(mod.manual_soc_if_reliable(60.0, since - timedelta(minutes=10), since), 60.0)
        self.assertEqual(mod.manual_soc_if_reliable(60.0, since + timedelta(minutes=5), since), 60.0)

    def test_old_or_unknown_soc_change_falls_back(self):
        since = self.NOW
        self.assertIsNone(mod.manual_soc_if_reliable(60.0, since - timedelta(hours=2), since))
        self.assertIsNone(mod.manual_soc_if_reliable(60.0, None, since))
        self.assertIsNone(mod.manual_soc_if_reliable(None, since, since))

    def test_fresh_soc_sets_a_shorter_window(self):
        # 70 % of 7.7 kWh -> 2.31 kWh -> 5 quarters instead of 16; cheapest 5 are at 20..24
        self.soc_stamp = (70.0, self.NOW - timedelta(minutes=5))
        prices = {q: (0.05 if 20 <= q < 25 else 0.50) for q in range(192)}
        _, soc = self._run(plug="off", prices=prices, start_qtr=20, hour=5)
        self.assertEqual(soc, 70.0)
        self.assertTrue(self._switched(True))
        self.assertEqual(len(mod.ev_charge_window(20, prices, soc, 5)), 5)

    def test_fresh_full_soc_does_not_charge(self):
        self.soc_stamp = (97.0, self.NOW)
        self.assertEqual(self._run(plug="off"), (False, 97.0))
        self.assertFalse(self._switched(True))

    def test_stale_soc_uses_four_hour_fallback(self):
        _, soc = self._run(plug="off")
        self.assertLess(soc, 0)               # energy equivalent of 4 h, not the stale 75 %

    # -- control --
    def test_location_and_stale_bmw_state_are_ignored(self):
        # GPS says away, BMW says 99 % / CHARGINGENDED (stale) -> still starts in the window
        self._run(plug="off")
        self.assertTrue(self._switched(True))
        self.at_home.assert_not_called()
        self.bmw.assert_not_called()

    def test_outside_window_waits(self):
        prices = {q: (0.05 if 20 <= q < 36 else 0.50) for q in range(192)}
        self._run(plug="off", prices=prices)
        self.assertFalse(self._switched(True))

    def test_power_commits_and_plans_load(self):
        charging, soc_eq = self._run(plug="on", power=2200.0)
        self.assertTrue(charging)
        self.assertTrue(mod._ev_session_started)
        self.assertLess(soc_eq, 0)            # energy equivalent of the remaining 4 h

    def test_idle_probe_aborts_on_power_alone(self):
        mod._ev_probe_on_since = 0.0          # long ago, no BMW status to guard it
        self._run(plug="on", power=0.0)
        self.assertTrue(self._switched(False))
        self.clear.assert_not_called()        # car may still be plugged in later: keep the signal

    def test_low_load_after_charging_ends_session(self):
        mod._ev_session_started = True
        mod._ev_charge_since = 1.0
        mod._ev_low_since = 0.0               # below 100 W since long ago
        charging, soc_eq = self._run(plug="on", power=20.0)
        self.assertEqual((charging, soc_eq), (False, None))
        self.assertTrue(self._switched(False))
        self.clear.assert_called_once()
        self.assertFalse(mod._ev_session_started)

    def test_brief_dip_does_not_end_session(self):
        mod._ev_session_started = True
        mod._ev_charge_since = 1.0
        charging, _ = self._run(plug="on", power=20.0)   # first low reading starts the timer
        self.assertTrue(charging)
        self.assertFalse(self._switched(False))
        self.clear.assert_not_called()


class TestHpReservation(unittest.TestCase):
    """The dashboard shows what is really reserved for the heat pump (its share of the load
    profile + the temperature correction), not the correction alone (2026-10-26: 1.12 kWh shown
    on a day the WP drew ~10 kWh). The LP itself is untouched: this only splits the load."""

    def test_weighted_profile_favours_recent_days(self):
        until = date(2026, 10, 26)                     # Monday
        by_day = {date(2026, 10, 23): {6: 2000.0},     # Friday, 3 days old
                  date(2026, 10, 9): {6: 0.0}}         # Friday, 17 days old
        prof = mod.weighted_hour_profile(by_day, until)
        self.assertGreater(prof[(False, 6)], 1.5)      # pulled towards the recent 2 kW
        self.assertNotIn((True, 6), prof)              # no weekend days given

    def test_reserved_is_profile_plus_correction_within_load(self):
        self.assertAlmostEqual(mod.hp_reserved_kwh(0.8, 1.1, 0.05, 1.0), 0.8 * 1.1 * 0.25 + 0.05)
        self.assertEqual(mod.hp_reserved_kwh(0.0, 1.1, -0.2, 1.0), 0.0)      # never negative
        self.assertEqual(mod.hp_reserved_kwh(9.0, 1.1, 0.0, 0.3), 0.3)       # never above load

    def test_optimise_fills_reservation_per_slot(self):
        hp = {(we, h): 0.4 for we in (False, True) for h in range(24)}
        slots, st = mod.optimise(start_qtr_idx=0, prices=prices_make(), radiation=_build_radiation(cloud_flat(50)),
                                 load_profile=LOAD_NORM, initial_soc_pct=50.0, today=TODAY,
                                 ref_temp_by_hour=REF_TEMP, hp_profile=hp)
        self.assertEqual(st, "OK")
        for s in slots[:96]:
            self.assertGreaterEqual(s.hp_reserved_kwh, 0.0)
            self.assertLessEqual(s.hp_reserved_kwh, s.load_kwh + 1e-9)
        # far more than the correction alone: ~0.4 kWh/h x 24 h ~ 10 kWh per day
        self.assertGreater(sum(s.hp_reserved_kwh for s in slots[:96]), 8.0)

    def test_without_hp_profile_reservation_is_the_correction(self):
        slots, _ = run_scenario(soc=50.0, rad=_build_radiation(cloud_flat(50)), prices=prices_make())
        for s in slots[:96]:
            self.assertAlmostEqual(s.hp_reserved_kwh, max(0.0, min(s.load_kwh, s.hp_correction_kwh)))


class TestEvChargeWindow(unittest.TestCase):
    """Single source of truth for WHEN the car charges: the cheapest contiguous run to target,
    as absolute quarter indices. Feeds both the LP schedule and the probe-start gate, and (as a
    forecast) the dashboard's EV column."""

    def test_returns_contiguous_absolute_indices(self):
        win = mod.ev_charge_window(0, {q: 0.22 for q in range(192)}, 80.0, 0)
        self.assertTrue(win)
        self.assertEqual(win, list(range(win[0], win[0] + len(win))))   # contiguous
        self.assertEqual(win[0], 0)                                     # flat -> starts now

    def test_a_full_car_has_no_window(self):
        self.assertEqual(mod.ev_charge_window(0, {q: 0.22 for q in range(192)}, 100.0, 0), [])

    def test_picks_the_cheap_pocket(self):
        prices = {q: (0.05 if 12 <= q <= 14 else 0.50) for q in range(192)}
        self.assertEqual(mod.ev_charge_window(0, prices, 80.0, 0), [12, 13, 14])


class TestPvNowcastOverlay(unittest.TestCase):
    """In-day KNMI nowcast overlay on the PV forecast (0-4 h replaces AROME, blended seam)."""

    def test_blend_weight_full_until_blend_start(self):
        # Binnen 0..BLEND_START: volledig nowcast.
        self.assertEqual(mod.nowcast_blend_weight(0.0), 1.0)
        self.assertEqual(mod.nowcast_blend_weight(mod.PV_NOWCAST_BLEND_START_H), 1.0)

    def test_blend_weight_ramps_to_zero_at_horizon(self):
        # Lineair uitvloeien tussen BLEND_START (w=1) en HORIZON (w=0).
        mid = (mod.PV_NOWCAST_BLEND_START_H + mod.PV_NOWCAST_HORIZON_H) / 2.0
        self.assertAlmostEqual(mod.nowcast_blend_weight(mid), 0.5, places=6)
        self.assertEqual(mod.nowcast_blend_weight(mod.PV_NOWCAST_HORIZON_H), 0.0)

    def test_blend_weight_zero_outside_window(self):
        # Outside [0, horizon]: no nowcast (fall back to AROME).
        self.assertEqual(mod.nowcast_blend_weight(-0.25), 0.0)
        self.assertEqual(mod.nowcast_blend_weight(mod.PV_NOWCAST_HORIZON_H + 1.0), 0.0)

    def test_overlay_disabled_returns_empty(self):
        # Flag off => empty overlay, whatever the DB holds.
        with patch.object(mod, "PV_NOWCAST_OVERLAY", False):
            self.assertEqual(mod.load_nowcast_overlay(MagicMock(), datetime(2026, 8, 5, 12, 0)), {})

    def test_overlay_stale_run_falls_back(self):
        # Newest run older than the max age => empty overlay (AROME fallback).
        now = datetime(2026, 8, 5, 12, 0)
        stale = now - timedelta(minutes=mod.PV_NOWCAST_MAX_AGE_MIN + 30)
        conn = MagicMock()
        conn.cursor.return_value.fetchone.return_value = (stale,)
        with patch.object(mod, "PV_NOWCAST_OVERLAY", True):
            self.assertEqual(mod.load_nowcast_overlay(conn, now), {})


class TestPvClearskySplit(unittest.TestCase):
    """Clear sky per roof side: display only, and it must not be able to touch `r`."""

    FAKE = {"deg": {"40": {"r_m": 0.96, "r_a": 0.30,
                           "pcs_m": 0.80, "pcs_a": 0.70,
                           "pcs_m_e": 0.60, "pcs_a_e": 0.10,
                           "pcs_m_w": 0.25, "pcs_a_w": 0.65}},
            "meta": {"clamp": [0.5, 1.15]}}

    def _patched(self, cal=None):
        return (patch.object(mod, "PV_CLEARSKY_CALIB", True),
                patch.object(mod, "_pv_calib_cache", cal if cal is not None else self.FAKE),
                patch.object(mod, "_solar_elevation_deg", lambda dt, *a, **k: 40.2),
                patch.object(mod, "_solar_noon", lambda d: 13.7))

    def test_morning_favours_east_afternoon_favours_west(self):
        """The whole reason for the split: the east roof delivers in the morning, the west roof in the afternoon."""
        with contextlib.ExitStack() as st:
            for p_ in self._patched():
                st.enter_context(p_)
            e_m, w_m = mod.pv_clearsky_split(datetime(2026, 7, 15, 10, 0))
            e_a, w_a = mod.pv_clearsky_split(datetime(2026, 7, 15, 16, 0))
        self.assertGreater(e_m, w_m)
        self.assertGreater(w_a, e_a)

    def test_old_calibration_without_split_keys_returns_none(self):
        """A calibration from before this change must not crash, it just gives no lines."""
        old = {"deg": {"40": {"r_m": 1.0, "r_a": 1.0, "pcs_m": 0.8, "pcs_a": 0.7}},
               "meta": {"clamp": [0.5, 1.15]}}
        with contextlib.ExitStack() as st:
            for p_ in self._patched(old):
                st.enter_context(p_)
            self.assertEqual(mod.pv_clearsky_split(datetime(2026, 7, 15, 10, 0)), (None, None))

    def test_disabled_returns_none(self):
        with patch.object(mod, "PV_CLEARSKY_CALIB", False):
            self.assertEqual(mod.pv_clearsky_split(datetime(2026, 7, 15, 12, 0)), (None, None))

    def test_night_is_a_real_zero_not_a_missing_value(self):
        """None = "this calibration does not know the split"; night = 0.0.

        Without that distinction the backfill wrote NULL for every night slot, and then the chart
        has gaps at night while the total clear-sky line runs along the bottom there.
        """
        with contextlib.ExitStack() as st:
            for p_ in self._patched():
                st.enter_context(p_)
            with patch.object(mod, "_solar_elevation_deg", lambda dt, *a, **k: 2.0):
                self.assertEqual(mod.pv_clearsky_split(datetime(2026, 7, 15, 5, 0)), (0.0, 0.0))

    def test_never_negative(self):
        neg = {"deg": {"40": {"pcs_m_e": 0.10, "pcs_m_e_b": -1.0,
                              "pcs_m_w": 0.10, "pcs_m_w_b": -1.0,
                              "pcs_a_e": 0.10, "pcs_a_w": 0.10}},
               "meta": {"clamp": [0.5, 1.15]}}
        with contextlib.ExitStack() as st:
            for p_ in self._patched(neg):
                st.enter_context(p_)
            e, w = mod.pv_clearsky_split(datetime(2026, 6, 21, 10, 0))
        self.assertGreaterEqual(e, 0.0)
        self.assertGreaterEqual(w, 0.0)

    def test_split_does_not_touch_the_forecast_factor(self):
        """The safeguard of this change: `r` drives the LP and must stay identical.

        pv_clearsky_split is deliberately a SEPARATE function; this test fails as soon as someone
        weaves the split into pv_clearsky_calib after all and takes r along.
        """
        with contextlib.ExitStack() as st:
            for p_ in self._patched():
                st.enter_context(p_)
            r_before, _ = mod.pv_clearsky_calib(datetime(2026, 7, 15, 10, 0))
            mod.pv_clearsky_split(datetime(2026, 7, 15, 10, 0))
            r_after, _ = mod.pv_clearsky_calib(datetime(2026, 7, 15, 10, 0))
        self.assertEqual(r_before, 0.96)
        self.assertEqual(r_before, r_after)


class TestPvClearskyCalib(unittest.TestCase):
    """Clear-sky calibration: correction factor per sun elevation + measured clear-sky PV, with clamp."""

    def test_disabled_returns_neutral(self):
        with patch.object(mod, "PV_CLEARSKY_CALIB", False):
            self.assertEqual(mod.pv_clearsky_calib(datetime(2026, 7, 15, 12, 0)), (1.0, None))

    def test_low_sun_no_correction(self):
        with patch.object(mod, "PV_CLEARSKY_CALIB", True), \
             patch.object(mod, "_solar_elevation_deg", lambda dt, *a, **k: 2.0):
            self.assertEqual(mod.pv_clearsky_calib(datetime(2026, 7, 15, 5, 0)), (1.0, None))

    def test_lookup_morning_vs_afternoon_and_clamp(self):
        fake = {"deg": {"40": {"r_m": 0.96, "r_a": 0.30, "pcs_m": 0.74, "pcs_a": 0.62}},
                "meta": {"clamp": [0.5, 1.15]}}
        with patch.object(mod, "PV_CLEARSKY_CALIB", True), \
             patch.object(mod, "_pv_calib_cache", fake), \
             patch.object(mod, "_solar_elevation_deg", lambda dt, *a, **k: 40.2), \
             patch.object(mod, "_solar_noon", lambda d: 13.7):
            # morning (before solar noon) -> r_m / pcs_m
            r, p = mod.pv_clearsky_calib(datetime(2026, 7, 15, 10, 0))
            self.assertAlmostEqual(r, 0.96); self.assertAlmostEqual(p, 0.74)
            # afternoon -> r_a=0.30 is clamped to 0.5, pcs_a untouched
            r2, p2 = mod.pv_clearsky_calib(datetime(2026, 7, 15, 16, 0))
            self.assertAlmostEqual(r2, 0.5); self.assertAlmostEqual(p2, 0.62)

    def test_season_term_lowers_clearsky_toward_midsummer(self):
        """At equal sun elevation the array yields less around the solstice.

        Regression: without this term the clear sky in August sat 4-8% BELOW the actual yield
        (11 and 12 August 2026), which a ceiling cannot do. pcs_m_b is negative, so high
        declination (June) pushes the line down.
        """
        fake = {"deg": {"40": {"r_m": 1.0, "r_a": 1.0, "pcs_m": 1.00, "pcs_a": 1.00,
                               "pcs_m_b": -0.010, "pcs_a_b": -0.010}},
                "meta": {"clamp": [0.5, 1.15]}}
        with patch.object(mod, "PV_CLEARSKY_CALIB", True), \
             patch.object(mod, "_pv_calib_cache", fake), \
             patch.object(mod, "_solar_elevation_deg", lambda dt, *a, **k: 40.0), \
             patch.object(mod, "_solar_noon", lambda d: 13.7):
            # 21 juni: declinatie ~ +23,4 -> 1.00 - 0.010*23.4
            _, midsummer = mod.pv_clearsky_calib(datetime(2026, 6, 21, 10, 0))
            # 22 March = day 81 -> declination exactly 0 in this formula -> unchanged
            _, equinox = mod.pv_clearsky_calib(datetime(2026, 3, 22, 10, 0))

        self.assertLess(midsummer, equinox)
        self.assertAlmostEqual(midsummer, 0.766, places=2)
        self.assertAlmostEqual(equinox, 1.00, places=2)

    def test_calibration_without_slope_stays_flat(self):
        """An old calibration without pcs_*_b must not break or shift."""
        fake = {"deg": {"40": {"r_m": 1.0, "r_a": 1.0, "pcs_m": 0.80, "pcs_a": 0.80}},
                "meta": {"clamp": [0.5, 1.15]}}
        with patch.object(mod, "PV_CLEARSKY_CALIB", True), \
             patch.object(mod, "_pv_calib_cache", fake), \
             patch.object(mod, "_solar_elevation_deg", lambda dt, *a, **k: 40.0), \
             patch.object(mod, "_solar_noon", lambda d: 13.7):
            _, june = mod.pv_clearsky_calib(datetime(2026, 6, 21, 10, 0))
            _, december = mod.pv_clearsky_calib(datetime(2026, 12, 21, 10, 0))

        self.assertAlmostEqual(june, 0.80)
        self.assertAlmostEqual(december, 0.80)

    def test_clearsky_never_negative(self):
        """Extending into winter must not push the line below zero."""
        fake = {"deg": {"12": {"r_m": 1.0, "r_a": 1.0, "pcs_m": 0.05, "pcs_a": 0.05,
                               "pcs_m_b": -0.010, "pcs_a_b": -0.010}},
                "meta": {"clamp": [0.5, 1.15]}}
        with patch.object(mod, "PV_CLEARSKY_CALIB", True), \
             patch.object(mod, "_pv_calib_cache", fake), \
             patch.object(mod, "_solar_elevation_deg", lambda dt, *a, **k: 12.0), \
             patch.object(mod, "_solar_noon", lambda d: 13.7):
            _, pcs = mod.pv_clearsky_calib(datetime(2026, 6, 21, 10, 0))

        self.assertGreaterEqual(pcs, 0.0)


class TestNowcastFalseZero(unittest.TestCase):
    """False-zero guard: ~0 nowcast with the sun up = missing satellite data -> AROME (no blend)."""

    def test_zero_with_sun_up_is_false_zero(self):
        # sun clearly up (>8 deg) and nowcast ~0 -> false zero
        self.assertTrue(mod.nowcast_false_zero(0.0, 20.0))
        self.assertTrue(mod.nowcast_false_zero(0.005, 12.0))

    def test_low_but_real_cloud_is_not_false_zero(self):
        # overcast gives low but > threshold -> real data, do blend
        self.assertFalse(mod.nowcast_false_zero(0.05, 20.0))
        self.assertFalse(mod.nowcast_false_zero(0.5, 40.0))

    def test_zero_at_low_sun_is_legit(self):
        # sun (still) low -> 0 is legitimate (night/twilight), no false zero
        self.assertFalse(mod.nowcast_false_zero(0.0, 3.0))
        self.assertFalse(mod.nowcast_false_zero(0.0, mod.PV_NOWCAST_FALSEZERO_ELEV))
        self.assertFalse(mod.nowcast_false_zero(None, 30.0))


# ══════════════════════════════════════════════════════════════════════════════
# Cost-simulation report: SoC correction, tariff split, EV in the baseline
#
# Written after the 2026-08-18 report read "Saving A vs D: -0.4735" while the battery was in
# fact earning money. Three separate faults produced that line: the A-vs-D figure summed a
# battery effect and a tariff effect, the reference tariff was a hardcoded 0.26 that sat below
# every quarter of the live dynamic price, and the SoC correction priced a drained battery at
# the flat mean of the horizon instead of at what refilling it costs.
# ══════════════════════════════════════════════════════════════════════════════
class TestRefillPrice(unittest.TestCase):

    @staticmethod
    def _slot(hour, price, bat=0.0, day=8):
        s = mod.HourSlot(dt=datetime(2026, 5, day, hour, 0), price_eur_kwh=price)
        s.bat_kwh = bat
        return s

    def test_uses_the_charge_weighted_price_not_the_flat_mean(self):
        # charging happens only in the cheap slot; the flat mean sits far above it
        sched = [self._slot(2, 0.05, bat=4.0), self._slot(18, 0.45), self._slot(19, 0.45)]
        flat = sum(x.import_price() for x in sched) / len(sched)
        self.assertAlmostEqual(mod._refill_price(sched), sched[0].import_price(), places=9)
        self.assertLess(mod._refill_price(sched), flat - 0.10)

    def test_weights_by_charged_energy(self):
        sched = [self._slot(2, 0.10, bat=3.0), self._slot(3, 0.20, bat=1.0)]
        want = (3.0 * sched[0].import_price() + 1.0 * sched[1].import_price()) / 4.0
        self.assertAlmostEqual(mod._refill_price(sched), want, places=9)

    def test_falls_back_to_the_cheapest_quarter_when_nothing_charges(self):
        sched = [self._slot(h, 0.10 * (h + 1)) for h in range(8)]   # no charging at all
        want = (sched[0].import_price() + sched[1].import_price()) / 2.0   # 8 // 4 = 2 slots
        self.assertAlmostEqual(mod._refill_price(sched), want, places=9)


class TestFixedReference(unittest.TestCase):
    """The reference fixed tariff comes from energy_tariffs.ref_fixed_*, date-versioned."""

    def test_period_with_a_checked_quote(self):
        imp, exp = mod.fixed_reference_for(date(2026, 8, 18))
        self.assertAlmostEqual(imp, 0.27, places=6)
        self.assertAlmostEqual(exp, 0.27, places=6)   # saldering: export == import

    def test_period_without_a_quote_returns_none(self):
        # from 2027-01-01 saldering is gone, so export != import and no quote has been checked
        self.assertEqual(mod.fixed_reference_for(date(2027, 6, 1)), (None, None))

    def test_no_module_level_constant_survives(self):
        # the value used to be a bare 0.26 in the source; it must not creep back
        self.assertFalse(hasattr(mod, "FIXED_TARIFF_EUR_KWH"))
        self.assertFalse(hasattr(mod, "FIXED_EXPORT_EUR_KWH"))


class TestSimulateAndReport(unittest.TestCase):

    @staticmethod
    def _sched(year=2026, month=5, soc_start=80.0, soc_end=60.0):
        """Two slots: charge cheap at 02:00, discharge into an expensive 18:00."""
        out = []
        for hour, price, bat, grid in ((2, 0.05, 2.0, 2.0), (18, 0.45, -4.0, -3.0)):
            s = mod.HourSlot(dt=datetime(year, month, 8, hour, 0), price_eur_kwh=price)
            s.bat_kwh, s.grid_kwh = bat, grid
            s.load_kwh, s.pv_kwh, s.ev_kwh, s.pv_curtail_kwh = 0.5, 0.0, 0.0, 0.0
            s.cost_eur = grid * (s.import_price() if grid > 0 else s.export_price())
            fi, fe = mod.fixed_reference_for(s.dt.date())
            s.cost_fixed_eur = 0.0 if fi is None else grid * (fi if grid > 0 else fe)
            s.baseline_grid_kwh = s.load_kwh - s.pv_kwh
            s.baseline_cost_eur = s.baseline_grid_kwh * s.import_price()
            s.baseline_cost_fixed_eur = 0.0 if fi is None else s.baseline_grid_kwh * fi
            out.append(s)
        out[0].soc_start_pct, out[0].soc_end_pct = soc_start, soc_start
        out[-1].soc_start_pct, out[-1].soc_end_pct = soc_start, soc_end
        return out

    def test_decomposition_adds_up(self):
        r = mod.simulate_and_report(self._sched())
        self.assertAlmostEqual(r["saving_vs_baseline"] + r["tariff_effect"],
                               r["saving_dynamic_vs_fixed"], places=9)

    def test_scenario_c_is_corrected_in_its_own_tariff_world(self):
        r = mod.simulate_and_report(self._sched())
        ref, _ = mod.fixed_reference_for(date(2026, 5, 8))
        self.assertAlmostEqual(r["c_cost_adj"], r["c_cost"] - r["delta_soc_kwh"] * ref, places=9)
        # and that must NOT be the dynamic correction, or the fix did nothing
        dynamic = r["c_cost"] - r["delta_soc_kwh"] * r["refill_price"]
        self.assertNotAlmostEqual(r["c_cost_adj"], dynamic, places=4)

    def test_drained_battery_is_charged_at_the_refill_price(self):
        r = mod.simulate_and_report(self._sched())
        self.assertLess(r["delta_soc_kwh"], 0.0)                       # battery ends lower
        self.assertGreater(r["a_cost_adj"], r["a_cost"])               # so A carries a refill cost
        self.assertAlmostEqual(r["a_cost_adj"],
                               r["a_cost"] - r["delta_soc_kwh"] * r["refill_price"], places=9)

    def test_report_omits_c_and_d_without_a_reference(self):
        r = mod.simulate_and_report(self._sched(year=2027, month=6))
        for key in ("c_cost", "c_import", "c_export", "d_cost", "d_import", "d_export",
                    "c_cost_adj", "tariff_effect", "saving_dynamic_vs_fixed"):
            self.assertIsNone(r[key], key + " must be NULL without a checked quote")
        # A vs B does not depend on the reference and must survive
        self.assertIsNotNone(r["saving_vs_baseline"])

    def test_scenario_c_shares_the_grid_flows_of_a(self):
        r = mod.simulate_and_report(self._sched())
        self.assertAlmostEqual(r["c_import"], r["a_import"], places=9)
        self.assertAlmostEqual(r["c_export"], r["a_export"], places=9)


class TestBaselineIncludesEv(_ScenarioBase):
    """B/D described a house without the car, handing A the EV's whole import as a phantom loss."""

    @classmethod
    def setUpClass(cls):
        cls._run(soc=22.0, rad=_build_radiation(cloud_flat(100)),
                 prices=prices_make(cheap_h=[2, 3, 4, 5]), ev_soc=30.0, start_h=22)

    def test_the_scenario_really_charges_an_ev(self):
        self.assertGreater(self.ev, 0.5)

    def test_baseline_grid_covers_load_plus_ev_minus_pv(self):
        gross_pv = sum(s.pv_kwh + s.pv_curtail_kwh for s in self.slots)
        demand   = sum(s.load_kwh + s.ev_kwh       for s in self.slots)
        self.assertAlmostEqual(sum(s.baseline_grid_kwh for s in self.slots),
                               demand - gross_pv, places=6)


# ══════════════════════════════════════════════════════════════════════════════
# Cell wear as a price in the objective, and reporting throughput in units that
# cannot be misread.
#
# The wear term replaces a 1e-4 tie-breaker that was ~370x too small to mean anything. It is
# calibrated on the actual cells: EUR 1200 for 16 x EVE MB31/LF314 314Ah, spec >=8000 cycles to
# 70% SOH, so 8000 x 16 kWh = 128 000 kWh of cell-side discharge for EUR 1200.
# ══════════════════════════════════════════════════════════════════════════════
class TestCellWearPrice(unittest.TestCase):

    def test_full_cost_reference_derives_from_cell_cost_and_cycle_life(self):
        from common import battery_constants as bc
        self.assertAlmostEqual(
            bc.BAT_WEAR_FULL_EUR_KWH,
            bc.BAT_CELL_PACK_EUR / (bc.BAT_CYCLE_LIFE_EFC * bc.BAT_CAPACITY_KWH), places=12)
        self.assertAlmostEqual(bc.BAT_WEAR_FULL_EUR_KWH, 0.009375, places=9)

    def test_optimizer_default_follows_the_constant(self):
        from common import battery_constants as bc
        self.assertAlmostEqual(mod.BAT_WEAR_EUR_KWH, bc.BAT_WEAR_EUR_KWH, places=12)

    def test_the_price_used_is_a_tiebreaker_not_the_full_cost(self):
        # The cells are paid for and the 8000-cycle budget lasts ~32 years at this usage, so
        # calendar ageing ends them first: an extra cycle moves no replacement date. Charging
        # full cost would spend real grid euros to avoid a cost that is not incurred.
        from common import battery_constants as bc
        self.assertLess(bc.BAT_WEAR_EUR_KWH, bc.BAT_WEAR_FULL_EUR_KWH / 10)

    def test_it_is_still_bigger_than_the_nudge_it_replaced(self):
        # Exactly zero would be worse than before: the old 1e-4 EUR/kW on a 0.25 h slot
        # (= 2.5e-5 EUR/kWh) existed to stop the LP flip-flopping between equal optima.
        self.assertGreater(mod.BAT_WEAR_EUR_KWH, 2.5e-5)


class TestChargeGridMargin(unittest.TestCase):
    """The remaining brake on cycling, lowered on measured evidence rather than feel."""

    def test_default_is_the_value_the_rolling_replay_settled_on(self):
        self.assertAlmostEqual(mod.CHARGE_GRID_MIN_MARGIN_EUR_KWH, 0.005, places=9)

    def test_it_is_env_overridable_for_replays(self):
        import importlib
        with patch.dict(os.environ, {"CHARGE_GRID_MIN_MARGIN_EUR_KWH": "0.02"}):
            reloaded = importlib.reload(mod)
            self.assertAlmostEqual(reloaded.CHARGE_GRID_MIN_MARGIN_EUR_KWH, 0.02, places=9)
        importlib.reload(mod)   # restore the default for every other test


class TestThroughputPerDay(unittest.TestCase):
    """Reported per day and per leg, because the raw sum over the horizon reads 4x too big."""

    @staticmethod
    def _schedule(n_slots, step_pct):
        """First half charges by step_pct per slot, second half discharges by the same."""
        out, soc = [], 20.0
        for i in range(n_slots):
            s = mod.HourSlot(dt=datetime(2026, 8, 18, 0, 0) + timedelta(minutes=15 * i))
            d = step_pct if i < n_slots // 2 else -step_pct
            s.soc_start_pct, s.soc_end_pct = soc, soc + d
            soc += d
            out.append(s)
        return out

    def test_splits_the_two_legs_and_divides_by_the_horizon(self):
        sched = self._schedule(192, 0.5)          # 48 h, 96 slots up then 96 down
        chg, dis, days = mod.throughput_per_day(sched)
        self.assertAlmostEqual(days, 2.0, places=9)
        self.assertAlmostEqual(chg, 96 * 0.5 / 100.0 * mod.BAT_CAPACITY_KWH / 2.0, places=9)
        self.assertAlmostEqual(dis, chg, places=9)

    def test_daily_figure_is_a_quarter_of_the_raw_two_leg_sum(self):
        # This is the exact trap: raw sum over a 48 h horizon, both legs, was quoted as if it
        # were one day of throughput. 37.3 kWh "cycling" was really 9.3 kWh/day discharged.
        sched = self._schedule(192, 0.5)
        chg, dis, days = mod.throughput_per_day(sched)
        raw_sum = sum(abs(s.soc_end_pct - s.soc_start_pct) for s in sched) / 100.0 * mod.BAT_CAPACITY_KWH
        self.assertAlmostEqual(raw_sum, 4 * dis, places=9)

    def test_no_movement_is_zero_not_a_divide_by_zero(self):
        sched = self._schedule(8, 0.0)
        chg, dis, days = mod.throughput_per_day(sched)
        self.assertEqual((chg, dis), (0.0, 0.0))
        self.assertGreater(days, 0.0)


class TestWearSuppressesCycling(_ScenarioBase):
    """A wear price the LP can see must reduce cycling; at zero it must not interfere."""

    @classmethod
    def setUpClass(cls):
        cls.kwargs = dict(soc=55.0, rad=_build_radiation(cloud_flat(40)),
                          prices=prices_make(), start_h=0)

    def _cycled(self, wear):
        with patch.object(mod, "BAT_WEAR_EUR_KWH", wear):
            slots, st = run_scenario(**self.kwargs)
        self.assertEqual(st, "OK")
        _, dis, _ = mod.throughput_per_day(slots)
        return dis

    def test_expensive_wear_cycles_less_than_free_wear(self):
        free = self._cycled(0.0)
        dear = self._cycled(0.30)          # absurd price on purpose: effect must be unambiguous
        self.assertLess(dear, free, "a wear price must make the LP discharge less")

    def test_zero_wear_still_cycles(self):
        self.assertGreater(self._cycled(0.0), 0.1, "scenario must actually use the battery")


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows
    def execute(self, *a, **k):
        pass
    def fetchall(self):
        return self._rows
    def close(self):
        pass


class _FakeConn:
    def __init__(self, rows):
        self._rows = rows
    def cursor(self):
        return _FakeCursor(self._rows)


class TestPriceBackfill(unittest.TestCase):
    """Regression 2026-09-14: EnergyZero 504 -> empty price dict -> every slot fell back to the
    0.15 median-of-nothing (all-in 0.27), which mispriced the 08:00 peak and flipped the action to
    LOAD_FIRST. The fix fills missing slots from electricity_prices (the day-ahead prices already
    there)."""

    TODAY = date(2026, 9, 14)
    TOMORROW = date(2026, 9, 15)

    def _rows(self):
        # 08:00 = idx 32, 08:15 = idx 33 today; 00:00 tomorrow = idx 96.
        return [
            (datetime(2026, 9, 14, 8, 0), 0.413142),
            (datetime(2026, 9, 14, 8, 15), 0.361076),
            (datetime(2026, 9, 15, 0, 0), 0.250000),
        ]

    def test_empty_fetch_is_filled_from_db(self):
        prices = {}
        n = mod.backfill_prices_from_db(_FakeConn(self._rows()), prices,
                                        self.TODAY, self.TOMORROW)
        self.assertEqual(n, 3)
        self.assertAlmostEqual(prices[32], 0.413142)   # 08:00, not 0.15
        self.assertAlmostEqual(prices[33], 0.361076)   # 08:15
        self.assertAlmostEqual(prices[96], 0.250000)   # tomorrow 00:00

    def test_live_values_are_never_overwritten(self):
        prices = {32: 0.99}                            # fresh live price for 08:00
        mod.backfill_prices_from_db(_FakeConn(self._rows()), prices,
                                    self.TODAY, self.TOMORROW)
        self.assertEqual(prices[32], 0.99)             # stays the live value
        self.assertAlmostEqual(prices[33], 0.361076)   # gat wél gevuld

    def test_nothing_missing_is_a_noop(self):
        prices = {i: 0.30 for i in range(192)}
        n = mod.backfill_prices_from_db(_FakeConn(self._rows()), prices,
                                        self.TODAY, self.TOMORROW)
        self.assertEqual(n, 0)

    def test_db_failure_is_swallowed(self):
        class _BoomConn:
            def cursor(self):
                raise RuntimeError("db down")
        prices = {}
        n = mod.backfill_prices_from_db(_BoomConn(), prices,
                                        self.TODAY, self.TOMORROW)
        self.assertEqual(n, 0)          # no crash, no slots filled



class TestAdaptiveFloor(unittest.TestCase):
    """Ratchet logic of the adaptive SoC floor (decide_soc_floor). Only up, on a bottom taper,
    with a rate limiter and a cap."""

    def test_raises_on_floor_taper(self):
        new, act = mod.decide_soc_floor(20.0, 20.0, [19.9], hours_since_update=10)
        self.assertEqual(act, "raise")
        self.assertEqual(new, 22.0)

    def test_rate_limited_within_interval(self):
        new, act = mod.decide_soc_floor(20.0, 20.0, [19.9], hours_since_update=2)
        self.assertIsNone(act)
        self.assertEqual(new, 20.0)

    def test_taper_far_above_floor_ignored(self):
        # a taper at high SoC (e.g. a transient) must not raise the floor
        new, act = mod.decide_soc_floor(20.0, 20.0, [55.0], hours_since_update=10)
        self.assertIsNone(act)
        self.assertEqual(new, 20.0)

    def test_no_taper_no_change(self):
        new, act = mod.decide_soc_floor(24.0, 20.0, [], hours_since_update=10)
        self.assertIsNone(act)
        self.assertEqual(new, 24.0)

    def test_cap_reached_signals_but_does_not_exceed(self):
        new, act = mod.decide_soc_floor(30.0, 20.0, [29.9], hours_since_update=10)
        self.assertEqual(act, "cap")
        self.assertEqual(new, 30.0)

    def test_never_exceeds_cap_on_raise(self):
        new, act = mod.decide_soc_floor(29.0, 20.0, [28.9], hours_since_update=10)
        self.assertEqual(act, "raise")
        self.assertEqual(new, 30.0)   # 29+2 clamped to cap 30




class TestWpPlanInLoad(unittest.TestCase):
    """wp_control's planned heat-pump electricity replaces the estimated heat-pump share of the load."""

    def test_swaps_the_heat_pump_share(self):
        load, res = mod.apply_wp_plan(0.50, 0.20, 0.35)
        self.assertAlmostEqual(load, 0.65)
        self.assertAlmostEqual(res, 0.35)

    def test_no_plan_leaves_the_estimate(self):
        self.assertEqual(mod.apply_wp_plan(0.50, 0.20, None), (0.50, 0.20))

    def test_never_below_the_floor(self):
        load, _ = mod.apply_wp_plan(0.10, 0.40, 0.0)
        self.assertAlmostEqual(load, 0.05 * mod.SLOT_H)

    def _conn(self, made, rows):
        cur = MagicMock()
        cur.fetchone.return_value = (made,)
        cur.fetchall.return_value = rows
        conn = MagicMock(); conn.cursor.return_value = cur
        return conn

    def test_fresh_plan_is_used(self):
        now = datetime(2026, 11, 3, 13, 0)
        plan = mod.load_wp_plan(self._conn(now - timedelta(minutes=4), [(now, 0.25)]), now)
        self.assertEqual(plan, {now: 0.25})

    def test_stale_plan_is_ignored(self):
        now = datetime(2026, 11, 3, 13, 0)
        self.assertEqual(mod.load_wp_plan(self._conn(now - timedelta(hours=2), [(now, 0.25)]), now), {})

    def test_db_error_is_ignored(self):
        conn = MagicMock(); conn.cursor.side_effect = RuntimeError("down")
        self.assertEqual(mod.load_wp_plan(conn, datetime(2026, 11, 3, 13)), {})


class TestRollingSnapshotSeesWpPlan(unittest.TestCase):
    """The dashboard's predicted line is the rolling replay's slot loads. Until 2026-11-19 the
    snapshot was built without the heat pump plan, so it kept the 14-day historical WP share:
    36 kWh of load against 26 with the plan, ~3 euro too high. The replay has to carry the plan
    into every solve, and the stored load has to move with it."""

    N = 8

    def _replay(self, wp_plan):
        okw = dict(prices=prices_make(), radiation=_build_radiation(cloud_flat(8)),
                   load_profile=LOAD_NORM, today=TODAY, mode="DYNAMIC_PRICE",
                   ref_temp_by_hour=REF_TEMP, wp_plan=wp_plan)
        return mod.rolling_replay(start_qtr=0, end_qtr=self.N, initial_soc_pct=50.0, optimise_kwargs=okw)

    def _slots(self):
        start = datetime.combine(TODAY, datetime.min.time())
        return [start + timedelta(minutes=15 * k) for k in range(self.N)]

    def test_every_solve_gets_the_plan(self):
        seen, real = [], mod.optimise

        def spy(**kw):
            seen.append(kw.get("wp_plan"))
            return real(**kw)

        plan = {t: 0.2 for t in self._slots()}
        with patch.object(mod, "optimise", side_effect=spy):
            self._replay(plan)
        self.assertEqual(len(seen), self.N)
        self.assertTrue(all(s == plan for s in seen))

    def test_stored_load_follows_the_plan(self):
        low  = self._replay({t: 0.0 for t in self._slots()})
        high = self._replay({t: 0.5 for t in self._slots()})
        for (dt, _a, _pv, load_lo, _g, _c), (_d, _b, _p, load_hi, _h, _e) in zip(low, high):
            self.assertAlmostEqual(load_hi - load_lo, 0.5, places=6, msg=str(dt))


# ══════════════════════════════════════════════════════════════════════════════
# PV shade mask: fit (pv_shade_fit) and its use in the optimizer
# ══════════════════════════════════════════════════════════════════════════════
import pv_shade_fit as psf                    # noqa: E402
from common import pv_shade as ps             # noqa: E402

_PANEL = {"kwp_e": 3.12, "kwp_w": 3.12, "pr": 0.93, "noct": 47.0, "tcoef": 0.0048, "peak": 5.2,
          "total_kwp": 6.24, "eff_cal": 0.70}


class TestPvShadeRawFormulas(unittest.TestCase):

    def test_arome_raw_matches_the_optimizer_hourly_formula_per_quarter(self):
        """Fit and forecast must use the same estimate, or the mask corrects the wrong thing."""
        radiation = {"2026-07-16T13:00": {"gti_east": 400.0, "gti_west": 300.0, "knmi_temp_c": 20.0}}
        with patch.object(mod, "_pv_geometry_factor", return_value=1.0):
            # flat neighbours absent -> the quarter equals the current hour
            q = mod.estimate_pv_kwh_per_quarter(radiation, datetime(2026, 7, 16, 12, 15), 1)
        self.assertAlmostEqual(psf.arome_raw_kwh(400.0, 300.0, 20.0, _PANEL), q, places=6)

    def test_nowcast_raw_is_read_knmis_formula_without_horizon(self):
        # (1000/1000) * 6.24 * 0.70 * 0.25 = 1.092, as in read_knmi's store()
        self.assertAlmostEqual(psf.nowcast_raw_kwh(1000.0, _PANEL), 1.092, places=4)

    def test_clear_days_need_65_percent_of_the_clear_sky_reference(self):
        d1, d2 = datetime(2026, 11, 9, 12), datetime(2026, 11, 8, 12)
        actual = {d1: 7.0, d2: 3.0}
        clearsky = {d1: 10.0, d2: 10.0}
        self.assertEqual(psf.clear_days(actual, clearsky), {d1.date()})


class TestPvShadeFitGrid(unittest.TestCase):

    def _samples(self):
        """South-west below 15 deg is shaded (ratio 0.3); everywhere else the forecast is right."""
        s = []
        for az in range(90, 271, 2):
            for el in range(4, 40):
                s.append((float(el), float(az), 0.3 if (200 <= az <= 230 and el < 15) else 1.0))
        return s

    def test_it_learns_the_shade(self):
        g = psf.fit_grid(self._samples(), cap=1.0)
        self.assertLess(g[(215, 10)][0], 0.45)
        self.assertGreater(g[(140, 10)][0], 0.9)       # the open south-east stays open

    def test_it_keeps_the_old_correction_where_it_has_never_seen_the_sun(self):
        g = psf.fit_grid(self._samples(), cap=1.0)
        f, w = g[(20, 10)]                              # north-north-east: no samples at all
        self.assertAlmostEqual(f, ps.prior_factor(10, 20), places=3)
        self.assertLess(w, 1e-3)

    def test_the_cap_holds(self):
        g = psf.fit_grid([(20.0, 120.0, 2.0)] * 50, cap=1.3)
        self.assertLessEqual(max(f for f, _ in g.values()), 1.3)

    def test_no_samples_gives_the_old_correction_everywhere(self):
        g = psf.fit_grid([], cap=1.0)
        self.assertAlmostEqual(g[(100, 12)][0], ps.prior_factor(12, 100))
        self.assertEqual(len(g), (360 // ps.AZ_STEP) * (ps.EL_MAX // ps.EL_STEP + 1))


class TestPvShadeRefit(unittest.TestCase):
    NOW = datetime(2026, 11, 10, 14, 0)

    def test_a_fresh_mask_is_not_refitted(self):
        conn = MagicMock()
        with patch.object(psf, "ensure_table"), \
             patch.object(psf, "mask_age_days", return_value=2.0), \
             patch.object(psf, "collect_samples") as cs:
            self.assertFalse(psf.maybe_refit(conn, self.NOW, _PANEL, 52.0, 5.0, 7))
        cs.assert_not_called()

    def test_an_old_or_missing_mask_is_refitted_for_both_sources(self):
        conn = MagicMock()
        with patch.object(psf, "ensure_table"), \
             patch.object(psf, "mask_age_days", return_value=None), \
             patch.object(psf, "collect_samples", return_value={"arome": [], "nowcast": []}), \
             patch.object(psf, "write_mask") as wm:
            self.assertTrue(psf.maybe_refit(conn, self.NOW, _PANEL, 52.0, 5.0, 7))
        self.assertEqual(sorted(c.args[1] for c in wm.call_args_list), ["arome", "nowcast"])

    def test_a_failing_fit_never_raises_and_keeps_the_old_mask(self):
        conn = MagicMock()
        with patch.object(psf, "ensure_table"), \
             patch.object(psf, "mask_age_days", return_value=None), \
             patch.object(psf, "collect_samples", side_effect=RuntimeError("db")), \
             patch.object(psf, "write_mask") as wm:
            self.assertFalse(psf.maybe_refit(conn, self.NOW, _PANEL, 52.0, 5.0, 7))
        wm.assert_not_called()
        conn.rollback.assert_called_once()

    def test_write_replaces_the_whole_source_in_one_commit(self):
        conn, cur = MagicMock(), MagicMock()
        conn.cursor.return_value = cur
        psf.write_mask(conn, "arome", {(120, 10): (0.8, 5.0)}, self.NOW)
        self.assertIn("DELETE", cur.execute.call_args.args[0])
        rows = cur.executemany.call_args.args[1]
        self.assertEqual(rows, [("arome", 120, 10, 0.8, 5.0, self.NOW)])
        conn.commit.assert_called_once()


class TestPvShadeInOptimizer(unittest.TestCase):

    def test_with_a_mask_r_is_skipped(self):
        """The mask is fitted on the AROME forecast and holds its bias; r on top counts it twice."""
        self.assertEqual(mod.apply_pv_calibration(1.0, 0.8, None, True), (1.0, "AROME_SHADE"))

    def test_without_a_mask_r_is_applied_as_before(self):
        self.assertEqual(mod.apply_pv_calibration(1.0, 0.8, None, False), (0.8, "AROME_CALIB"))
        self.assertEqual(mod.apply_pv_calibration(1.0, 1.0, None, False), (1.0, None))

    def test_the_nowcast_is_left_alone_either_way(self):
        self.assertEqual(mod.apply_pv_calibration(1.0, 0.8, "KNMI_NOWCAST", True), (1.0, "KNMI_NOWCAST"))
        self.assertEqual(mod.apply_pv_calibration(1.0, 0.8, "NOWCAST_BLEND", False), (1.0, "NOWCAST_BLEND"))

    def test_geometry_factor_uses_the_mask_when_loaded(self):
        t = datetime(2026, 11, 10, 9, 30)
        mask = {"cap": 1.0, "v": {(a, e): 0.77 for a in range(0, 360, 5) for e in range(0, 71)}}
        with patch.object(mod, "_SHADE_MASK", mask):
            self.assertAlmostEqual(mod._pv_geometry_factor(t), 0.77)

    def test_geometry_factor_falls_back_to_the_horizon_factor(self):
        t = datetime(2026, 11, 10, 9, 30)
        with patch.object(mod, "_SHADE_MASK", None):
            self.assertEqual(mod._pv_geometry_factor(t), mod._pv_horizon_factor(t))

    def test_switched_off_no_mask_is_loaded_and_nothing_is_fitted(self):
        with patch.object(mod, "PV_SHADE_MASK", False), \
             patch.object(mod.pv_shade_fit, "maybe_refit") as mr:
            self.assertIsNone(mod.load_shade_mask(MagicMock(), datetime(2026, 11, 10), refit=True))
        mr.assert_not_called()

    def test_replays_do_not_refit(self):
        with patch.object(mod, "PV_SHADE_MASK", True), \
             patch.object(mod.pv_shade_fit, "maybe_refit") as mr, \
             patch.object(mod.ps, "load_mask", return_value=None):
            mod.load_shade_mask(MagicMock(), datetime(2026, 11, 10), refit=False)
        mr.assert_not_called()


class TestEnergyZeroFetch(unittest.TestCase):
    """Price fetch edge cases seen live on 2026-11-12."""

    @staticmethod
    def _resp(status, payload):
        r = MagicMock()
        r.status_code = status
        r.json.return_value = payload
        if status >= 400:
            r.raise_for_status.side_effect = Exception(f"{status} Client Error")
        return r

    def test_not_yet_published_is_empty_not_an_error(self):
        r = self._resp(404, {"code": 5, "message": "prices do not span the whole requested date"})
        with patch.object(mod.requests, "get", return_value=r):
            self.assertEqual(mod._fetch_quarter_prices_public(date(2026, 11, 13)), {})

    def test_other_404_still_raises(self):
        r = self._resp(404, {"code": 9, "message": "something else"})
        with patch.object(mod.requests, "get", return_value=r):
            with self.assertRaises(Exception):
                mod._fetch_quarter_prices_public(date(2026, 11, 13))

    def test_hourly_fallback_asks_the_local_day(self):
        r = self._resp(200, {"Prices": []})
        with patch.object(mod.requests, "get", return_value=r) as g:
            mod._fetch_hourly_expanded(date(2026, 11, 13))
        params = g.call_args.kwargs["params"]
        want = datetime(2026, 11, 13).astimezone(mod.timezone.utc)
        self.assertEqual(params["fromDate"], want.strftime("%Y-%m-%dT%H:%M:%S.000Z"))

    def test_hourly_fallback_fills_all_96_quarters_of_the_local_day(self):
        start = datetime(2026, 11, 13).astimezone(mod.timezone.utc)
        prices = [{"readingDate": (start + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "price": 0.20 + h / 100} for h in range(25)]   # one hour into the next day
        with patch.object(mod.requests, "get", return_value=self._resp(200, {"Prices": prices})):
            got = mod._fetch_hourly_expanded(date(2026, 11, 13))
        self.assertEqual(sorted(got), list(range(96)))
        self.assertAlmostEqual(got[0], 0.20)        # local 00:00, not tomorrow's midnight
        self.assertAlmostEqual(got[95], 0.43)


class TestZ2mSwitchParse(unittest.TestCase):
    """EV plug read straight from zigbee2mqtt (2026-11-24): payload -> ('on'/'off'/None, W)."""

    def test_on_with_power(self):
        self.assertEqual(mod.parse_z2m_switch(b'{"state":"ON","power":2300.5}'), ("on", 2300.5))

    def test_off(self):
        self.assertEqual(mod.parse_z2m_switch(b'{"state":"OFF","power":0}'), ("off", 0.0))

    def test_missing_or_bad(self):
        self.assertEqual(mod.parse_z2m_switch(b'{"power":"x"}'), (None, None))
        self.assertEqual(mod.parse_z2m_switch(b'not json'), (None, None))
        self.assertEqual(mod.parse_z2m_switch(b'{"state":"TOGGLE"}'), (None, None))


class TestClassifySlot(unittest.TestCase):
    """classify_slot(): the inverter action from the MILP solution of one slot."""

    def test_idle_battery_at_night_is_standby(self):
        # 2026-12-20 01:45: co=0, sb=0 (MIP gap ate the STANDBY reward), no discharge, no PV.
        # The LP meant battery at rest; LOAD_FIRST would drain it into the house.
        self.assertEqual(mod.classify_slot(0, 0, 0.0, 0.0, 0.0, standby_enabled=True), ("STANDBY", 0.0))

    def test_night_discharge_into_house_stays_load_first(self):
        # A small night load the battery really covers (0.05 kWh/slot = 0.2 kW, below LP_DISCHARGE_MIN_KW)
        self.assertEqual(mod.classify_slot(0, 0, 0.0, 0.2, 0.0, standby_enabled=True)[0], "LOAD_FIRST")

    def test_pv_surplus_stays_load_first(self):
        self.assertEqual(mod.classify_slot(0, 0, 0.8, 0.0, 0.8, standby_enabled=True), ("LOAD_FIRST", 0.8))

    def test_standby_disabled_keeps_old_label(self):
        self.assertEqual(mod.classify_slot(0, 0, 0.0, 0.0, 0.0, standby_enabled=False)[0], "LOAD_FIRST")

    def test_other_branches_unchanged(self):
        self.assertEqual(mod.classify_slot(0, 1, 0.0, 0.0, 0.0), ("STANDBY", 0.0))
        self.assertEqual(mod.classify_slot(1, 0, 0.0, 2.0, 0.0)[0], "BATTERY_FIRST+DISCHARGE")
        self.assertEqual(mod.classify_slot(1, 0, 3.0, 0.0, 0.0), ("BATTERY_FIRST+CHARGE", min(3.0, mod.BAT_MAX_CHARGE_KW)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
