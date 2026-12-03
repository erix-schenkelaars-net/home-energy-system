#!/usr/bin/env python3
"""
test_read_seplos_pub.py
========================
Unit tests for read_seplos.py.

Run with:  python -m pytest test_read_seplos_pub.py -v
           python -m pytest test_read_seplos_pub.py -v --cov=read_seplos --cov-report=term-missing
"""

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# ─────────────────────────────────────────────────────────────────────────────
# 1.  Inject env-vars
# ─────────────────────────────────────────────────────────────────────────────
os.environ.update({
    "DB_HOST":     "localhost",
    "DB_USER":     "test_user",
    "DB_PASSWORD": "test_pass",
    "DB_NAME":     "test_db",
    "DB_TABLE":    "test_table",
    "MQTT_BROKER": "localhost",
    "MQTT_PORT":   "1883",
    "MQTT_USERNAME": "",
    "MQTT_PASSWORD": "",
})

# ─────────────────────────────────────────────────────────────────────────────
# 2.  Stub heavy packages
# ─────────────────────────────────────────────────────────────────────────────
for _m in ("serial", "mysql", "mysql.connector",
           "paho", "paho.mqtt", "paho.mqtt.client",
           "paho.mqtt.publish", "dotenv"):
    sys.modules.setdefault(_m, MagicMock())

# ─────────────────────────────────────────────────────────────────────────────
# 3.  Import
# ─────────────────────────────────────────────────────────────────────────────
_here = str(Path(__file__).resolve().parent)
if _here not in sys.path:
    sys.path.insert(0, _here)

import read_seplos as mod


# ══════════════════════════════════════════════════════════════════════════════
# A.  crc16() — Modbus CRC-16
# ══════════════════════════════════════════════════════════════════════════════
class TestCrc16(unittest.TestCase):

    def test_empty_gives_0xffff(self):
        self.assertEqual(mod.crc16(b""), 0xFFFF)

    def test_result_is_16bit(self):
        for data in [b"\x00", b"\xFF", b"\x01\x02\x03"]:
            self.assertLessEqual(mod.crc16(data), 0xFFFF)
            self.assertGreaterEqual(mod.crc16(data), 0)

    def test_different_data_different_crc(self):
        self.assertNotEqual(mod.crc16(b"\x01"), mod.crc16(b"\x02"))

    def test_deterministic(self):
        data = b"\xAB\xCD\xEF"
        self.assertEqual(mod.crc16(data), mod.crc16(data))

    def test_single_byte(self):
        result = mod.crc16(b"\x01")
        self.assertIsInstance(result, int)


# ══════════════════════════════════════════════════════════════════════════════
# B.  s16() — signed 16-bit integer conversion
# ══════════════════════════════════════════════════════════════════════════════
class TestS16(unittest.TestCase):

    def test_positive_unchanged(self):
        self.assertEqual(mod.s16(1000), 1000)

    def test_zero_unchanged(self):
        self.assertEqual(mod.s16(0), 0)

    def test_max_positive(self):
        self.assertEqual(mod.s16(0x7FFF), 32767)

    def test_negative_high_bit(self):
        self.assertEqual(mod.s16(0xFFFF), -1)

    def test_most_negative(self):
        self.assertEqual(mod.s16(0x8000), -32768)

    def test_boundary_0x8000(self):
        self.assertLess(mod.s16(0x8000), 0)

    def test_boundary_0x7fff(self):
        self.assertGreater(mod.s16(0x7FFF), 0)


# ══════════════════════════════════════════════════════════════════════════════
# C.  temp() — Seplos temperature conversion (raw register → °C)
# ══════════════════════════════════════════════════════════════════════════════
class TestTemp(unittest.TestCase):

    def test_zero_celsius_is_2731(self):
        self.assertAlmostEqual(mod.temp(2731), 0.0)

    def test_25_celsius(self):
        self.assertAlmostEqual(mod.temp(2981), 25.0)

    def test_negative_temp(self):
        # -10°C → 2731 - 100 = 2631
        self.assertAlmostEqual(mod.temp(2631), -10.0)

    def test_100_celsius(self):
        self.assertAlmostEqual(mod.temp(3731), 100.0)

    def test_resolution_is_0_1_degree(self):
        # 2732 → 0.1°C
        self.assertAlmostEqual(mod.temp(2732), 0.1)


# ══════════════════════════════════════════════════════════════════════════════
# D.  decode_bitmask() — active flag list from bitmask
# ══════════════════════════════════════════════════════════════════════════════
class TestDecodeBitmask(unittest.TestCase):

    TABLE = {
        0x01: "overvoltage",
        0x02: "undervoltage",
        0x04: "overcurrent",
        0x08: "overtemperature",
    }

    def test_no_bits_set(self):
        self.assertEqual(mod.decode_bitmask(0x00, self.TABLE), [])

    def test_single_bit(self):
        result = mod.decode_bitmask(0x01, self.TABLE)
        self.assertIn("overvoltage", result)
        self.assertEqual(len(result), 1)

    def test_multiple_bits(self):
        result = mod.decode_bitmask(0x03, self.TABLE)
        self.assertIn("overvoltage",  result)
        self.assertIn("undervoltage", result)
        self.assertEqual(len(result), 2)

    def test_all_bits_set(self):
        result = mod.decode_bitmask(0x0F, self.TABLE)
        self.assertEqual(len(result), 4)

    def test_unknown_bit_ignored(self):
        result = mod.decode_bitmask(0x10, self.TABLE)
        self.assertEqual(result, [])

    def test_empty_table(self):
        self.assertEqual(mod.decode_bitmask(0xFF, {}), [])


# ══════════════════════════════════════════════════════════════════════════════
# E.  linear_taper() — linear interpolation / clamping
# ══════════════════════════════════════════════════════════════════════════════
class TestLinearTaper(unittest.TestCase):

    def test_below_start_returns_limit_high(self):
        result = mod.linear_taper(value=10, start=20, end=40,
                                  limit_high=60, limit_low=0)
        self.assertEqual(result, 60)

    def test_at_start_returns_limit_high(self):
        result = mod.linear_taper(value=20, start=20, end=40,
                                  limit_high=60, limit_low=0)
        self.assertEqual(result, 60)

    def test_above_end_returns_limit_low(self):
        result = mod.linear_taper(value=50, start=20, end=40,
                                  limit_high=60, limit_low=0)
        self.assertEqual(result, 0)

    def test_at_end_returns_limit_low(self):
        result = mod.linear_taper(value=40, start=20, end=40,
                                  limit_high=60, limit_low=0)
        self.assertEqual(result, 0)

    def test_midpoint_returns_midlimit(self):
        result = mod.linear_taper(value=30, start=20, end=40,
                                  limit_high=60, limit_low=0)
        self.assertAlmostEqual(result, 30.0)

    def test_quarter_point(self):
        result = mod.linear_taper(value=25, start=20, end=40,
                                  limit_high=60, limit_low=0)
        self.assertAlmostEqual(result, 45.0)

    def test_monotonically_decreasing(self):
        vals = [mod.linear_taper(v, 0, 100, 60, 0) for v in range(0, 101, 10)]
        for i in range(len(vals) - 1):
            self.assertGreaterEqual(vals[i], vals[i + 1])


# ══════════════════════════════════════════════════════════════════════════════
# F.  calculate_dynamic_limits() — BMS charge/discharge current limits
# ══════════════════════════════════════════════════════════════════════════════
class TestCalculateDynamicLimits(unittest.TestCase):

    # Normal operating conditions — expect full limits
    NORMAL = dict(soc=60, vmin_mv=3300, vmax_mv=3350, vdiff_mv=5,
                  tmax=25, tmin=20)

    def test_normal_conditions_full_charge(self):
        chg, dis = mod.calculate_dynamic_limits(**self.NORMAL)
        self.assertEqual(chg, mod.MAX_CHARGE_LIMIT)

    def test_normal_conditions_full_discharge(self):
        chg, dis = mod.calculate_dynamic_limits(**self.NORMAL)
        self.assertEqual(dis, mod.MAX_DISCHARGE_LIMIT)

    def test_discharge_tapers_scale_from_the_discharge_limit(self):
        """The vdelta and high-temp tapers limit DISCHARGE, so they must start from
        MAX_DISCHARGE_LIMIT, not MAX_CHARGE_LIMIT. With the two different, halfway down
        each taper the discharge limit is half the discharge maximum."""
        from unittest.mock import patch as _patch
        with _patch.object(mod, "MAX_CHARGE_LIMIT", 60), _patch.object(mod, "MAX_DISCHARGE_LIMIT", 40):
            mid_vd = (mod.VDELTA_TAPER_START_MV + mod.VDELTA_TAPER_END_MV) / 2
            _, dis = mod.calculate_dynamic_limits(soc=60, vmin_mv=3300, vmax_mv=3350,
                                                  vdiff_mv=mid_vd, tmax=25, tmin=20)
            self.assertEqual(dis, 20)
            mid_t = (mod.TMAX_TAPER_START + mod.TMAX_CUTOFF) / 2
            chg, dis = mod.calculate_dynamic_limits(soc=60, vmin_mv=3300, vmax_mv=3350,
                                                    vdiff_mv=5, tmax=mid_t, tmin=20)
            self.assertEqual(dis, 20)
            self.assertEqual(chg, 30)

    def test_overtemperature_cutoff_returns_zero(self):
        chg, dis = mod.calculate_dynamic_limits(
            soc=60, vmin_mv=3300, vmax_mv=3350, vdiff_mv=5,
            tmax=mod.TMAX_CUTOFF, tmin=20)
        self.assertEqual(chg, 0)
        self.assertEqual(dis, 0)

    def test_below_tmin_cutoff_stops_charging(self):
        chg, dis = mod.calculate_dynamic_limits(
            soc=60, vmin_mv=3300, vmax_mv=3350, vdiff_mv=5,
            tmax=25, tmin=mod.TMIN_CHARGE_CUTOFF - 1)
        self.assertEqual(chg, 0)

    def test_below_tmin_cutoff_discharge_still_ok(self):
        chg, dis = mod.calculate_dynamic_limits(
            soc=60, vmin_mv=3300, vmax_mv=3350, vdiff_mv=5,
            tmax=25, tmin=mod.TMIN_CHARGE_CUTOFF - 1)
        self.assertGreater(dis, 0)

    def test_cell_overvoltage_stops_charging(self):
        chg, dis = mod.calculate_dynamic_limits(
            soc=60, vmin_mv=3300, vmax_mv=mod.VMAX_TAPER_END_MV, vdiff_mv=5,
            tmax=25, tmin=20)
        self.assertEqual(chg, 0)

    def test_cell_undervoltage_stops_discharging(self):
        chg, dis = mod.calculate_dynamic_limits(
            soc=60, vmin_mv=mod.VMIN_TAPER_END_MV, vmax_mv=3350, vdiff_mv=5,
            tmax=25, tmin=20)
        self.assertEqual(dis, 0)

    def test_high_soc_tapers_charge(self):
        chg_normal, _ = mod.calculate_dynamic_limits(**self.NORMAL)
        chg_high, _   = mod.calculate_dynamic_limits(
            soc=mod.SOC_CHARGE_TAPER_START + 1,
            vmin_mv=3300, vmax_mv=3350, vdiff_mv=5, tmax=25, tmin=20)
        self.assertLess(chg_high, chg_normal)

    def test_low_soc_tapers_discharge(self):
        _, dis_normal = mod.calculate_dynamic_limits(**self.NORMAL)
        _, dis_low    = mod.calculate_dynamic_limits(
            soc=mod.SOC_DISCHARGE_TAPER_START - 1,
            vmin_mv=3300, vmax_mv=3350, vdiff_mv=5, tmax=25, tmin=20)
        self.assertLess(dis_low, dis_normal)

    def test_high_voltage_spread_tapers_both(self):
        chg_n, dis_n = mod.calculate_dynamic_limits(**self.NORMAL)
        chg_v, dis_v = mod.calculate_dynamic_limits(
            soc=60, vmin_mv=3300, vmax_mv=3350,
            vdiff_mv=mod.VDELTA_TAPER_START_MV + 5,
            tmax=25, tmin=20)
        self.assertLessEqual(chg_v, chg_n)
        self.assertLessEqual(dis_v, dis_n)

    def test_result_never_negative(self):
        # Extreme conditions — both limits must be ≥ 0
        chg, dis = mod.calculate_dynamic_limits(
            soc=100, vmin_mv=2000, vmax_mv=4000, vdiff_mv=200,
            tmax=60, tmin=0)
        self.assertGreaterEqual(chg, 0)
        self.assertGreaterEqual(dis, 0)

    def test_returns_integers(self):
        chg, dis = mod.calculate_dynamic_limits(**self.NORMAL)
        self.assertIsInstance(chg, int)
        self.assertIsInstance(dis, int)

    def test_high_temp_taper_reduces_both(self):
        chg_n, dis_n = mod.calculate_dynamic_limits(**self.NORMAL)
        chg_h, dis_h = mod.calculate_dynamic_limits(
            soc=60, vmin_mv=3300, vmax_mv=3350, vdiff_mv=5,
            tmax=mod.TMAX_TAPER_START + 5, tmin=20)
        self.assertLessEqual(chg_h, chg_n)
        self.assertLessEqual(dis_h, dis_n)

    def test_cold_charge_taper(self):
        # Temperature between TMIN_CHARGE_CUTOFF and TMIN_CHARGE_START → partial charge
        cold_temp = (mod.TMIN_CHARGE_CUTOFF + mod.TMIN_CHARGE_START) / 2
        chg, dis = mod.calculate_dynamic_limits(
            soc=60, vmin_mv=3300, vmax_mv=3350, vdiff_mv=5,
            tmax=25, tmin=cold_temp)
        self.assertGreater(chg, 0)
        self.assertLess(chg, mod.MAX_CHARGE_LIMIT)


# ══════════════════════════════════════════════════════════════════════════════
# G.  read_today_energy_from_db() — DB read mock
# ══════════════════════════════════════════════════════════════════════════════
class TestVminAlertStep(unittest.TestCase):
    """vmin-taper push only when the taper starts above 25 % SoC (2026-11-27): at full current the
    weakest cell reaches 3120 mV at ~21-24 % every cycle, which is normal; the taper itself still runs."""

    def test_near_the_floor_no_push_and_no_clear(self):
        self.assertEqual(mod.vmin_alert_step(True, False, False, 23.5), (None, False))   # 11-26 19:48
        self.assertEqual(mod.vmin_alert_step(True, True, False, 21.0), (None, False))    # taper continues
        self.assertEqual(mod.vmin_alert_step(False, True, False, 19.9), (None, False))   # no "stopped" push

    def test_early_sag_pushes_and_clears(self):
        self.assertEqual(mod.vmin_alert_step(True, False, False, 25.7), ("trigger", True))  # 11-20 18:43
        self.assertEqual(mod.vmin_alert_step(True, True, True, 22.0), (None, True))         # stays sent
        self.assertEqual(mod.vmin_alert_step(False, True, True, 25.6), ("clear", False))

    def test_unknown_soc_fails_loud(self):
        self.assertEqual(mod.vmin_alert_step(True, False, False, None), ("trigger", True))

    def test_exactly_at_the_threshold_is_quiet(self):
        self.assertEqual(mod.vmin_alert_step(True, False, False, mod.VMIN_ALERT_MIN_SOC), (None, False))


class TestReadTodayEnergy(unittest.TestCase):

    def _mock_db(self, row):
        mock_db  = MagicMock()
        mock_cur = MagicMock()
        mock_cur.fetchone.return_value = row
        mock_db.cursor.return_value = mock_cur
        return mock_db

    def test_returns_values_on_success(self):
        import mysql.connector as _mc
        with patch.object(_mc, "connect", return_value=self._mock_db((3.5, 1.2))):
            chg, dis = mod.read_today_energy_from_db()
        self.assertAlmostEqual(chg, 3.5)
        self.assertAlmostEqual(dis, 1.2)

    def test_returns_zeros_when_no_row(self):
        import mysql.connector as _mc
        with patch.object(_mc, "connect", return_value=self._mock_db(None)):
            chg, dis = mod.read_today_energy_from_db()
        self.assertEqual(chg, 0.0)
        self.assertEqual(dis, 0.0)

    def test_returns_zeros_on_exception(self):
        import mysql.connector as _mc
        with patch.object(_mc, "connect", side_effect=Exception("DB down")):
            chg, dis = mod.read_today_energy_from_db()
        self.assertEqual(chg, 0.0)
        self.assertEqual(dis, 0.0)


class TestCheckCellFrame(unittest.TestCase):
    """One corrupt poll must not reach the database.

    update_db() folds every poll into the five-minute bucket with LEAST(), so a single frame
    reading 115 mV low pins that bucket's minimum permanently -- in the very columns the cell
    ageing baseline is measured from. Seen five times between 17 and 24 July 2026, each time as
    a contiguous tail of the 16-cell block, each time with the max registers of every cell normal,
    each time gone by the next poll. Depths ran from 35 to 125 mV, which is why the limit is
    derived from what the cells can physically do rather than from the frames observed so far.
    """

    FLAT = [3278] * 16                       # a quiet pack, all cells together

    def test_the_first_frame_is_accepted(self):
        """Nothing to compare against yet -- refusing here would stall the reader at startup."""
        ok, why = mod.check_cell_frame(self.FLAT, None, -4.0, 0.0, 0)
        self.assertTrue(ok)
        self.assertIsNone(why)

    def test_normal_drift_is_accepted(self):
        now = [v - 3 for v in self.FLAT]
        self.assertTrue(mod.check_cell_frame(now, self.FLAT, -4.0, -4.0, 0)[0])

    def test_the_real_20_july_frame_is_rejected(self):
        """Measured at 04:30: cells 10-16 read 3163 mV while 1-9 held at 3278, current steady."""
        now = [3278] * 9 + [3163] * 6 + [3161]
        ok, why = mod.check_cell_frame(now, self.FLAT, -3.9, -4.1, 0)
        self.assertFalse(ok)
        self.assertIn("mV in one poll", why)

    def test_the_real_19_july_frame_is_rejected(self):
        """06:00: the tail was only three cells long, and 124 mV instead of 115."""
        now = [3181] * 13 + [3060, 3060, 3057]
        self.assertFalse(mod.check_cell_frame(now, [3181] * 16, -5.8, -5.5, 0)[0])

    def test_the_real_24_july_frame_is_rejected(self):
        """07:31:48, the first one the guard caught in production. Logged verbatim."""
        now = [3195] * 13 + [3075, 3075, 3073]
        self.assertFalse(mod.check_cell_frame(now, [3195] * 16, -2.2, -2.2, 0)[0])

    def test_the_small_24_july_frame_is_rejected(self):
        """The same artefact in the same bucket, four minutes earlier and only 35 mV deep. It
        cleared the original 80 mV limit and pinned the 07:30 row at 3157 mV; the neighbouring
        buckets read 3 and 4 mV of spread. Size is not what identifies these frames, so the limit
        may not be sized off the largest one seen.
        """
        now = [3195] * 13 + [3160, 3160, 3158]
        ok, why = mod.check_cell_frame(now, [3195] * 16, -4.4, -4.4, 0)
        self.assertFalse(ok, "a 35 mV tail drop at steady current must not reach the database")
        self.assertIn("cell 16 moved 37 mV", why)   # the deepest of the three, not the first

    def test_a_load_step_is_let_through(self):
        """Current moved, so the cells had every reason to move with it. Rejecting a real IR
        response would blind the taper exactly when the pack is working hardest."""
        now = [v - 100 for v in self.FLAT]
        self.assertTrue(mod.check_cell_frame(now, self.FLAT, -60.0, -4.0, 0)[0])

    def test_a_persistent_fault_is_only_delayed(self):
        """After the budget the frame is accepted, so a real sudden fault still reaches the
        alarms and the taper -- a few seconds late, never suppressed."""
        now = [3278] * 15 + [3100]
        self.assertFalse(mod.check_cell_frame(now, self.FLAT, -4.0, -4.0, 0)[0])
        ok, why = mod.check_cell_frame(now, self.FLAT, -4.0, -4.0, mod.MAX_CELL_REJECTS)
        self.assertTrue(ok)
        self.assertEqual(why, "budget exhausted")

    def test_a_genuine_gradual_spread_is_accepted(self):
        """Real divergence builds over many polls, so no single step is large. This is the case
        the guard must never touch: 60 mV of spread at low SoC is normal for this pack."""
        now = [3050 + 4 * i for i in range(16)]
        self.assertTrue(mod.check_cell_frame(now, now, -10.0, -10.0, 0)[0])

    def test_a_changed_cell_count_is_accepted(self):
        """A short or padded frame is somebody else's problem -- this guard compares like for
        like and must not throw on a length it did not expect."""
        self.assertTrue(mod.check_cell_frame([3278] * 16, [3278] * 8, -4.0, -4.0, 0)[0])

    # --- sum-consistency guard (PIB cells vs PIA terminal, same poll) -------------------------

    def test_sum_matching_terminal_is_accepted(self):
        """When the cells add up to the terminal, the frame passes the sum test."""
        term = sum(self.FLAT) / 1000.0          # 52.448 V
        self.assertTrue(mod.check_cell_frame(self.FLAT, self.FLAT, -4.0, -4.0, 0, term)[0])

    def test_the_real_19_oct_crash_is_rejected_despite_current_change(self):
        """08:50:00 2026-10-19: one cell read 3091 mV (127 mV low) while the current register read
        0 A, a ~60 A 'change' from the discharge the moment before. The load-step exemption waved it
        through and pinned the bucket to a 140 mV vdelta; the terminal (52.45 V, consistent with the
        real 3278 mV cell) never corroborated it. The sum test must reject it regardless of current."""
        now = [3278] * 15 + [3091]
        term = sum(self.FLAT) / 1000.0          # terminal as if the cell were still 3278
        ok, why = mod.check_cell_frame(now, self.FLAT, 0.0, -60.0, 0, term)
        self.assertFalse(ok, "a cell the terminal does not corroborate must not reach the database")
        self.assertIn("gap", why)

    def test_a_real_sag_the_terminal_confirms_is_accepted(self):
        """Every cell sags together under load and the terminal drops with them -- gap ~0. A real
        event must never be hidden, even though the cells moved far and the current stepped."""
        now = [3100] * 16
        term = sum(now) / 1000.0                # 49.6 V, terminal fell too
        self.assertTrue(mod.check_cell_frame(now, self.FLAT, -60.0, 0.0, 0, term)[0])

    def test_budget_exhausted_overrides_the_sum_test(self):
        """A persistent sum mismatch (the sense genuinely broken) is accepted after the budget, so
        it reaches the record instead of being filtered forever."""
        now = [3278] * 15 + [3091]
        term = sum(self.FLAT) / 1000.0
        ok, why = mod.check_cell_frame(now, self.FLAT, 0.0, -60.0, mod.MAX_CELL_REJECTS, term)
        self.assertTrue(ok)
        self.assertEqual(why, "budget exhausted")



class TestWriteConfirmed(unittest.TestCase):
    """A BMS limit only counts as written on a CRC-valid reply (so a failed release is retried)."""

    def _reply(self, addr=0x1366, count=1):
        frame = bytearray([mod.SLAVE, 0x10, addr >> 8, addr & 0xFF, 0, count])
        crc = mod.crc16(frame)
        return bytes(frame + bytes([crc & 0xFF, crc >> 8]))

    def test_valid_reply_is_true(self):
        ser = MagicMock(); ser.read.return_value = self._reply()
        with patch.object(mod.time, "sleep"):
            self.assertTrue(mod.write_to_seplos_reg(ser, 0x1366, 60, "chg"))

    def test_no_reply_is_false(self):
        ser = MagicMock(); ser.read.return_value = b""
        with patch.object(mod.time, "sleep"):
            self.assertFalse(mod.write_to_seplos_reg(ser, 0x1366, 60, "chg"))

    def test_bad_crc_is_false(self):
        ser = MagicMock(); ser.read.return_value = self._reply()[:-1] + b"\x00"
        with patch.object(mod.time, "sleep"):
            self.assertFalse(mod.write_to_seplos_reg(ser, 0x1366, 60, "chg"))


class TestReadFrames(unittest.TestCase):
    """A failed pack or cell read skips the cycle instead of feeding zeros into limits and DB."""

    def test_both_ok(self):
        with patch.object(mod, "modbus_read", side_effect=[[1] * 18, [2] * 26]):
            self.assertEqual(mod.read_frames(MagicMock()), ([1] * 18, [2] * 26))

    def test_pack_fails(self):
        with patch.object(mod, "modbus_read", side_effect=[None, [2] * 26]):
            self.assertIsNone(mod.read_frames(MagicMock()))

    def test_cell_fails(self):
        with patch.object(mod, "modbus_read", side_effect=[[1] * 18, None]):
            self.assertIsNone(mod.read_frames(MagicMock()))


# ---------------------------------------------------------------------------
# BMS standby command: control_growatt decides, read_seplos executes (2026-12-03)
# ---------------------------------------------------------------------------
class TestStandbyFromCommand(unittest.TestCase):

    def test_fresh_standby_is_executed(self):
        self.assertEqual(mod.standby_from_command((1, "DB:STANDBY", 40))[0], True)

    def test_fresh_free_is_executed(self):
        # FILE CHARGE while the plan says STANDBY: control_growatt sends free -> no 0 A
        self.assertEqual(mod.standby_from_command((0, "FILE", 40))[0], False)

    def test_stale_or_missing_means_no_standby(self):
        self.assertFalse(mod.standby_from_command((1, "DB:STANDBY", mod.BMS_CMD_MAX_AGE_S + 1))[0])
        self.assertFalse(mod.standby_from_command((1, "DB:STANDBY", None))[0])
        self.assertFalse(mod.standby_from_command(None)[0])

    def test_no_longer_reads_the_plan(self):
        self.assertFalse(hasattr(mod, "_get_current_lp_action"))

if __name__ == "__main__":
    unittest.main(verbosity=2)
