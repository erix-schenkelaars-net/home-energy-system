#!/usr/bin/env python3
"""
read_seplos.py
=======================
Seplos BMS real-time monitor and dynamic current limiter for Growatt SPH5000.

Reads PACK (PIA), CELLS (PIB), and event flags (PIC) from a Seplos 16 kWh
LiFePO4 battery via Modbus RTU on /dev/tty_seplos, then:

  - Applies dynamic charge/discharge current limits to the Growatt via
    Seplos PCS registers (0x1366 / 0x1367), based on SoC, cell voltage,
    cell voltage spread, and temperature. Limits are re-sent on change and
    periodically (watchdog) in case the inverter reboots.

  - Stores BMS state (voltage, current, SoC, temperatures, alarms, daily
    energy) in MariaDB every ~2 seconds.

Configuration via environment variables (see ../.env):
  DB_HOST, DB_USER, DB_PASSWORD, DB_NAME, DB_TABLE
"""
import os
import sys
from collections import deque
from dotenv import load_dotenv
from pathlib import Path
import serial
import time
from datetime import datetime
from datetime import date
import mysql.connector
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from common.battery_alert import alert_trigger, alert_clear
from common import energy_row as er   # gedeelde 5-minuten-bucket + upsert
from common.battery_constants import SOC_LOW_STOP

# Load .env from parent directory (x:/home/pi/docker/.env)
env_path = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(dotenv_path=env_path)

DEBUG_SEPLOS = 3
DEBUG_DB = 3
DEBUG_MAIN = 3

print(f"=== {os.path.basename(__file__)} ===")

# ---------------- CONFIG ----------------
PORT = "/dev/tty_seplos"
SLAVE = 0
BAUD = 19200
PARITY = 'N'
TIMEOUT = 1.5

REG_PCS_CHG_LIMIT = 0x1366  # positive value = max charge current (A); 0 = 0 A (charging stopped)
REG_PCS_DIS_LIMIT = 0x1367  # negative value = max discharge current (A); 0 = 0 A (discharge stopped)

MAX_CHARGE_LIMIT = 60
MAX_DISCHARGE_LIMIT = 60   # writing -60 to discharge register means 60 A discharge limit

# Thresholds
SOC_CHARGE_TAPER_START = 88    # % - begin reducing charge current
SOC_CHARGE_TAPER_END = 89.8    # % - minimum charge current
SOC_DISCHARGE_TAPER_START = 17   # % - begin reducing discharge current
SOC_DISCHARGE_TAPER_END = 15.2  # % - minimum discharge current

VMAX_TAPER_START_MV = 3400     # mV - begin voltage charge taper
VMAX_TAPER_END_MV = 3500       # mV - stop charging at cell level
VMIN_TAPER_START_MV = 3120     # mV - begin voltage discharge taper. Must stay below the cell
                               #      voltage reached at the planned 20% SoC floor (~3146 mV
                               #      measured), else it fires every cycle at ~0% throttle.
VMIN_TAPER_END_MV = 2950       # mV - hard discharge floor (0 A)
VMIN_ALERT_MIN_SOC = 25.0      # % - only ALERT on the vmin taper above this SoC. At full discharge
                               #      current (~60 A) the weakest cell reaches 3120 mV at ~21-24 %
                               #      SoC (11-23..11-26: 3094-3126 mV at the 20 % floor), so near the
                               #      floor the taper is normal and an alert there is noise. The taper
                               #      itself still runs. Above 25 % it means a cell sags early (11-20:
                               #      3021 mV at 25.7 %, vdelta 136 mV) -- that one is worth a push.

# Cell-frame plausibility. Three times between 17 and 20 July a single poll came back with a
# contiguous *tail* of the 16-cell block (cells 7-16, 14-16, 10-16 -- a different length each time)
# reading ~115 mV low, while the max registers of every cell stayed normal. Sixteen cells in series
# carry the same current, so an identical step across an adjacent block while the others hold still
# is not physically possible; and the frames pass CRC, so nothing was logged. The damage is to the
# record rather than the pack: update_db() folds each poll in with LEAST(), so one bad poll pins the
# five-minute bucket's minimum for good -- in exactly the columns the cell-ageing baseline rests on.
#
# The guard is a rate limit, not a shape test: without a change in current a cell cannot move this
# far in one poll interval, because there is no IR term to move it. A real load step is allowed
# through by the current tolerance, and a genuinely sudden cell fault is only delayed, never hidden,
# by MAX_CELL_REJECTS.
#
# The limit started at 80 mV and was too loose. On 2026-07-24 the artefact struck twice inside one
# bucket: a 120 mV version at 07:31:48 that the guard caught, and a 35 mV version that it let past
# into the 07:30 row -- same three tail cells, same recovery within one poll, only smaller. Sizing
# the limit off the artefacts seen so far was the mistake; they come in a range. 25 mV is derived
# from the physics instead: explaining that much movement at under CELL_STEP_CURRENT_TOL_A of change
# would take ~5 mOhm per cell, and these measure 0.15-1 mOhm. Nothing real can reach it.
CELL_STEP_MAX_MV       = 25    # mV - largest believable move for one cell between polls (~2 s)
CELL_STEP_CURRENT_TOL_A = 5.0  # A  - above this change in pack current, the move may well be real
MAX_CELL_REJECTS       = 5     # polls - after this many in a row, accept anyway and let it be seen

# Sum-consistency guard. The rate limit above has a hole: it waves a frame through whenever the
# current changed more than CELL_STEP_CURRENT_TOL_A, on the reasoning that a load step explains a
# big cell move. On 2026-10-19 08:50 a poll came back with one cell at 3091 mV (127 mV low) while
# the current register read 0 A -- a ~60 A "change" from the -60 A discharge the moment before --
# so the exemption let it through, and GREATEST()/LEAST() pinned the five-minute bucket to a 140 mV
# vdelta the pack never had. The high-res log (every cell at delta 15 mV right through that minute)
# and the independent SPH terminal (steady 51.6 V) both denied it. The fix uses what the BURST
# diagnostic below already knew: the 16 cells (PIB) must add up to the terminal voltage (PIA) from
# the same poll. A real sag drops the cell sum AND the terminal together, so the gap stays ~0; a
# corrupt cell read the terminal does not corroborate opens a gap of 100+ mV. Real frames sit within
# ~5 mV (measured over days), so this only ever rejects sense artefacts -- and, being independent of
# current, it closes the load-step hole. A genuine fault, which keeps the gap ~0, is never touched.
PACK_SUM_TOL_MV        = 60    # mV - max gap between the 16-cell sum and the terminal, same poll

VDELTA_TAPER_START_MV = 25     # mV - begin reducing discharge when cells diverge
VDELTA_TAPER_END_MV   = 35     # mV - discharge = 0A (well below EVE MB31 BMS intervention ~100 mV)

def vmin_alert_step(active, last_active, alerted, soc, min_soc=VMIN_ALERT_MIN_SOC):
    """PURE: what the vmin-taper ALERT does this poll -> (action, alerted), action 'trigger' / 'clear' /
    None. The taper (current limit) is separate and always follows `active`; only the push is gated:
    it fires when the taper starts above `min_soc` (or SoC unknown -- fail loud), and is cleared only
    if it was actually sent, so a taper near the floor neither alerts nor posts a "stopped" message."""
    if active and not last_active:
        if soc is None or soc > min_soc:
            return "trigger", True
        return None, False
    if not active and last_active:
        return ("clear" if alerted else None), False
    return None, alerted


REST_CURRENT_A = 2.0           # A  - |I| below this counts as "at rest" (worst cell's extra
                               #      internal resistance, ~0.15 mOhm, then drops < 0.5 mV)
REST_DEBOUNCE  = 30            # samples (~60 s) of continuous rest before the spread is recorded;
                               #      cells keep relaxing for minutes after a heavy discharge

TMAX_TAPER_START = 50          # °C - begin high-temp taper (max in spec is 60)
TMAX_CUTOFF = 53               # °C - stop all current above this. Kept 2 °C below the Seplos
                               #      BMS chg_ot_protect (55 °C) so the software cuts first and
                               #      the BMS charge-overtemp cutoff never has to intervene.
TMIN_CHARGE_START = 10         # °C - begin cold charge taper
TMIN_CHARGE_CUTOFF = 5         # °C - no charging below this (LFP cell damage risk)


MODBUS_RESPONSE_TIMEOUT = 2.0
MODBUS_RETRY_DELAY = 1.0
MODBUS_MAX_RETRIES = 3
WATCHDOG_INTERVAL = 60.0   # seconds — re-send a restricted limit after a Growatt reboot

# ---------------- DATABASE ----------------
DB_HOST   = os.environ["DB_HOST"]
DB_USER   = os.environ["DB_USER"]
DB_PASSWD = os.environ["DB_PASSWORD"]
DB_NAME   = os.environ["DB_NAME"]
DB_TABLE  = os.environ["DB_TABLE"]

# ---------------- DEBUG TABLE ----------------
# battery_debugging keeps the per-cell 5-min min/max cell voltage (debug only, no control
# consumer). Decoupled from read_resol: read_seplos owns its own 5-min row via ts (UNIQUE, = the
# energy.ts bucket). The first write in a bucket does an INSERT (seed), every following ~2 s write
# accumulates the worst case via ON DUPLICATE KEY UPDATE with LEAST/GREATEST -- no
# COALESCE/sentinel/NULL default needed. Reset = a new bucket.
DB_DEBUG_TABLE   = "battery_debugging"
_DEBUG_CELL_COLS = [f"seplos_cel{n}_voltage_{k}_v"
                    for n in range(1, 17) for k in ("min", "max")]
_DEBUG_SQL = (
    f"INSERT INTO {DB_DEBUG_TABLE} (ts, " + ", ".join(_DEBUG_CELL_COLS) + ")\n"
    "VALUES (%s, " + ", ".join(["%s"] * len(_DEBUG_CELL_COLS)) + ")\n"
    "ON DUPLICATE KEY UPDATE\n  " + ",\n  ".join(
        (f"{col}=LEAST({col}, VALUES({col}))" if col.endswith("min_v")
         else f"{col}=GREATEST({col}, VALUES({col}))")
        for col in _DEBUG_CELL_COLS
    )
)

# ---------------- MODE ----------------
MODE_MAP = {
    0x00: "Idle",
    0x01: "Discharging",
    0x02: "Floating charge",  # trickle, SoC 98-100%, low currents
    0x04: "Full charge",      # charge complete and stopped, 100% full
    0x08: "Standby",
    0x10: "Turn off",
    0x20: "Charging",         # bulk
    0x40: "Reserved 1",
    0x80: "Reserved 2"
}

ERROR_BYTES = {
    12: "Voltage event (TB02)",
    13: "Cell temperature event (TB03)",
    14: "Environment temperature event (TB04)",
    15: "Current event 1 (TB05)",
    16: "Current event 2 (TB16)",
    17: "Capacity / SOC event (TB06)",
    20: "Hard fault (TB15)",
}

# --- TB02-TB08, TB15 decoder tables ---
TB02_voltage_events = {
    0x01: "Cell high voltage alarm",
    0x02: "Cell over-voltage protection",
    0x04: "Cell low voltage alarm",
    0x08: "Cell under-voltage protection",
    0x10: "Pack high voltage alarm",
    0x20: "Pack over-voltage protection",
    0x40: "Pack low voltage alarm",
    0x80: "Pack under-voltage protection",
}

TB03_temp_events = {
    0x01: "Charge high temp alarm",
    0x02: "Charge over-temp protection",
    0x04: "Charge low temp alarm",
    0x08: "Charge under-temp protection",
    0x10: "Discharge high temp alarm",
    0x20: "Discharge over-temp protection",
    0x40: "Discharge low temp alarm",
    0x80: "Discharge under-temp protection",
}

TB05_current_events = {
    0x01: "Charge current alarm",
    0x02: "Charge over-current protection",
    0x04: "Charge second-level protection",
    0x08: "Discharge current alarm",
    0x10: "Discharge over-current protection",
    0x20: "Discharge second-level protection",
    0x40: "Output short circuit",
    0x80: "Reserved",
}

TB07_FET_state = {
    0x01: "Discharge FET ON",
    0x02: "Charge FET ON",
    0x04: "Current Limitting Fet on"   # name from BMS protocol spec
}

TB15_hard_faults = {
    0x01: "NTC fault",
    0x02: "AFE fault",
    0x04: "Charge MOS fault",
    0x08: "Discharge MOS fault",
    0x10: "Cell voltage difference fault",
    0x20: "Break line fault",
    0x40: "Key fault",
    0x80: "Aerosol alarm",
}

# ---------------- PIC BYTE MAP ----------------
PIC_BYTE_DESC = {
    0:  "Slave address",
    1:  "Function code",
    2:  "Byte count",

    3:  "Cell voltage LOW alarm (cells 1–8)",
    4:  "Cell voltage LOW alarm (cells 9–16)",
    5:  "Cell voltage HIGH alarm (cells 1–8)",
    6:  "Cell voltage HIGH alarm (cells 9–16)",

    7:  "Cell temperature LOW alarm (cells 1–8)",
    8:  "Cell temperature LOW alarm (cells 9–16)",

    9:  "Cell equalization (cells 1–8)",
    10: "Cell equalization (cells 9–16)",

    11: "System state (MODE)",

    12: "Voltage event (TB02)",
    13: "Cell temperature event (TB03)",
    14: "Environment temperature event (TB04)",
    15: "Current event 1 (TB05)",
    16: "Current event 2 (TB16)",
    17: "Capacity / SOC event (TB06)",
    18: "FET state (TB07)",
    19: "Equalization status (TB08)",
    20: "Hard fault (TB15)"
}

# ---------------- UTILITIES ----------------
def ts():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]

def tprint(msg, flush=True):
    print(msg, flush=flush)

def dbg(lvl, cur, tag, msg):
    if cur >= lvl:
        tprint(f"[{ts()}] [{tag} {lvl}] {msg}")

def log(tag, msg):
    print(f"[{ts()}] [{tag}] {msg}", flush=True)

def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc & 0xFFFF

def s16(v):
    return v - 65536 if v & 0x8000 else v

def temp(v):
    return (v - 2731) / 10.0

def decode_bitmask(value: int, table: dict) -> list[str]:
    return [name for bit, name in table.items() if value & bit]

def linear_taper(value, start, end, limit_high, limit_low):
    """
    Returns a linearly interpolated limit between limit_high and limit_low
    as `value` moves from `start` to `end`.
    Clamps to limit_low beyond `end`.
    """
    if value <= start:
        return limit_high
    if value >= end:
        return limit_low
    ratio = (value - start) / (end - start)
    return limit_high - ratio * (limit_high - limit_low)


def check_cell_frame(cell_v, prev_cell_v, current_a, prev_current_a, reject_count,
                     pack_voltage=None):
    """Whether a 16-cell voltage frame is believable, given the one before it and the terminal.

    Returns (accept, reason). `reason` is None when the frame is accepted; otherwise it is a
    short string naming the worst offender, for the log.

    Two independent tests:
      * Sum-consistency (needs `pack_voltage`): the cells must add up to the terminal voltage from
        the same poll, within PACK_SUM_TOL_MV. A corrupt cell read the terminal does not corroborate
        is a sense artefact; a real sag drops both together (gap ~0). Runs regardless of current, so
        it catches glitches the load-step exemption below would otherwise wave through.
      * Rate limit: rejects a frame in which any cell moved more than CELL_STEP_MAX_MV since the
        previous accepted frame while the pack current barely changed. Cells only move that fast
        because current moved -- so if it did (more than CELL_STEP_CURRENT_TOL_A), that test is
        skipped even if the move looks dramatic.

    After MAX_CELL_REJECTS consecutive rejections the frame is accepted regardless: a fault that
    persists is real and must reach the database, alarms and taper. This only ever costs a few
    seconds of delay on something genuine, and it stops one corrupt poll from pinning the
    five-minute minimum.
    """
    if reject_count >= MAX_CELL_REJECTS:
        return True, "budget exhausted"        # persistent -> treat as real

    if pack_voltage is not None:
        gap_mv = abs(pack_voltage * 1000.0 - sum(cell_v))
        if gap_mv > PACK_SUM_TOL_MV:
            return False, (f"cells sum {sum(cell_v)} mV vs terminal {pack_voltage * 1000:.0f} mV, "
                           f"gap {gap_mv:.0f} mV at {current_a:.1f} A")

    if prev_cell_v is None or len(cell_v) != len(prev_cell_v):
        return True, None                      # nothing to compare against yet

    if abs(current_a - prev_current_a) > CELL_STEP_CURRENT_TOL_A:
        return True, None                      # a load step explains a big move

    worst_i, worst_d = None, 0.0
    for i, (now, was) in enumerate(zip(cell_v, prev_cell_v)):
        d = abs(now - was)
        if d > worst_d:
            worst_i, worst_d = i + 1, d
    if worst_d > CELL_STEP_MAX_MV:
        return False, (f"cell {worst_i} moved {worst_d:.0f} mV in one poll at "
                       f"{current_a:.1f} A (was {prev_current_a:.1f} A)")
    return True, None


def calculate_dynamic_limits(soc, vmin_mv, vmax_mv, vdiff_mv, tmax, tmin):
    """
    Calculate dynamic charge and discharge current limits.

    Args:
        soc      : State of charge in percent (0–100)
        vmin_mv  : Lowest cell voltage in millivolts
        vmax_mv  : Highest cell voltage in millivolts
        vdiff_mv : Cell voltage spread (max - min) in millivolts
        tmax     : Highest cell temperature in °C
        tmin     : Lowest cell temperature in °C

    Returns:
        (charge_limit_A, discharge_limit_A)
    """
    max_charge = float(MAX_CHARGE_LIMIT)
    max_discharge = float(MAX_DISCHARGE_LIMIT)

    # ----------------------------------------------------------------
    # 1. Hard cutoffs — evaluated first, return immediately if triggered
    # ----------------------------------------------------------------
    if tmax >= TMAX_CUTOFF:
        return 0, 0

    if tmin <= TMIN_CHARGE_CUTOFF:
        max_charge = 0.0  # LFP cells must never be charged below 5°C

    if vmax_mv >= VMAX_TAPER_END_MV:
        max_charge = 0.0  # Cell overvoltage

    if vmin_mv <= VMIN_TAPER_END_MV:
        max_discharge = 0.0  # Cell undervoltage

    # ----------------------------------------------------------------
    # 2. SOC taper (linear)
    # ----------------------------------------------------------------
    # Charge: taper down as SOC rises above 80%
    if soc >= SOC_CHARGE_TAPER_START:
        max_charge = min(max_charge, linear_taper(
            soc,
            start=SOC_CHARGE_TAPER_START,
            end=SOC_CHARGE_TAPER_END,
            limit_high=MAX_CHARGE_LIMIT,
            limit_low=0.0
        ))

    # Discharge: taper down as SOC falls below 30%
    if soc <= SOC_DISCHARGE_TAPER_START:
        max_discharge = min(max_discharge, linear_taper(
            SOC_DISCHARGE_TAPER_START - soc,   # invert so "lower SOC = higher taper input"
            start=0,
            end=SOC_DISCHARGE_TAPER_START - SOC_DISCHARGE_TAPER_END,
            limit_high=MAX_DISCHARGE_LIMIT,
            limit_low=0.0
        ))

    # ----------------------------------------------------------------
    # 3. Cell voltage taper (linear)
    # ----------------------------------------------------------------
    # Charge: taper as highest cell approaches VMAX
    if vmax_mv >= VMAX_TAPER_START_MV:
        max_charge = min(max_charge, linear_taper(
            vmax_mv,
            start=VMAX_TAPER_START_MV,
            end=VMAX_TAPER_END_MV,
            limit_high=MAX_CHARGE_LIMIT,
            limit_low=0.0
        ))

    # Discharge: taper as lowest cell approaches VMIN floor
    if vmin_mv <= VMIN_TAPER_START_MV:
        max_discharge = min(max_discharge, linear_taper(
            VMIN_TAPER_START_MV - vmin_mv,     # invert: lower voltage = higher taper input
            start=0,
            end=VMIN_TAPER_START_MV - VMIN_TAPER_END_MV,
            limit_high=MAX_DISCHARGE_LIMIT,
            limit_low=0.0
        ))

    # ----------------------------------------------------------------
    # 4. High temperature taper (linear, both directions)
    # ----------------------------------------------------------------
    if tmax >= TMAX_TAPER_START:
        max_charge = min(max_charge, linear_taper(
            tmax,
            start=TMAX_TAPER_START,
            end=TMAX_CUTOFF,
            limit_high=MAX_CHARGE_LIMIT,
            limit_low=0.0
        ))
        max_discharge = min(max_discharge, linear_taper(
            tmax,
            start=TMAX_TAPER_START,
            end=TMAX_CUTOFF,
            limit_high=MAX_DISCHARGE_LIMIT,
            limit_low=0.0
        ))

    # ----------------------------------------------------------------
    # 5. Cold temperature taper (charge only — never discharge-limit on cold)
    # ----------------------------------------------------------------
    if TMIN_CHARGE_CUTOFF < tmin < TMIN_CHARGE_START:
        max_charge = min(max_charge, linear_taper(
            tmin,
            start=TMIN_CHARGE_CUTOFF,
            end=TMIN_CHARGE_START,
            limit_high=0.0,
            limit_low=MAX_CHARGE_LIMIT
        ))

    # ----------------------------------------------------------------
    # 6. Cell voltage delta taper — imbalanced pack protection
    #    High spread means a weak cell lags behind on discharge; limit
    #    discharge rate to protect it. Charge is NOT limited here:
    #    at deep discharge with high spread we want to allow charging
    #    to recover the pack — overcharging is already caught by the
    #    vmax taper (section 3) when any cell approaches 3400 mV.
    # ----------------------------------------------------------------
    if vdiff_mv >= VDELTA_TAPER_START_MV:
        vdelta_limit = linear_taper(
            vdiff_mv,
            start=VDELTA_TAPER_START_MV,
            end=VDELTA_TAPER_END_MV,
            limit_high=MAX_DISCHARGE_LIMIT,
            limit_low=0.0
        )
        max_discharge = min(max_discharge, vdelta_limit)

    return int(round(max(max_charge, 0.0))), int(round(max(max_discharge, 0.0)))

# ---------------- DATABASE ----------------
def read_today_energy_from_db():
    """Return (charged_kwh, discharged_kwh) for today"""
    try:
        db = mysql.connector.connect(
            host=DB_HOST,
            user=DB_USER,
            passwd=DB_PASSWD,
            db=DB_NAME,
            connection_timeout=5
        )
        c = db.cursor()

        sql = f"""
        SELECT
            COALESCE(MAX(seplos_energy_charged_kwh), 0),
            COALESCE(MAX(seplos_energy_discharged_kwh), 0)
        FROM {DB_TABLE}
        WHERE DATE(ts) = CURDATE()
        """
        c.execute(sql)
        row = c.fetchone()

        c.close()
        db.close()

        return float(row[0]), float(row[1])

    except Exception as e:
        dbg(1, DEBUG_DB, "DB", f"⛔ failed reading start bat-energy: {e}")
        return 0.0, 0.0

# ---------------- MODBUS ----------------
def write_to_seplos_reg(ser, addr, value, label):
    """
    Modbus RTU Write Multiple Registers (0x10). Returns True only on a CRC-valid reply.

    The caller must only record a value as written when this returns True. Until 2026-11-22 the
    loop recorded it either way; restrictive limits were re-sent by the watchdog, but a failed
    release back to the full limit (end of STANDBY or of a taper) was never retried and left the
    BMS at 0 A until the next change.
    """

    if not isinstance(value, list):
        value = [value]

    # Convert signed to unsigned 16-bit
    value = [int(v) & 0xFFFF for v in value]

    count = len(value)
    byte_count = count * 2

    frame = bytearray([
        SLAVE,
        0x10,
        (addr >> 8) & 0xFF, addr & 0xFF,
        (count >> 8) & 0xFF, count & 0xFF,
        byte_count
    ])

    for v in value:
        frame += bytes([(v >> 8) & 0xFF, v & 0xFF])

    crc = crc16(frame)
    frame += bytes([crc & 0xFF, crc >> 8])

    ser.reset_input_buffer()
    ser.write(frame)

    time.sleep(0.1)

    response = ser.read(8)

    if len(response) < 8:
        dbg(1, DEBUG_SEPLOS, "SEPL", f"⛔ No response writing {label}")
        return False

    if crc16(response[:-2]) != (response[-2] | (response[-1] << 8)):
        dbg(1, DEBUG_SEPLOS, "SEPL", f"⛔ CRC error writing {label}")
        return False

    dbg(2, DEBUG_SEPLOS, "SEPL", f"✔ Wrote {value} to {label} @0x{addr:04X}")
    return True


def read_frames(ser):
    """(pia, pib) from the pack (0x1000, 18 regs) and cell (0x1100, 26 regs) blocks, or None when
    either read fails. A failed read must skip the cycle: safe_modbus_read's zero fill gave SoC 0,
    cells 0 mV and -273 C, and with both blocks zero the cell-sum check (0 == 0) let it through."""
    pia = modbus_read(ser, 0x1000, 18)
    if pia is None or len(pia) < 18:
        dbg(1, DEBUG_SEPLOS, "SEPL", "⛔ pack read (0x1000) failed -> cycle skipped")
        return None
    pib = modbus_read(ser, 0x1100, 26)
    if pib is None or len(pib) < 26:
        dbg(1, DEBUG_SEPLOS, "SEPL", "⛔ cell read (0x1100) failed -> cycle skipped")
        return None
    return pia, pib


def safe_modbus_read(ser, start, count=1, default=0):
    r = modbus_read(ser, start, count)
    if r is None or len(r) < count:
        dbg(1, DEBUG_SEPLOS, "SEPL", f"⛔ modbus read failed @0x{start:04X}")
        return [default] * count
    return r

def modbus_read(ser, start, count):
    frame = bytearray([
        SLAVE, 0x04,
        (start >> 8) & 0xFF, start & 0xFF,
        (count >> 8) & 0xFF, count & 0xFF
    ])
    crc = crc16(frame)
    frame += bytes([crc & 0xFF, crc >> 8])

    for _ in range(MODBUS_MAX_RETRIES):
        ser.reset_input_buffer()
        dbg(4, DEBUG_SEPLOS, "SEPL", f"writing the pia or pib frame: {frame}")
        ser.write(frame)

        buf = bytearray()
        deadline = time.time() + MODBUS_RESPONSE_TIMEOUT
        while time.time() < deadline:
            if ser.in_waiting:
                try:
                    buf += ser.read(ser.in_waiting or 1)
                except serial.SerialException as e:
                    dbg(1, DEBUG_SEPLOS, "SEPL", f"⛔ serial read error: {e}")
                    break

                # Only compute expected length once we have the header
                if len(buf) >= 3:
                    expected = 3 + buf[2] + 2
                    if len(buf) >= expected:
                        break
            time.sleep(0.01)

        if len(buf) < 5:
            continue

        if crc16(buf[:-2]) != (buf[-2] | (buf[-1] << 8)):
            dbg(1, DEBUG_SEPLOS, "SEPL", f"CRC error: {buf.hex()}")
            continue

        if buf[0] != SLAVE or buf[1] != 0x04:
            continue

        data = buf[3:-2]
        expected_bytes = count * 2

        if len(data) != expected_bytes:
            dbg(1, DEBUG_SEPLOS, "SEPL",
                f"Invalid data length {len(data)} expected {expected_bytes}")
            continue

        dbg(4, DEBUG_SEPLOS, "SEPL", f"read the pia or pib buf: {buf}")

        return [(data[i] << 8) | data[i + 1] for i in range(0, expected_bytes, 2)]

    time.sleep(MODBUS_RETRY_DELAY)

    return None

# ---------------- PIC ----------------
def read_pic(ser):
    frame = bytes.fromhex("00 01 12 00 00 90 38 CF")

    ser.reset_input_buffer()
    dbg(4, DEBUG_SEPLOS, "SEPL", f"writing the pic frame: {frame}")
    ser.write(frame)

    buf = bytearray()
    deadline = time.time() + 2.0
    while time.time() < deadline:
        if ser.in_waiting:
            buf += ser.read(ser.in_waiting or 1)
            if len(buf) >= 23:
                break
        time.sleep(0.01)

    if len(buf) < 5:
        return None

    if crc16(buf[:-2]) != (buf[-2] | (buf[-1] << 8)):
        log("CRC", f"PIC CRC error: {buf.hex()}")
        return None

    dbg(4, DEBUG_SEPLOS, "SEPL", f"read the pic buf: {buf}")
    return buf[:-2]   # strip CRC

# ---------------- DATABASE ----------------
def update_db(**v):
    try:
        dbg(4, DEBUG_DB, "DB", "putting in db:")
        dbg(4, DEBUG_DB, "DB", f"seplos_alarm_active {int(v['alarm'])}")
        dbg(4, DEBUG_DB, "DB", f"seplos_warning_active {int(v['warning'])}")
        dbg(4, DEBUG_DB, "DB", f"seplos_voltage_v {v['voltage']:.2f}")
        dbg(4, DEBUG_DB, "DB", f"seplos_current_a {v['current']:.2f}")
        dbg(4, DEBUG_DB, "DB", f"seplos_direction {v['direction']}")
        dbg(4, DEBUG_DB, "DB", f"seplos_power_w {v['power']:.1f}")
        dbg(4, DEBUG_DB, "DB", f"seplos_soc_pct {v['soc']:.1f}")
        dbg(4, DEBUG_DB, "DB", f"seplos_mode {v['mode']}")
        dbg(4, DEBUG_DB, "DB", f"seplos_cell_voltage_min_v {v['vmin']:.3f}")
        dbg(4, DEBUG_DB, "DB", f"seplos_cell_voltage_max_v {v['vmax']:.3f}")
        dbg(4, DEBUG_DB, "DB", f"seplos_cell_voltage_delta_mv {v['vdiff']:.2f}")
        dbg(4, DEBUG_DB, "DB", f"seplos_cell_voltage_delta_sustained_mv {v['vdiff_sustained']:.2f}")
        dbg(4, DEBUG_DB, "DB", f"seplos_cell_voltage_delta_rest_mv {v['vdiff_rest']}")
        dbg(4, DEBUG_DB, "DB", f"seplos_temp_cell_min_c {v['tmin']:.1f}")
        dbg(4, DEBUG_DB, "DB", f"seplos_temp_cell_max_c {v['tmax']:.1f}")
        dbg(4, DEBUG_DB, "DB", f"seplos_temp_env_c {v['tenv']:.1f}")
        dbg(4, DEBUG_DB, "DB", f"seplos_temp_pow_c {v['tpow']:.1f}")
        dbg(4, DEBUG_DB, "DB", f"seplos_error_tb02_voltage {v['tb02_voltage']}")
        dbg(4, DEBUG_DB, "DB", f"seplos_error_tb03_temp {v['tb03_temp']}")
        dbg(4, DEBUG_DB, "DB", f"seplos_error_tb05_current {v['tb05_current']}")
        dbg(4, DEBUG_DB, "DB", f"seplos_error_tb07_FET_state {v['tb07_fet']}")
        dbg(4, DEBUG_DB, "DB", f"seplos_error_tb15_hardfault {v['tb15_hard_faults']}")
        dbg(4, DEBUG_DB, "DB", f"seplos_energy_charged_kwh {v['e_chg']:.3f}")
        dbg(4, DEBUG_DB, "DB", f"seplos_energy_discharged_kwh {v['e_dis']:.3f}")

        db = mysql.connector.connect(
            host=DB_HOST,
            user=DB_USER,
            passwd=DB_PASSWD,
            db=DB_NAME,
            connection_timeout=5
        )
        c = db.cursor()

        # Several columns accumulate the WORST CASE over the 5-min DB row via LEAST/GREATEST,
        # instead of overwriting with the 2 s snapshot -- so the chart no longer misses the
        # dips/peaks:
        #   - lowest soc (deepest dip), vmin, temp_cell_min -> LEAST
        #   - highest vmax, vdelta, temp_cell_max, temp_env/pow -> GREATEST
        # The per-cell min/max cell voltage is NO LONGER here but in battery_debugging (debug
        # only, decoupled). The aggregate vmin/vmax here stays consistent:
        # MIN(cell*_min) in battery_debugging == seplos_cell_voltage_min_v at the same ts.
        # Own 5-min ts-bucket (UNIQUE), same as battery_debugging below: the INSERT starts the
        # interval and the ON DUPLICATE branch accumulates into it until the bucket rolls. The
        # reset is now intrinsic to the new bucket -- it no longer depends on read_resol
        # inserting a row with NULL seplos columns, which silently failed whenever read_resol
        # missed a cycle. Temp-sentinels are -999 so negative ambient temps accumulate correctly.
        # NOTE: seplos_soc_pct has column default 0 (not NULL), so the accumulation must treat
        # that 0 as "empty" -> NULLIF(...,0), else LEAST latches the row at 0.
        # A real SOC of exactly 0.0% is unreachable (LP floor 20% + LFP).
        sql = f"""
        INSERT INTO {DB_TABLE} (ts,
            seplos_alarm_active, seplos_warning_active, seplos_voltage_v, seplos_current_a,
            seplos_direction, seplos_power_w, seplos_soc_pct, seplos_mode,
            seplos_cell_voltage_min_v, seplos_cell_voltage_max_v, seplos_cell_voltage_delta_mv,
            seplos_cell_voltage_delta_sustained_mv, seplos_cell_voltage_delta_rest_mv,
            seplos_temp_cell_min_c, seplos_temp_cell_max_c, seplos_temp_env_c, seplos_temp_pow_c,
            seplos_error_tb02_voltage, seplos_error_tb03_temp, seplos_error_tb05_current,
            seplos_error_tb07_FET_state, seplos_error_tb15_hardfault,
            seplos_energy_charged_kwh, seplos_energy_discharged_kwh)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            seplos_alarm_active=VALUES(seplos_alarm_active),
            seplos_warning_active=VALUES(seplos_warning_active),
            seplos_voltage_v=VALUES(seplos_voltage_v),
            seplos_current_a=VALUES(seplos_current_a),
            seplos_direction=VALUES(seplos_direction),
            seplos_power_w=VALUES(seplos_power_w),
            seplos_soc_pct=LEAST(COALESCE(NULLIF(seplos_soc_pct, 0), 999), VALUES(seplos_soc_pct)),
            seplos_mode=VALUES(seplos_mode),
            seplos_cell_voltage_min_v=LEAST(COALESCE(seplos_cell_voltage_min_v, 9.999), VALUES(seplos_cell_voltage_min_v)),
            seplos_cell_voltage_max_v=GREATEST(COALESCE(seplos_cell_voltage_max_v, 0), VALUES(seplos_cell_voltage_max_v)),
            seplos_cell_voltage_delta_mv=GREATEST(COALESCE(seplos_cell_voltage_delta_mv, 0), VALUES(seplos_cell_voltage_delta_mv)),
            seplos_cell_voltage_delta_sustained_mv=GREATEST(COALESCE(seplos_cell_voltage_delta_sustained_mv, 0), VALUES(seplos_cell_voltage_delta_sustained_mv)),
            seplos_cell_voltage_delta_rest_mv=IF(VALUES(seplos_cell_voltage_delta_rest_mv) IS NULL,
                seplos_cell_voltage_delta_rest_mv,
                LEAST(COALESCE(seplos_cell_voltage_delta_rest_mv, 65535), VALUES(seplos_cell_voltage_delta_rest_mv))),
            seplos_temp_cell_min_c=LEAST(COALESCE(seplos_temp_cell_min_c, 999), VALUES(seplos_temp_cell_min_c)),
            seplos_temp_cell_max_c=GREATEST(COALESCE(seplos_temp_cell_max_c, -999), VALUES(seplos_temp_cell_max_c)),
            seplos_temp_env_c=GREATEST(COALESCE(seplos_temp_env_c, -999), VALUES(seplos_temp_env_c)),
            seplos_temp_pow_c=GREATEST(COALESCE(seplos_temp_pow_c, -999), VALUES(seplos_temp_pow_c)),
            seplos_error_tb02_voltage=VALUES(seplos_error_tb02_voltage),
            seplos_error_tb03_temp=VALUES(seplos_error_tb03_temp),
            seplos_error_tb05_current=VALUES(seplos_error_tb05_current),
            seplos_error_tb07_FET_state=VALUES(seplos_error_tb07_FET_state),
            seplos_error_tb15_hardfault=VALUES(seplos_error_tb15_hardfault),
            seplos_energy_charged_kwh=VALUES(seplos_energy_charged_kwh),
            seplos_energy_discharged_kwh=VALUES(seplos_energy_discharged_kwh)
        """

        c.execute(sql, (
            er.bucket(),                       # ts                       5-min bucket
            int(v["alarm"]),                   # seplos_alarm_active      int
            int(v["warning"]),                 # seplos_warning_active    int
            float(v["voltage"]),               # seplos_voltage_v         float
            float(v["current"]),               # seplos_current_a         float
            v["direction"],                    # seplos_direction         enum
            float(v["power"]),                 # seplos_power_w           double
            float(v["soc"]),                   # seplos_soc_pct           float
            int(v["mode"]),                    # seplos_mode              int
            float(v["vmin"]),                  # seplos_cell_voltage_min_v float
            float(v["vmax"]),                  # seplos_cell_voltage_max_v float
            float(v["vdiff"]),                 # seplos_cell_voltage_delta_mv float
            float(v["vdiff_sustained"]),       # seplos_cell_voltage_delta_sustained_mv float
            v["vdiff_rest"],                   # seplos_cell_voltage_delta_rest_mv  float or None
            float(v["tmin"]),                  # seplos_temp_cell_min_c   float
            float(v["tmax"]),                  # seplos_temp_cell_max_c   float
            float(v["tenv"]),                  # seplos_temp_env_c        float
            float(v["tpow"]),                  # seplos_temp_pow_c        float
            int(v["tb02_voltage"]),            # seplos_error_tb02_voltage tinyint
            int(v["tb03_temp"]),               # seplos_error_tb03_temp    tinyint
            int(v["tb05_current"]),            # seplos_error_tb05_current tinyint
            int(v["tb07_fet"]),                # seplos_error_tb07_FET_state tinyint
            int(v["tb15_hard_faults"]),        # seplos_error_tb15_hardfault tinyint
            float(v["e_chg"]),                 # seplos_energy_charged_kwh double
            float(v["e_dis"]),                 # seplos_energy_discharged_kwh double
        ))
        db.commit()

        # --- battery_debugging: per-cell 5-min min/max cell voltage -------------------
        # Its own 5-min row on the ts bucket (UNIQUE), decoupled from read_resol. Each cell gives
        # the same 2 s value for its _min_v and _max_v; ON DUPLICATE KEY UPDATE with
        # LEAST/GREATEST accumulates the worst case until the bucket rolls.
        now = datetime.now()
        ts_bucket = now.replace(minute=(now.minute // 5) * 5, second=0, microsecond=0)
        cell_v = [round(mv / 1000.0, 3) for mv in v["cells"]]
        c.execute(_DEBUG_SQL, (ts_bucket, *[x for cv in cell_v for x in (cv, cv)]))
        db.commit()

        c.close()
        db.close()

    except Exception as e:
        dbg(1, DEBUG_DB, "DB", f"⛔ problem with database: {str(e)}")


# ---------------- BMS COMMAND (decided by control_growatt) ----------------
# A standby holds the BMS PCS limits at 0 A. control_growatt decides it (it knows whether sph5k.conf
# or the optimizer's plan is in charge, and has applied its SoC locks) and writes bms_command id=1
# every loop; this process only executes it, being the sole user of the RS485 bus. A row older than
# BMS_CMD_MAX_AGE_S (control_growatt loops every 1-3 min) or a missing one means "no standby": the
# normal limits apply and the tapers in calculate_dynamic_limits still protect the cells.
# (Until 2026-12-03 this read battery_schedule itself, so a STANDBY in the plan blocked a manual
# CHARGE with control_source=FILE.)
BMS_CMD_MAX_AGE_S = 600


def standby_from_command(row, max_age_s=BMS_CMD_MAX_AGE_S):
    """PURE: bms_command row (standby, source, age_s) or None -> (standby?, reason text)."""
    if not row:
        return False, "geen bms_command"
    standby, source, age = row
    if age is None or age > max_age_s:
        return False, f"bms_command verouderd ({age}s)"
    return bool(standby), f"{source or '?'} ({age}s)"


def _read_bms_command():
    """(standby, source, age_s) from bms_command id=1, or None on error/missing."""
    try:
        db  = mysql.connector.connect(host=DB_HOST, user=DB_USER, passwd=DB_PASSWD,
                                      db=DB_NAME, connection_timeout=3)
        cur = db.cursor()
        cur.execute("SELECT standby, source, TIMESTAMPDIFF(SECOND, updated_at, NOW()) "
                    "FROM bms_command WHERE id=1")
        row = cur.fetchone()
        db.close()
        return row
    except Exception as exc:
        dbg(2, DEBUG_MAIN, "MAIN", f"bms_command query failed: {exc}")
        return None


def read_sph_voltage():
    """Newest SPH pack voltage from the DB (written by read_growatt, ~60 s cadence). For the
    cross-check on a vdelta event: is the Seplos terminal voltage reliable? Baseline (2026-09-04):
    both agreed within 20 mV. Returns (V, source ts) or (None, None). Best effort -- must NEVER
    crash the BMS loop, so everything is in try/except. (NB 2026-11-09: the SPH voltage is the
    BMS value over CAN, so not truly independent.)"""
    try:
        db = mysql.connector.connect(host=DB_HOST, user=DB_USER, passwd=DB_PASSWD,
                                     db=DB_NAME, connection_timeout=3)
        cur = db.cursor()
        cur.execute("SELECT sph_bat_voltage_v, ts FROM energy "
                    "WHERE sph_bat_voltage_v IS NOT NULL ORDER BY ts DESC LIMIT 1")
        row = cur.fetchone()
        db.close()
        if not row or row[0] is None:
            return None, None
        return float(row[0]), row[1]
    except Exception as exc:
        dbg(1, DEBUG_MAIN, "MAIN", f"SPH voltage query failed: {exc}")
        return None, None


# ---------------- MAIN ----------------
def main():
    ser = serial.Serial(PORT, BAUD, parity=PARITY, timeout=TIMEOUT)
    dbg(2, DEBUG_MAIN, "MAIN", "Seplos main; monitor running")

    last_ts = time.time()
    last_date = date.today()

    # ---- bootstrap daily energy from DB ----
    start_chg_kwh, start_dis_kwh = read_today_energy_from_db()
    energy_chg_wh = start_chg_kwh * 1000.0
    energy_dis_wh = start_dis_kwh * 1000.0

    dbg(2, DEBUG_MAIN, "MAIN",
        f"Energy start values from DB → "
        f"charge={start_chg_kwh:.3f} kWh, "
        f"discharge={start_dis_kwh:.3f} kWh"
    )

    try:
        last_charge_limit = None
        last_discharge_limit = None
        last_charge_write_ts = 0.0
        last_discharge_write_ts = 0.0
        bms_standby          = False  # cached standby command from control_growatt (bms_command)
        bms_reason           = None   # its source/age text, logged on change
        bms_cmd_ts           = 0.0    # timestamp of last DB query
        BMS_CMD_INTERVAL     = 30.0   # seconds between bms_command queries
        last_vdelta_taper_active = False
        last_vmin_taper_active   = False
        vmin_alerted             = False   # the vmin-taper push was sent for the current taper event
        sph_logged_this_event    = False   # log the SPH cross-check once per limit event, not every poll
        vdelta_taper_count  = 0   # consecutive readings >= VDELTA_TAPER_START_MV
        vmin_taper_count    = 0   # consecutive readings <= VMIN_TAPER_START_MV
        TAPER_DEBOUNCE      = 5   # readings (~10 s) before taper + alert activate
        vdelta_window = deque(maxlen=TAPER_DEBOUNCE)  # last N vdelta readings
        vmin_window   = deque(maxlen=TAPER_DEBOUNCE)  # last N vmin readings
        rest_count    = 0   # consecutive readings with |I| < REST_CURRENT_A
        prev_cell_v    = None   # last accepted cell frame, for the plausibility guard
        prev_current_a = 0.0
        cell_rejects   = 0      # consecutive rejected frames
        while True:
            frames = read_frames(ser)
            if frames is None:
                time.sleep(2)
                continue
            pia, pib = frames

            pic = read_pic(ser)
            if not pic or len(pic) < 21:   # highest index you use is pic[20]
                dbg(1, DEBUG_MAIN, "MAIN", f"PIC frame too short ({0 if not pic else len(pic)} bytes)")
                time.sleep(2)
                continue

            pack_voltage = pia[0] / 100.0
            pack_current = s16(pia[1]) / 100.0
            soc = pia[5] / 10.0
            soh = pia[6] / 10.0    # 0x1006 State of Health (PCT10) — register map: seplos_tool.py
            cycles = pia[7]        # 0x1007 charge cycle counter (U16)
            mode_raw = pic[11]
            mode_str = MODE_MAP.get(mode_raw, f"Unknown (0x{mode_raw:02X})")

            cell_v = [v for v in pib[0:16]]
            cell_t = [temp(v) for v in pib[16:20]]
            env_t = temp(pib[24])
            pow_t = temp(pib[25])

            # Drop an implausible frame before anything consumes it -- the limits, the taper
            # debounce and above all update_db(), whose LEAST() would otherwise pin this bucket's
            # minimum to a value the pack never had. See check_cell_frame().
            accept, why = check_cell_frame(cell_v, prev_cell_v, pack_current,
                                           prev_current_a, cell_rejects, pack_voltage)
            if not accept:
                cell_rejects += 1
                # Log the whole frame, not just the verdict: RESOL-style, the only way to work out
                # what these frames actually carry is to see one.
                dbg(1, DEBUG_SEPLOS, "SEPL",
                    f"⚠ implausible cell frame rejected ({cell_rejects}/{MAX_CELL_REJECTS}): {why}"
                    f" | cells mV: {cell_v}")
                time.sleep(2)   # same cadence as the short-PIC-frame path above
                continue
            if cell_rejects:
                dbg(1, DEBUG_SEPLOS, "SEPL",
                    f"cell frame plausible again after {cell_rejects} rejected")
                cell_rejects = 0
            prev_cell_v, prev_current_a = cell_v, pack_current

            vmin, vmax = min(cell_v), max(cell_v)
            vmin_idx  = cell_v.index(vmin) + 1   # 1-based cell number
            vmax_idx  = cell_v.index(vmax) + 1
            tmin, tmax = min(cell_t), max(cell_t)
            tmin_idx  = cell_t.index(tmin) + 1   # 1-based temp-sensor number (4 sensors, not per-cell)
            tmax_idx  = cell_t.index(tmax) + 1
            vdelta = vmax - vmin

            # ------------------------------------------
            # Debounce taper conditions (taper + alert
            # only activate after TAPER_DEBOUNCE consecutive readings)
            # ------------------------------------------
            vdelta_window.append(vdelta)
            vmin_window.append(vmin)

            if vdelta >= VDELTA_TAPER_START_MV:
                vdelta_taper_count = min(vdelta_taper_count + 1, TAPER_DEBOUNCE)
            else:
                vdelta_taper_count = 0

            if vmin <= VMIN_TAPER_START_MV:
                vmin_taper_count = min(vmin_taper_count + 1, TAPER_DEBOUNCE)
            else:
                vmin_taper_count = 0

            vdelta_taper_active = vdelta_taper_count >= TAPER_DEBOUNCE
            vmin_taper_active   = vmin_taper_count   >= TAPER_DEBOUNCE

            # Worst-case values over debounce window (highest vdelta, lowest vmin)
            vdelta_worst = max(vdelta_window)
            vmin_worst   = min(vmin_window)

            # Sustained vdelta = LOWEST vdelta over the debounce window (~10 s floor).
            # A 1-2 sample transient spike leaves the window min low; only genuinely
            # sustained divergence raises it. This is exactly the taper decision var:
            # vdelta_taper_active <=> min(window) >= VDELTA_TAPER_START_MV. Stored as
            # 5-min MAX-HOLD → peak sustained level per DB row (graph: solid vs dotted).
            vdelta_sustained = min(vdelta_window)

            # Rest spread = cell divergence with (almost) no current. Under load vdelta is
            # dominated by differences in internal resistance (cell 9 sags ~9 mV extra at
            # 60 A) and says nothing about balance. At rest that term vanishes, so this is
            # the metric that tracks true SoC balance / cell ageing. Stored as the 5-min
            # MINIMUM = the most relaxed instant in the row.
            rest_count  = rest_count + 1 if abs(pack_current) < REST_CURRENT_A else 0
            vdelta_rest = float(vdelta) if rest_count >= REST_DEBOUNCE else None

            # State-change logging + alert (only when debounce threshold crossed)
            # Messages use worst-case value from the debounce window
            if vdelta_taper_active and not last_vdelta_taper_active:
                msg = (f"Vdelta taper: {vdelta_worst} mV (grens {VDELTA_TAPER_START_MV} mV) "
                       f"cel#{vmin_idx}={vmin_worst} mV cel#{vmax_idx}={vmax} mV soc={soc}%")
                dbg(1, DEBUG_MAIN, "MAIN", f"⚠ VDELTA taper STARTED: {msg}")
                alert_trigger('vdelta_taper', msg)
            elif not vdelta_taper_active and last_vdelta_taper_active:
                msg = f"Vdelta taper gestopt: {vdelta} mV cel#{vmin_idx}={vmin} mV soc={soc}%"
                dbg(1, DEBUG_MAIN, "MAIN", f"✓ VDELTA taper STOPPED: {msg}")
                alert_clear('vdelta_taper', msg)
            last_vdelta_taper_active = vdelta_taper_active

            action, vmin_alerted = vmin_alert_step(vmin_taper_active, last_vmin_taper_active,
                                                   vmin_alerted, soc)
            if vmin_taper_active and not last_vmin_taper_active:
                msg = (f"Vmin taper: cel#{vmin_idx}={vmin_worst} mV (grens {VMIN_TAPER_START_MV} mV) "
                       f"vdelta={vdelta_worst} mV soc={soc}%")
                dbg(1, DEBUG_MAIN, "MAIN", f"⚠ VMIN taper STARTED: {msg}"
                    + ("" if action == "trigger" else f" (geen melding: soc <= {VMIN_ALERT_MIN_SOC:g}%)"))
                if action == "trigger":
                    alert_trigger('vmin_taper', msg)
            elif not vmin_taper_active and last_vmin_taper_active:
                msg = f"Vmin taper gestopt: cel#{vmin_idx}={vmin} mV soc={soc}%"
                dbg(1, DEBUG_MAIN, "MAIN", f"✓ VMIN taper STOPPED: {msg}")
                if action == "clear":
                    alert_clear('vmin_taper', msg)
            last_vmin_taper_active = vmin_taper_active

            # Effective values passed to taper calculation: worst-case over debounce window,
            # suppressed (no taper) until the debounce count is reached
            vdelta_eff = vdelta_worst if vdelta_taper_active else 0
            vmin_eff   = vmin_worst   if vmin_taper_active   else VMIN_TAPER_START_MV + 1

            # ------------------------------------------
            # Dynamic PCS current limit control
            # ------------------------------------------

            charge_limit, discharge_limit = calculate_dynamic_limits(
                soc,
                vmin_eff,
                vmax,
                vdelta_eff,
                tmax,
                tmin
            )

            # Refresh the standby command (decided by control_growatt) every 30 s
            now_ts = time.time()
            if now_ts - bms_cmd_ts > BMS_CMD_INTERVAL:
                new_standby, new_reason = standby_from_command(_read_bms_command())
                if new_standby != bms_standby or (bms_reason or "").split(" (")[0] != new_reason.split(" (")[0]:
                    dbg(1, DEBUG_MAIN, "MAIN", f"BMS command: {'STANDBY (0 A)' if new_standby else 'free'} [{new_reason}]")
                bms_standby, bms_reason, bms_cmd_ts = new_standby, new_reason, now_ts

            # STANDBY: override BMS limits to 0A — sole writer for BMS registers, on control_growatt's
            # command. Skip override if SOC is critically low (emergency discharge protection).
            if bms_standby and soc > SOC_LOW_STOP:
                charge_limit    = 0
                discharge_limit = 0

            # Write on change; also re-send periodically when actively restricting
            # so a Growatt reboot doesn't silently lose a taper limit.
            now = time.time()

            if charge_limit != last_charge_limit or \
               (charge_limit != MAX_CHARGE_LIMIT and now - last_charge_write_ts > WATCHDOG_INTERVAL):
                if write_to_seplos_reg(ser, REG_PCS_CHG_LIMIT, charge_limit, "PCS Charge Limit"):
                    dbg(1, DEBUG_MAIN, "MAIN", f"⛔ Charge limit changed to {charge_limit}")
                    last_charge_limit = charge_limit
                    last_charge_write_ts = now
                else:   # not confirmed -> try again next poll (~2 s)
                    dbg(1, DEBUG_MAIN, "MAIN", f"⛔ Charge limit {charge_limit} NOT confirmed — retry next poll")

            if discharge_limit != last_discharge_limit or \
               (discharge_limit != MAX_DISCHARGE_LIMIT and now - last_discharge_write_ts > WATCHDOG_INTERVAL):
                if write_to_seplos_reg(ser, REG_PCS_DIS_LIMIT, -discharge_limit, "PCS Discharge Limit"):
                    dbg(1, DEBUG_MAIN, "MAIN", f"⛔ Discharge limit changed to {-discharge_limit}")
                    last_discharge_limit = discharge_limit
                    last_discharge_write_ts = now
                else:   # not confirmed -> try again next poll (~2 s)
                    dbg(1, DEBUG_MAIN, "MAIN", f"⛔ Discharge limit {-discharge_limit} NOT confirmed — retry next poll")

            direction = "charge" if pack_current > 0 else "discharge" if pack_current < 0 else "idle"

            today = date.today()
            if today != last_date:
                dbg(2, DEBUG_MAIN, "MAIN", "New day detected → reset energy counters")
                energy_chg_wh = 0.0
                energy_dis_wh = 0.0
                last_date = today

            now = time.time()
            dt = now - last_ts
            last_ts = now
            dt = min(dt, 5.0)   # safety clamp
            power = pack_voltage * pack_current
            energy_wh = power * dt / 3600.0

            if pack_current > 0:
                energy_chg_wh += energy_wh
            elif pack_current < 0:
                energy_dis_wh += abs(energy_wh)

            energy_charged_kwh = energy_chg_wh / 1000.0
            energy_discharged_kwh = energy_dis_wh / 1000.0


            # -------- REAL-TIME EVENTS --------
            tb02_voltage = pic[12]
            tb03_temp = pic[13]
            tb05_current = pic[15]
            tb07_FET_state = pic[18]
            tb15_hard_faults = pic[20]
            active_voltage_alarms = decode_bitmask(tb02_voltage, TB02_voltage_events)
            active_temp_alarms = decode_bitmask(tb03_temp, TB03_temp_events)
            active_current_alarms = decode_bitmask(tb05_current, TB05_current_events)
            active_FET_states = decode_bitmask(tb07_FET_state, TB07_FET_state)
            active_hard_faults = decode_bitmask(tb15_hard_faults, TB15_hard_faults)

            # Determine alarms and warnings
            alarm_active = bool(active_voltage_alarms or active_temp_alarms or active_current_alarms or active_hard_faults)
            if alarm_active:
                dbg(1, DEBUG_MAIN, "MAIN", f"active_voltage_alarms : {active_voltage_alarms} active_temp_alarms {active_temp_alarms} active_current_alarms {active_current_alarms} active_FET_states {active_FET_states} active_hard_faults {active_hard_faults}")
            warning_active = False  # extend here if warning bits are added

            # -------- DISPLAY --------
            dbg(2, DEBUG_MAIN, "MAIN", "=" * 60)
            dbg(2, DEBUG_MAIN, "MAIN", f"SOC              :    {soc:6.1f} %")
            dbg(2, DEBUG_MAIN, "MAIN", f"SOH              :    {soh:6.1f} %")
            dbg(2, DEBUG_MAIN, "MAIN", f"Cycles           :    {cycles:6d} x")
            dbg(2, DEBUG_MAIN, "MAIN", f"Voltage          :    {pack_voltage:6.2f} V")
            dbg(2, DEBUG_MAIN, "MAIN", f"Current          :    {pack_current:6.2f} A")
            dbg(2, DEBUG_MAIN, "MAIN", f"Mode             :    {mode_str} (0x{mode_raw:02X})")
            dbg(2, DEBUG_MAIN, "MAIN", f"Power            :    {power:7.1f} W ({direction})")
            dbg(2, DEBUG_MAIN, "MAIN", f"Cell V           :    min {vmin:4.0f} mV (cel {vmin_idx:2d}) – max {vmax:4.0f} mV (cel {vmax_idx:2d})   Δ {(vmax-vmin):5.1f} mV")
            dbg(2, DEBUG_MAIN, "MAIN", f"Cell Temp        :    min {tmin:5.1f} °C (sensor {tmin_idx}) – max {tmax:5.1f} °C (sensor {tmax_idx})")
            dbg(2, DEBUG_MAIN, "MAIN", f"Environm Temp    :    {env_t:5.1f} °C")
            dbg(2, DEBUG_MAIN, "MAIN", f"Power PCB Temp   :    {pow_t:5.1f} °C")
            dbg(2, DEBUG_MAIN, "MAIN", f"energy_char_kwh  :    {energy_charged_kwh:5.3f} kWh")
            dbg(2, DEBUG_MAIN, "MAIN", f"energy_dis_kwh   :    {energy_discharged_kwh:5.3f} kWh")
            dbg(2, DEBUG_MAIN, "MAIN", f"charge limit          {charge_limit} A")
            dbg(2, DEBUG_MAIN, "MAIN", f"discharge limit       {-discharge_limit} A")
            dbg(2, DEBUG_MAIN, "MAIN", f"active voltage alarms {active_voltage_alarms}")
            dbg(2, DEBUG_MAIN, "MAIN", f"active temp alarms    {active_temp_alarms}")
            dbg(2, DEBUG_MAIN, "MAIN", f"active current alarms {active_current_alarms}")
            dbg(2, DEBUG_MAIN, "MAIN", f"active FET states     {active_FET_states}")
            dbg(2, DEBUG_MAIN, "MAIN", f"active hard faults    {active_hard_faults}")
            if charge_limit == MAX_CHARGE_LIMIT and discharge_limit == MAX_DISCHARGE_LIMIT:
                sph_logged_this_event = False          # limits back to normal -> the next event may log again
            if charge_limit != MAX_CHARGE_LIMIT or discharge_limit != MAX_DISCHARGE_LIMIT:
                dbg(1, DEBUG_MAIN, "MAIN", f"⛔ cel#{vmin_idx}={vmin} mV, cel#{vmax_idx}={vmax} mV, vdelta {vmax-vmin} mV, tmax {tmax} °C, soc {soc} %")
                dbg(1, DEBUG_MAIN, "MAIN", f"⛔ charge_limit_A        {charge_limit} A discharge_limit_A {-discharge_limit} A")
                # BURST: all 16 cells + the independent terminal voltage at once, to tell whether a
                # bank sag (e.g. cells 10-16, 2026-09-02 21:07) is REAL or a sense artefact.
                # gap ~0 -> cell sum == terminal -> the voltage really sags; gap ~+0.85 V -> the
                # measurement reads low, the terminal does not.
                _csum = sum(cell_v) / 1000.0
                dbg(1, DEBUG_MAIN, "MAIN",
                    f"🔬 BURST cells_mv={cell_v} sum={_csum:.2f}V term={pack_voltage:.2f}V "
                    f"gap={pack_voltage - _csum:+.3f}V I={pack_current:.1f}A")
                # Cross-check against the SECOND device (Growatt/SPH). Once per event, and only AFTER
                # the protection write above, so the DB query never delays the taper.
                # sph ~ term -> two devices agree, the Seplos terminal is reliable as BURST reference.
                if not sph_logged_this_event:
                    sph_logged_this_event = True
                    _sphv, _sphts = read_sph_voltage()
                    if _sphv is not None:
                        dbg(1, DEBUG_MAIN, "MAIN",
                            f"🔬 SPH-XCHECK growatt={_sphv:.2f}V (bron-ts {_sphts}) "
                            f"vs seplos-term={pack_voltage:.2f}V diff={_sphv - pack_voltage:+.3f}V")

            # ---- PIC byte explanation ----
            dbg(4, DEBUG_MAIN, "MAIN", "=" * 60)
            for i, b in enumerate(pic):
                desc = PIC_BYTE_DESC.get(i, "Reserved")
                extra = f" → {MODE_MAP.get(b, 'Unknown')}" if i == 11 else ""
                dbg(4, DEBUG_MAIN, "MAIN", f"PIC byte {i:02d}: 0x{b:02X} ({b:3d}) | {desc}{extra}")



            update_db(
                alarm = alarm_active,
                warning= warning_active,
                voltage=pack_voltage,
                current=pack_current,
                direction=direction,
                power=power,
                soc=soc,
                mode=mode_raw,
                vmin=vmin /1000,
                vmax=vmax / 1000,
                vdiff=(vmax - vmin),
                vdiff_sustained=vdelta_sustained,
                vdiff_rest=vdelta_rest,
                tmin=tmin,
                tmax=tmax,
                tenv = env_t,
                tpow = pow_t,
                tb02_voltage=tb02_voltage,
                tb03_temp=tb03_temp,
                tb05_current=tb05_current,
                tb07_fet=tb07_FET_state,
                tb15_hard_faults=tb15_hard_faults,
                e_chg=energy_charged_kwh,   # today
                e_dis=energy_discharged_kwh,  # today
                cells=cell_v                 # 16 celspanningen (mV) -> seplos_cel1..16_voltage_v
            )

            time.sleep(2)

    except KeyboardInterrupt:
        log("STOP", "User stopped")
    finally:
        ser.close()

if __name__ == "__main__":
    main()
