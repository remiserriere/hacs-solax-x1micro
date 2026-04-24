"""Binary frame decoder for SolaX Pocket WiFi MQTT data."""

from __future__ import annotations

import logging
import struct
from typing import Any

_LOGGER = logging.getLogger(__name__)


FRAME_MAGIC = b"$$"

# X1-Micro 2-in-1: function code 0x1C, 107 bytes
FRAME_LENGTH_2IN1 = 107  # exact byte count for a real-time data frame
FUNC_CODE_2IN1 = 0x1C

# X1-Micro 4-in-1: function code 0x1D, 146 bytes
# Extended header adds: rated_power block (7 bytes) + second SN copy (21 bytes)
# Data section adds: vpv3/vpv4, ipv3/ipv4, ppv3/ppv4 (+12 bytes), -1 byte preamble
FRAME_LENGTH_4IN1 = 146
FUNC_CODE_4IN1 = 0x1D

# Data section base offsets
_DATA_OFF_2IN1 = 0x3A
_DATA_OFF_4IN1 = 0x56


def crc16_buypass(data: bytes) -> int:
    """Compute CRC-16/BUYPASS (also known as CRC-16/VERIFONE) checksum."""
    crc = 0x0000
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x8005) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def _check_common_header(data: bytes, expected_len: int, expected_func: int) -> bool:
    """Validate magic, length, function code, and CRC."""
    if len(data) != expected_len:
        _LOGGER.debug("Frame length %d, expected %d", len(data), expected_len)
        return False
    if data[:2] != FRAME_MAGIC:
        _LOGGER.debug("Frame magic mismatch: %s", data[:2].hex())
        return False
    if data[7] != expected_func:
        _LOGGER.debug("Func code 0x%02X, expected 0x%02X", data[7], expected_func)
        return False
    expected_crc = struct.unpack_from(">H", data, expected_len - 2)[0]
    computed_crc = crc16_buypass(data[: expected_len - 2])
    if computed_crc != expected_crc:
        _LOGGER.debug(
            "CRC mismatch: computed 0x%04X, frame has 0x%04X",
            computed_crc,
            expected_crc,
        )
        return False
    return True


def _decode_2in1(data: bytes) -> dict[str, Any] | None:
    """Decode a 107-byte X1-Micro 2-in-1 real-time data frame (func code 0x1C).

    Frame layout (exactly 107 bytes for X1-Micro real-time data):
      0x00  2  Magic "$$"
      0x02  2  Total length (LE)
      0x04  1  Message type (0x08 = data upload)
      0x05  1  Protocol version
      0x06  1  Sequence number
      0x07  1  Function code (0x1C = real-time data)
      0x08 21  WiFi module SN (ASCII, null-padded)
      0x1D  1  Number of inverters
      0x1E  1  DSP firmware version
      0x1F  1  ARM firmware version
      0x20  1  Reserved
      0x21  1  Hardware version
      0x22  1  Firmware major
      0x23  1  Firmware minor
      0x24  1  Reserved
      0x25 21  Inverter SN (ASCII, null-padded)
      0x3A 47  Data section (see below)
      0x69  2  Checksum (BE)

    Data section (offsets relative to 0x3A) — layout is fixed regardless of mode:
      0   rated_power_W   ×1 W
      2   const_0x0205    invariant frame-type marker (always 0x0205)
      4   run_mode        enum (1=Normal, 0=Standby)
      5   reserved        always 0x0028
      7   grid_voltage_V  ×0.1 V
      9   grid_current_A  ×0.1 A  (single byte)
      10  padding         always 0x00
      11  ac_power_W      ×1 W    (always present; 0 W when no AC output)
      13  grid_freq_Hz    ×0.01 Hz
      15  vpv1_V          ×0.1 V  (always present; open-circuit V when tracking off)
      17  vpv2_V          ×0.1 V  (always present; open-circuit V when tracking off)
      19  ipv1_A          ×0.1 A  (valid only in dual-MPPT mode; 0 otherwise)
      21  ipv2_A          ×0.1 A  (valid only in dual-MPPT mode; 0 otherwise)
      23  ppv1_W          ×1 W    (valid only in dual-MPPT mode; 0 otherwise)
      25  ppv2_W          ×1 W    (valid only in dual-MPPT mode; 0 otherwise)
      27  mppt_mode       0=single-MPPT, 2=dual-MPPT
      29  e_total_kWh     ×0.1 kWh (always present)
      31  reserved        always 0
      33  e_today_kWh     ×0.1 kWh (always present)
      35  temperature1_C  ×1 °C
      37  temperature2_C  ×1 °C
      39  status_flags    0x0003 in normal operation

    Single-MPPT vs dual-MPPT on the X1-Micro 2-in-1:
      The X1-Micro has two independent PV inputs (MPPT1 and MPPT2). When both
      inputs produce enough power the inverter tracks them in dual-MPPT mode
      (mppt_mode=2) and the per-channel fields (ipv1/ipv2, ppv1/ppv2) contain
      meaningful individual measurements.

      When irradiance is too low (dawn/dusk), one input is heavily shaded, or
      one panel is disconnected, the inverter operates in single-MPPT mode
      (mppt_mode=0). The per-channel fields are 0 in this mode. Critically,
      ac_power, vpv1/vpv2, e_total, and e_today are present and valid in both
      modes at the same fixed offsets.
    """
    if not _check_common_header(data, FRAME_LENGTH_2IN1, FUNC_CODE_2IN1):
        return None

    OFF = _DATA_OFF_2IN1

    def u16(off: int) -> int:
        return struct.unpack_from("<H", data, OFF + off)[0]

    def u8(off: int) -> int:
        return data[OFF + off]

    # Validate invariant fields that distinguish real-time data from other
    # 107-byte frame variants that might share the same magic and function code.
    if u16(2) != 0x0205:
        _LOGGER.debug("2-in-1 frame-type marker mismatch: 0x%04X", u16(2))
        return None
    if u16(5) != 0x0028:
        _LOGGER.debug("2-in-1 reserved field mismatch: 0x%04X", u16(5))
        return None

    wifi_sn = data[0x08:0x1D].rstrip(b"\x00").decode("ascii", errors="replace")
    inv_sn  = data[0x25:0x3A].rstrip(b"\x00").decode("ascii", errors="replace")

    # Determine operating mode from the mppt_mode field.
    # dual-MPPT (mppt_mode=2): both channels track independently; per-channel
    # fields (ipv1/ipv2, ppv1/ppv2) contain individual measurements.
    # single-MPPT (mppt_mode=0): one channel or low-power; per-channel fields
    # are 0 and reported as None.  ac_power, vpv1/vpv2, e_total, and e_today
    # are valid and populated at the same offsets in both modes.
    dual_mppt = u16(27) == 2
    if dual_mppt:
        ipv1: float | None = u16(19) / 10.0
        ipv2: float | None = u16(21) / 10.0
        ppv1: int | None = u16(23)
        ppv2: int | None = u16(25)
        pdc_total: int | None = ppv1 + ppv2
    else:
        ipv1 = ipv2 = ppv1 = ppv2 = pdc_total = None

    return {
        "inverter_model": "2in1",
        "wifi_sn": wifi_sn,
        "inverter_sn": inv_sn,
        "rated_power_W": u16(0),
        "run_mode": u8(4),
        "grid_voltage_V": u16(7) / 10.0,
        "grid_current_A": u8(9) / 10.0,
        "ac_power_W": u16(11),
        "grid_freq_Hz": u16(13) / 100.0,
        "vpv1_V": u16(15) / 10.0,
        "vpv2_V": u16(17) / 10.0,
        "ipv1_A": ipv1,
        "ipv2_A": ipv2,
        "ppv1_W": ppv1,
        "ppv2_W": ppv2,
        "pdc_total_W": pdc_total,
        "e_total_kWh": u16(29) / 10.0,
        "e_today_kWh": u16(33) / 10.0,
        "temperature1_C": u16(35),
        "temperature2_C": u16(37),
        "status_flags": u16(39),
        "dual_mppt": dual_mppt,
    }


def _decode_4in1(data: bytes) -> dict[str, Any] | None:
    """Decode a 146-byte X1-Micro 4-in-1 real-time data frame (func code 0x1D).

    The 4-in-1 has integrated WiFi (no separate dongle) and 4 PV string inputs
    tracked across 2 MPPT controllers.  Its frame extends the 2-in-1 format:

    Frame layout (146 bytes):
      0x00  2  Magic "$$"
      0x02  2  Total length (LE)
      0x04  1  Message type (0x08)
      0x05  1  Protocol version
      0x06  1  Sequence number
      0x07  1  Function code (0x1D)
      0x08 21  WiFi/device SN (ASCII, null-padded) — same as inverter SN
      0x1D  8  Firmware info (identical layout to 2-in-1)
      0x25 21  Inverter SN (ASCII, null-padded)
      0x3A  7  Extra block: rated_power(2 LE) + dsp_fw_major(1) + dsp_fw_minor(1) + flags(3)
      0x41 21  Second SN copy (integrated WiFi = same value as above)
      0x56 58  Data section (see below)
      0x90  2  CRC (BE)

    Data section (offsets relative to 0x56):
      0   run_mode        1=Normal, 0=Standby
      1   reserved        (0x05 observed)
      2   reserved        (u16, 0x0100 observed)
      4   reserved        (u16, 0x0034 observed)
      6   grid_voltage_V  ×0.1 V
      8   grid_current_A  ×0.1 A  (single byte)
      9   padding         0x00
      10  ac_power_W      ×1 W
      12  grid_freq_Hz    ×0.01 Hz
      14  vpv1_V          ×0.1 V
      16  vpv2_V          ×0.1 V
      18  vpv3_V          ×0.1 V
      20  vpv4_V          ×0.1 V
      22  ipv1_A          ×0.1 A  (non-zero when channel is producing)
      24  ipv2_A          ×0.1 A
      26  ipv3_A          ×0.1 A
      28  ipv4_A          ×0.1 A
      30  ppv1_W          ×1 W
      32  ppv2_W          ×1 W
      34  ppv3_W          ×1 W
      36  ppv4_W          ×1 W
      38  mppt_mode       (observed: 2)
      40  e_total_kWh     ×0.1 kWh
      42  reserved        0
      44  e_today_kWh     ×0.1 kWh
      46  temperature1_C  ×1 °C
      48  temperature2_C  ×1 °C
      50  status_flags
      52  reserved / unknown (3 × u16)
    """
    if not _check_common_header(data, FRAME_LENGTH_4IN1, FUNC_CODE_4IN1):
        return None

    OFF = _DATA_OFF_4IN1

    def u16(off: int) -> int:
        return struct.unpack_from("<H", data, OFF + off)[0]

    def u8(off: int) -> int:
        return data[OFF + off]

    wifi_sn = data[0x08:0x1D].rstrip(b"\x00").decode("ascii", errors="replace")
    inv_sn  = data[0x25:0x3A].rstrip(b"\x00").decode("ascii", errors="replace")

    # Rated power and DSP firmware version live in the extra block at 0x3A
    rated_power = struct.unpack_from("<H", data, 0x3A)[0]
    dsp_fw = f"{data[0x3C]:03d}.{data[0x3D]:02d}"

    # Per-channel power; report None when a channel isn't producing
    def _chan(vpv_off: int, ipv_off: int, ppv_off: int) -> tuple:
        vpv = u16(vpv_off) / 10.0
        ipv = u16(ipv_off) / 10.0
        ppv = u16(ppv_off)
        return vpv, (ipv if ipv > 0 else None), (ppv if ppv > 0 else None)

    vpv1, ipv1, ppv1 = _chan(14, 22, 30)
    vpv2, ipv2, ppv2 = _chan(16, 24, 32)
    vpv3, ipv3, ppv3 = _chan(18, 26, 34)
    vpv4, ipv4, ppv4 = _chan(20, 28, 36)

    ppv_values = [p for p in (ppv1, ppv2, ppv3, ppv4) if p is not None]
    pdc_total: int | None = sum(ppv_values) if ppv_values else None

    return {
        "inverter_model": "4in1",
        "wifi_sn": wifi_sn,
        "inverter_sn": inv_sn,
        "rated_power_W": rated_power,
        "dsp_fw": dsp_fw,
        "run_mode": u8(0),
        "grid_voltage_V": u16(6) / 10.0,
        "grid_current_A": u8(8) / 10.0,
        "ac_power_W": u16(10),
        "grid_freq_Hz": u16(12) / 100.0,
        "vpv1_V": vpv1,
        "vpv2_V": vpv2,
        "vpv3_V": vpv3,
        "vpv4_V": vpv4,
        "ipv1_A": ipv1,
        "ipv2_A": ipv2,
        "ipv3_A": ipv3,
        "ipv4_A": ipv4,
        "ppv1_W": ppv1,
        "ppv2_W": ppv2,
        "ppv3_W": ppv3,
        "ppv4_W": ppv4,
        "pdc_total_W": pdc_total,
        "e_total_kWh": u16(40) / 10.0,
        "e_today_kWh": u16(44) / 10.0,
        "temperature1_C": u16(46),
        "temperature2_C": u16(48),
        "status_flags": u16(50),
        "mppt_mode": u16(38),
    }


def decode_solax_frame(data: bytes) -> dict[str, Any] | None:
    """Decode a SolaX Cloud $$ binary frame (function code 0x1C, real-time data).

    Returns a dict of parsed values, or None if the frame is invalid.

    All multi-byte integers in the frame are little-endian.

    Other observed frame types (all rejected by this decoder):
      79-byte  (0x4F): Compact start-up frame — function code 0x1C but missing
                       the inverter-SN section and the first 7 data bytes.
                       Sent during the initial boot sequence.
      64-byte  (0x40): Minimal handshake frame — function code 0x1C, contains
                       only rated_power + const_0x0205, no real-time data.
                       Part of the same boot sequence.
      46-byte  (0x2E): Firmware-version response — function code 0x0E,
                       contains an ASCII firmware string (e.g. "05.03").
      158-byte (0x9E): Configuration parameter dump — function code 0x1C but
                       47 extra bytes of parameter data appended.  The bytes at
                       the e_total/e_today offsets contain garbage (e.g. 2944,
                       yielding the spurious 294.4 kWh value seen in logs).
                       Rejected by the exact-length check below.
    """
    if len(data) < 2 or data[:2] != FRAME_MAGIC:
        _LOGGER.debug("Not a $$ frame (len=%d)", len(data))
        return None

    length = len(data)
    if length == FRAME_LENGTH_2IN1:
        result = _decode_2in1(data)
        if result is None:
            _LOGGER.warning("107-byte frame rejected (bad invariants or CRC)")
        return result

    if length == FRAME_LENGTH_4IN1:
        result = _decode_4in1(data)
        if result is None:
            _LOGGER.warning("146-byte frame rejected (bad func code or CRC)")
        return result

    _LOGGER.debug("Unrecognised frame length %d — not a real-time data frame", length)
    return None
