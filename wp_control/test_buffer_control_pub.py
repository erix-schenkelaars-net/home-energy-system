"""
test_buffer_control_pub.py — the buffer decision logic (buffer_control.py), on the host, no DB/MQTT.

buffer_control is pure (only datetime), so no stubs are needed. Every test calls the real functions.
"""
import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import buffer_control as bc  # noqa: E402

T0 = datetime(2026, 12, 28, 3, 7)          # inside the quarter starting 03:00


def prices(cheap_at=None, exp_at=None, base=0.25, low=0.18, high=0.40, n=4):
    """A day of quarter prices from 03:00: flat at `base`, with n hours cheap from cheap_at and n hours
    expensive from exp_at."""
    out, q = {}, datetime(2026, 12, 28, 3, 0)
    for i in range(96 + 8):
        s = q + timedelta(minutes=15 * i)
        p = base
        if cheap_at is not None and cheap_at <= s < cheap_at + timedelta(hours=n):
            p = low
        if exp_at is not None and exp_at <= s < exp_at + timedelta(hours=n):
            p = high
        out[s] = p
    return out


CHEAP_NOW = prices(cheap_at=datetime(2026, 12, 28, 3, 0), exp_at=datetime(2026, 12, 28, 17, 0))
EXP_NOW = prices(cheap_at=datetime(2026, 12, 28, 23, 0), exp_at=datetime(2026, 12, 28, 3, 0))
FLAT = prices()


def inputs(pv, **over):
    x = dict(pv=pv, running=True, supply=36.0, ret=31.0, t3=22.0, t7=30.0, room=21.0, sp=21.0)
    x.update(over)
    return x


class TestPriceView(unittest.TestCase):
    def test_cheap_quarter_is_cheap_with_spread(self):
        pv = bc.price_view(CHEAP_NOW, T0)
        self.assertTrue(pv["cheap"]); self.assertFalse(pv["expensive"])
        self.assertAlmostEqual(pv["now"], 0.18)
        self.assertAlmostEqual(pv["spread"], 0.22)

    def test_expensive_quarter_is_expensive(self):
        pv = bc.price_view(EXP_NOW, T0)
        self.assertTrue(pv["expensive"]); self.assertFalse(pv["cheap"])

    def test_flat_prices_have_no_spread(self):
        self.assertEqual(bc.price_view(FLAT, T0)["spread"], 0)

    def test_missing_current_quarter_is_none(self):
        p = dict(CHEAP_NOW); del p[datetime(2026, 12, 28, 3, 0)]
        self.assertIsNone(bc.price_view(p, T0))

    def test_too_few_slots_is_none(self):
        p = {datetime(2026, 12, 28, 3, 0) + timedelta(minutes=15 * i): 0.2 for i in range(20)}
        self.assertIsNone(bc.price_view(p, T0))


class TestDecideEnter(unittest.TestCase):
    def test_cheap_running_room_in_tank_charges(self):
        mode, why = bc.decide({}, T0, inputs(bc.price_view(CHEAP_NOW, T0)))
        self.assertEqual(mode, bc.LADEN, why)

    def test_cheap_but_heat_pump_off_does_not_charge(self):
        mode, _ = bc.decide({}, T0, inputs(bc.price_view(CHEAP_NOW, T0), running=False))
        self.assertEqual(mode, bc.NORMAAL)

    def test_cheap_but_tank_already_warm_does_not_charge(self):
        mode, _ = bc.decide({}, T0, inputs(bc.price_view(CHEAP_NOW, T0), t3=33.0))   # 36 - 5 = 31
        self.assertEqual(mode, bc.NORMAAL)

    def test_cheap_but_room_too_cold_does_not_charge(self):
        mode, _ = bc.decide({}, T0, inputs(bc.price_view(CHEAP_NOW, T0), room=20.6))
        self.assertEqual(mode, bc.NORMAAL)

    def test_flat_prices_never_charge(self):
        mode, _ = bc.decide({}, T0, inputs(bc.price_view(FLAT, T0)))
        self.assertEqual(mode, bc.NORMAAL)

    def test_expensive_and_warm_tank_discharges(self):
        # 2026-12-28 19:30: T6 35.4, T7 30.3 (+2.3 = 32.6 real return) -> 2.8 K warmer
        mode, why = bc.decide({}, T0, inputs(bc.price_view(EXP_NOW, T0), t3=33.5, t6=35.4, t7=30.3))
        self.assertEqual(mode, bc.ONTLADEN, why)

    def test_discharge_judges_the_top_not_the_middle(self):
        mode, _ = bc.decide({}, T0, inputs(bc.price_view(EXP_NOW, T0), t3=30.0, t6=36.0, t7=30.0))
        self.assertEqual(mode, bc.ONTLADEN)

    def test_raw_t7_is_corrected(self):
        # 3 K above the raw T7 but only 0.7 K above the real return: not worth opening
        mode, _ = bc.decide({}, T0, inputs(bc.price_view(EXP_NOW, T0), t6=33.0, t7=30.0))
        self.assertEqual(mode, bc.NORMAAL)

    def test_expensive_but_tank_not_warmer_than_return_stays_normal(self):
        mode, _ = bc.decide({}, T0, inputs(bc.price_view(EXP_NOW, T0), t3=31.0, t7=30.0))    # no T6: falls back to T3
        self.assertEqual(mode, bc.NORMAAL)

    def test_no_data_is_normal(self):
        self.assertEqual(bc.decide({}, T0, inputs(None))[0], bc.NORMAAL)
        self.assertEqual(bc.decide({}, T0, inputs(bc.price_view(CHEAP_NOW, T0), t3=None))[0], bc.NORMAAL)

    def test_dwell_blocks_a_new_mode_right_after_a_change(self):
        st = {"mode": bc.NORMAAL, "since": T0 - timedelta(minutes=10)}
        self.assertEqual(bc.decide(st, T0, inputs(bc.price_view(CHEAP_NOW, T0)))[0], bc.NORMAAL)


class TestDecideLeave(unittest.TestCase):
    def charging(self, minutes=60):
        return {"mode": bc.LADEN, "since": T0 - timedelta(minutes=minutes)}

    def test_full_tank_stops_charging_once_settled(self):
        mode, why = bc.decide(self.charging(15), T0, inputs(bc.price_view(CHEAP_NOW, T0), supply=40.0, ret=37.5))
        self.assertEqual(mode, bc.NORMAAL); self.assertIn("vol", why)

    def test_full_not_judged_while_charging_starts(self):
        # 2026-12-29 03:05: 5 min in, l1 still shut, warm radiator water (39.7/37.4) -> was taken as "full"
        mode, why = bc.decide(self.charging(5), T0, inputs(bc.price_view(CHEAP_NOW, T0), supply=39.7, ret=37.4))
        self.assertEqual(mode, bc.LADEN, why)

    def test_heat_pump_stop_ends_charging_at_once(self):
        mode, _ = bc.decide(self.charging(5), T0, inputs(bc.price_view(CHEAP_NOW, T0), running=False))
        self.assertEqual(mode, bc.NORMAAL)

    def test_price_change_waits_for_the_dwell(self):
        pv = bc.price_view(FLAT, T0)
        self.assertEqual(bc.decide(self.charging(10), T0, inputs(pv))[0], bc.LADEN)
        self.assertEqual(bc.decide(self.charging(40), T0, inputs(pv))[0], bc.NORMAAL)

    def test_discharge_stops_when_tank_is_spent(self):
        # 2026-12-28 17:00: T6 37.0, T7 34.4 (+2.3 = 36.7): the top is no warmer than the return any more
        st = {"mode": bc.ONTLADEN, "since": T0 - timedelta(minutes=15)}
        mode, _ = bc.decide(st, T0, inputs(bc.price_view(EXP_NOW, T0), t6=37.0, t7=34.4, ret=37.5))
        self.assertEqual(mode, bc.NORMAAL)

    def test_discharge_holds_inside_the_hysteresis(self):
        # 2026-12-28 19:45: T6 35.1, T7 31.7 (+2.3 = 34.0), P60 inlet 35.3: the tank adds 1.3 K
        st = {"mode": bc.ONTLADEN, "since": T0 - timedelta(minutes=15)}
        mode, why = bc.decide(st, T0, inputs(bc.price_view(EXP_NOW, T0), t6=35.1, t7=31.7, ret=35.3))
        self.assertEqual(mode, bc.ONTLADEN, why)

    def test_discharge_stops_when_the_inlet_gains_nothing(self):
        st = {"mode": bc.ONTLADEN, "since": T0 - timedelta(minutes=15)}
        mode, why = bc.decide(st, T0, inputs(bc.price_view(EXP_NOW, T0), t6=37.0, t7=31.0, ret=33.5))
        self.assertEqual(mode, bc.NORMAAL)
        self.assertIn("levert niet meer", why)

    def test_gain_not_judged_while_the_valve_opens(self):
        st = {"mode": bc.ONTLADEN, "since": T0 - timedelta(minutes=2)}
        mode, _ = bc.decide(st, T0, inputs(bc.price_view(EXP_NOW, T0), t6=37.0, t7=31.0, ret=33.0))
        self.assertEqual(mode, bc.ONTLADEN)


class TestValves(unittest.TestCase):
    def test_charging_opens_l2_first_then_l1(self):
        st = bc.step({}, bc.LADEN, T0)
        self.assertEqual(bc.valve_targets(st, T0), (0, 1))
        self.assertEqual(bc.valve_targets(st, T0 + timedelta(minutes=4)), (0, 1))
        self.assertEqual(bc.valve_targets(st, T0 + timedelta(minutes=5)), (1, 1))

    def test_from_discharge_to_charge_l1_follows_soon(self):
        st = bc.step({}, bc.ONTLADEN, T0)
        bc.step(st, bc.LADEN, T0 + timedelta(minutes=30))           # l2 already open for 30 min
        self.assertEqual(bc.valve_targets(st, T0 + timedelta(minutes=30)), (1, 1))

    def test_normal_closes_both(self):
        st = bc.step(bc.step({}, bc.LADEN, T0), bc.NORMAAL, T0 + timedelta(minutes=40))
        self.assertEqual(bc.valve_targets(st, T0 + timedelta(minutes=40)), (0, 0))

    def test_l1_without_l2_never_occurs(self):
        st = {}
        for i, mode in enumerate([bc.LADEN, bc.NORMAAL, bc.ONTLADEN, bc.LADEN, bc.NORMAAL, bc.LADEN] * 3):
            t = T0 + timedelta(minutes=7 * i)
            bc.step(st, mode, t)
            l1, l2 = bc.valve_targets(st, t)
            self.assertFalse(l1 == 1 and l2 == 0, (mode, t))


class TestChargeFlow(unittest.TestCase):
    def test_raised_to_charge_flow(self):
        self.assertEqual(bc.charge_flow(35.0, 45.0), 42.0)

    def test_planner_higher_is_kept(self):
        self.assertEqual(bc.charge_flow(43.5, 45.0), 43.5)

    def test_capped(self):
        self.assertEqual(bc.charge_flow(35.0, 40.0), 40.0)

    def test_no_plan_uses_charge_flow(self):
        self.assertEqual(bc.charge_flow(None, 45.0), 42.0)


if __name__ == "__main__":
    unittest.main()


PRE = prices(cheap_at=datetime(2026, 12, 28, 5, 0), exp_at=datetime(2026, 12, 28, 17, 0))   # cheap in ~2 h


def pre_inputs(**over):
    # 2026-12-28 evening-like: tank top 35, real return 30.5 + 2.3 = 32.8 (2.2 K warmer), pump running
    x = dict(t3=33.0, t6=35.0, t7=30.5, ret=33.0, pump=True)
    x.update(over)
    return inputs(bc.price_view(PRE, T0), **x)


class TestPriceViewCheapAhead(unittest.TestCase):
    def test_minutes_until_the_cheap_block(self):
        pv = bc.price_view(PRE, T0)
        self.assertAlmostEqual(pv["cheap_in_min"], 113.0)
        self.assertFalse(pv["exp_before_cheap"])

    def test_expensive_quarter_before_it(self):
        p = dict(PRE); p[datetime(2026, 12, 28, 4, 0)] = 0.40
        self.assertTrue(bc.price_view(p, T0)["exp_before_cheap"])


class TestPreDischarge(unittest.TestCase):
    def test_enters_before_a_cheap_block(self):
        mode, why = bc.decide({}, T0, pre_inputs())
        self.assertEqual(mode, bc.VOORONTLADEN, why)

    def test_not_when_the_block_is_too_far(self):
        p = prices(cheap_at=datetime(2026, 12, 28, 9, 0), exp_at=datetime(2026, 12, 28, 17, 0))
        mode, _ = bc.decide({}, T0, inputs(bc.price_view(p, T0), t6=35.0, t7=30.5, pump=True))
        self.assertEqual(mode, bc.NORMAAL)

    def test_not_in_the_last_hour_before_it(self):
        # the P60 may stop and lock out for ~60 min: it must be free again when charging starts
        p = prices(cheap_at=datetime(2026, 12, 28, 3, 45), exp_at=datetime(2026, 12, 28, 17, 0))
        mode, _ = bc.decide({}, T0, inputs(bc.price_view(p, T0), t6=35.0, t7=30.5, pump=True))
        self.assertEqual(mode, bc.NORMAAL)

    def test_not_when_an_expensive_quarter_comes_first(self):
        p = dict(PRE); p[datetime(2026, 12, 28, 4, 0)] = 0.40
        mode, _ = bc.decide({}, T0, inputs(bc.price_view(p, T0), t6=35.0, t7=30.5, pump=True))
        self.assertEqual(mode, bc.NORMAAL)            # keep the heat for that quarter

    def test_not_when_the_tank_is_not_warmer_than_the_return(self):
        mode, _ = bc.decide({}, T0, pre_inputs(t6=33.5))     # 0.7 K above 32.8
        self.assertEqual(mode, bc.NORMAAL)

    def test_enters_at_a_small_gap(self):
        # 2026-12-29 00:04: T6 33.6, T7 29.8 (+2.3 = 32.1): 1.5 K, missed with the old 2 K
        mode, why = bc.decide({}, T0, pre_inputs(t6=33.6, t7=29.8))
        self.assertEqual(mode, bc.VOORONTLADEN, why)

    def test_not_when_the_pump_is_known_to_stand_still(self):
        mode, _ = bc.decide({}, T0, pre_inputs(pump=False))
        self.assertEqual(mode, bc.NORMAAL)

    def test_pump_unknown_does_not_block(self):
        mode, _ = bc.decide({}, T0, pre_inputs(pump=None))
        self.assertEqual(mode, bc.VOORONTLADEN)

    def test_stops_when_the_pump_stops(self):
        st = {"mode": bc.VOORONTLADEN, "since": T0 - timedelta(minutes=10)}
        mode, why = bc.decide(st, T0, pre_inputs(pump=False))
        self.assertEqual(mode, bc.NORMAAL); self.assertIn("pomp", why)

    def test_pump_not_judged_while_the_valve_opens(self):
        st = {"mode": bc.VOORONTLADEN, "since": T0 - timedelta(minutes=2)}
        mode, _ = bc.decide(st, T0, pre_inputs(pump=False))
        self.assertEqual(mode, bc.VOORONTLADEN)

    def test_stops_when_the_room_gets_too_cold(self):
        st = {"mode": bc.VOORONTLADEN, "since": T0 - timedelta(minutes=10)}
        mode, _ = bc.decide(st, T0, pre_inputs(room=19.0, sp=19.5))
        self.assertEqual(mode, bc.NORMAAL)

    def test_stops_an_hour_before_the_cheap_block(self):
        st = {"mode": bc.VOORONTLADEN, "since": T0 - timedelta(minutes=60)}
        t = T0 + timedelta(minutes=60)                        # 53 min before the block
        mode, why = bc.decide(st, t, inputs(bc.price_view(PRE, t), t3=33.0, t6=35.0, t7=30.5, ret=34.0, pump=True))
        self.assertEqual(mode, bc.NORMAAL); self.assertIn("goedkoop blok", why)

    def test_holds_while_the_tank_adds_heat(self):
        st = {"mode": bc.VOORONTLADEN, "since": T0 - timedelta(minutes=10)}
        mode, why = bc.decide(st, T0, pre_inputs(ret=34.0))   # 34.0 >= 32.8 + 0.5
        self.assertEqual(mode, bc.VOORONTLADEN, why)

    def test_valves_as_discharge(self):
        st = bc.step({}, bc.VOORONTLADEN, T0)
        self.assertEqual(bc.valve_targets(st, T0 + timedelta(minutes=30)), (0, 1))


class TestPreFlow(unittest.TestCase):
    def test_steps_down_one_degree_per_cycle(self):
        self.assertEqual(bc.pre_flow(37.0, 35.0, None), 36.0)
        self.assertEqual(bc.pre_flow(37.0, 35.0, 36.0), 35.0)

    def test_ends_at_tank_top_minus_gap(self):
        self.assertEqual(bc.pre_flow(37.0, 35.0, 32.5), 32.0)
        self.assertEqual(bc.pre_flow(37.0, 35.0, 32.0), 32.0)

    def test_never_below_flow_min(self):
        self.assertEqual(bc.pre_flow(37.0, 29.0, 28.5), 28.0)

    def test_never_above_the_planner(self):
        self.assertEqual(bc.pre_flow(30.0, 40.0, None), 30.0)
