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
        mode, why = bc.decide({}, T0, inputs(bc.price_view(EXP_NOW, T0), t3=34.0, t7=30.0))
        self.assertEqual(mode, bc.ONTLADEN, why)

    def test_expensive_but_tank_not_warmer_than_return_stays_normal(self):
        mode, _ = bc.decide({}, T0, inputs(bc.price_view(EXP_NOW, T0), t3=31.0, t7=30.0))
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

    def test_full_tank_stops_charging_at_once(self):
        mode, why = bc.decide(self.charging(5), T0, inputs(bc.price_view(CHEAP_NOW, T0), supply=40.0, ret=37.5))
        self.assertEqual(mode, bc.NORMAAL); self.assertIn("vol", why)

    def test_heat_pump_stop_ends_charging_at_once(self):
        mode, _ = bc.decide(self.charging(5), T0, inputs(bc.price_view(CHEAP_NOW, T0), running=False))
        self.assertEqual(mode, bc.NORMAAL)

    def test_price_change_waits_for_the_dwell(self):
        pv = bc.price_view(FLAT, T0)
        self.assertEqual(bc.decide(self.charging(10), T0, inputs(pv))[0], bc.LADEN)
        self.assertEqual(bc.decide(self.charging(40), T0, inputs(pv))[0], bc.NORMAAL)

    def test_discharge_stops_when_tank_is_spent(self):
        st = {"mode": bc.ONTLADEN, "since": T0 - timedelta(minutes=5)}
        mode, _ = bc.decide(st, T0, inputs(bc.price_view(EXP_NOW, T0), t3=31.0, t7=30.0))   # < 30 + 1.5
        self.assertEqual(mode, bc.NORMAAL)

    def test_discharge_holds_inside_the_hysteresis(self):
        st = {"mode": bc.ONTLADEN, "since": T0 - timedelta(minutes=5)}
        mode, _ = bc.decide(st, T0, inputs(bc.price_view(EXP_NOW, T0), t3=32.0, t7=30.0))   # 2 K: between 1.5 and 3
        self.assertEqual(mode, bc.ONTLADEN)


class TestValves(unittest.TestCase):
    def test_charging_opens_l2_first_then_l1(self):
        st = bc.step({}, bc.LADEN, T0)
        self.assertEqual(bc.valve_targets(st, T0), (0, 1))
        self.assertEqual(bc.valve_targets(st, T0 + timedelta(minutes=9)), (0, 1))
        self.assertEqual(bc.valve_targets(st, T0 + timedelta(minutes=10)), (1, 1))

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
