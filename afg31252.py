"""Send a complete ArbDraw record to the AFG31252 in Basic or Advanced mode."""

from contextlib import closing
from dataclasses import dataclass
import math
import re
import time

import pyvisa


ADAPTER = "tek-afg31252"
DAC_MAX = 16382
MAX_POINTS = 131072
# Largest record qualified for full VXI-11 readback on firmware 1.6.5.
LAN_READBACK_POINTS_1_6_5 = 16000


class AdapterError(ValueError):
    code = "afg31252_transfer_error"


def number(value, name):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise AdapterError(f"{name} must be a finite number.")
    return value


def encoding_range(low, high, impedance):
    if math.isnan(impedance) or impedance < 1:
        raise AdapterError("Unexpected AFG load impedance.")
    gain = 1 if impedance > 10000 else impedance / (50 + impedance)
    peak = 5 * gain
    if low < -peak or high > peak:
        raise AdapterError(f"Requested levels exceed ±{peak:g} V at the configured load.")
    # A flat or sub-minimum-span record needs a finite analog output range.
    span = max(high - low, 0.002 * gain)
    base = max(-peak, min((low + high - span) / 2, peak - span))
    return base, span


@dataclass(frozen=True)
class Record:
    values: list
    low: float
    high: float
    frequency: float

    @classmethod
    def parse(cls, document):
        if (not isinstance(document, dict) or document.get("schema") != "arbdraw.waveform"
                or type(document.get("version")) is not int or document["version"] != 1):
            raise AdapterError("Expected an ArbDraw version 1 selected-channel document.")
        wave, awg = document.get("waveform"), document.get("AWG")
        if not isinstance(wave, dict) or not isinstance(awg, dict):
            raise AdapterError("Expected waveform and AWG settings.")
        values, count = wave.get("values"), wave.get("sampleCount")
        if (not isinstance(values, list) or type(count) is not int or len(values) != count
                or not 2 <= count <= MAX_POINTS or awg.get("sampleCount", count) != count):
            raise AdapterError("Expected 2 to 131072 samples with matching point counts.")
        low = number(wave.get("lowVoltage"), "lowVoltage")
        high = number(wave.get("highVoltage"), "highVoltage")
        if not -5 <= low <= high <= 5:
            raise AdapterError("Declared levels exceed the ±5 V high-impedance range.")
        if any(not low <= number(v, "sample voltage") <= high for v in values):
            raise AdapterError("A sample lies outside the declared voltage levels.")
        frequency = number(awg.get("frequencyHz"), "AWG record repetition frequency")
        if not 0.001 <= frequency <= 125e6:
            raise AdapterError("Arbitrary record repetition must be 1 mHz to 125 MHz.")
        clock = 2e9 if count <= 16384 else 250e6
        if count * frequency > clock:
            raise AdapterError(f"Playing every point of this record requires more than {clock:g} Sa/s.")
        return cls(values, low, high, frequency)

    def encode(self, impedance):
        base, span = encoding_range(self.low, self.high, impedance)
        codes = [round(DAC_MAX * (v - base) / span) for v in self.values]
        return codes, span, base + span / 2


def check_errors(device, *, startup=False):
    response = device.query("SYST:ERR?").strip()
    if startup and response.partition(",")[0].strip() == "-500":
        # A reboot queues a power-on event. Check the next entry so a real
        # instrument error behind it still stops the transfer before any write.
        response = device.query("SYST:ERR?").strip()
    if response.split(",", 1)[0].strip() not in {"0", "+0"}:
        raise AdapterError(f"AFG31252 error queue returned {response}.")


def names_bank(shape, channel):
    return shape in {f"EMEM{channel}", f"EMEMORY{channel}"}


def identify(device):
    identity = device.query("*IDN?").strip()
    if [s.strip().upper() for s in identity.split(",")[:2]] != ["TEKTRONIX", "AFG31252"]:
        raise AdapterError(f"Expected TEKTRONIX,AFG31252. Received {identity!r}.")
    return identity


def transfer(device, record, channel, enable, identity, is_lan):
    src, out, memory = f"SOUR{channel}", f"OUTP{channel}", f"EMEM{channel}"
    if device.query("SEQC:STAT?").strip() != "0" or device.query(f"{src}:RMOD?").strip() != "CONT":
        raise AdapterError("Select Basic mode and Continuous on the destination channel.")
    for property_name in ("FREQ", "VOLT"):
        if device.query(f"{src}:{property_name}:CONC?").strip() != "0":
            raise AdapterError(f"Turn off {property_name} channel coupling before sending.")
    other = 3 - channel
    other_shape = device.query(f"SOUR{other}:FUNC?").strip().upper()
    if names_bank(other_shape, channel):
        raise AdapterError(f"The other channel uses {memory}. Select a different source there first.")
    # Firmware 1.6.5 reports EMEM for either bank. A live output may share
    # the memory about to be overwritten, even when the channel numbers differ.
    if other_shape in {"EMEM", "EMEMORY"} and device.query(f"OUTP{other}?").strip() != "0":
        raise AdapterError(f"CH{other} is on and reports an unspecified edit memory. "
                           f"Turn CH{other} off before replacing {memory}.")
    impedance = float(device.query(f"{out}:IMP?"))
    codes, amplitude, offset = record.encode(impedance)
    lan_1_6_5 = is_lan and re.search(r"\bFV:1\.6\.5(?:$|[\s,])", identity, re.I) is not None
    acknowledged_only = lan_1_6_5 and len(codes) > LAN_READBACK_POINTS_1_6_5
    check_errors(device)

    try:
        device.write(f"{out} OFF")
        if device.query(f"{out}?").strip() != "0":
            raise AdapterError("Could not verify that the destination output is off.")
        device.write_binary_values(f"TRAC:DATA {memory},", codes, datatype="H", is_big_endian=True)
        if acknowledged_only:
            # Firmware 1.6.5 can reject VXI-11 queries while loading a large bank.
            time.sleep(1)
        if device.query("*OPC?").strip() != "1":
            raise AdapterError(f"The AFG did not complete the upload to {memory}.")
        check_errors(device)
        if not acknowledged_only:
            # Keep individual VXI-11 reads small even when the complete reply fits.
            read_options = {"chunk_size": 4096, "delay": max(device.query_delay, 0.6)} if lan_1_6_5 else {}
            readback = device.query_binary_values(f"TRAC:DATA? {memory}", datatype="H",
                                                  is_big_endian=True, expect_termination=False, **read_options)
            if readback != codes:
                raise AdapterError(f"{memory} readback differs from the uploaded DAC words.")
        device.write(f"{src}:FUNC {memory}")
        device.write(f"{src}:FREQ {record.frequency:.15g}")
        device.write(f"{out}:POL NORM")
        device.write(f"{src}:VOLT:UNIT VPP")
        device.write(f"{src}:VOLT:OFFS 0")
        device.write(f"{src}:VOLT {amplitude:.15g}")
        device.write(f"{src}:VOLT:OFFS {offset:.15g}")
        check_errors(device)
        selected = device.query(f"{src}:FUNC?").strip().upper()
        if selected not in {"EMEM", "EMEMORY"} and not names_bank(selected, channel):
            raise AdapterError(f"The destination channel did not select {memory}.")
        for setting, expected, tolerance in (
            ("FREQ", record.frequency, 5e-7), ("VOLT", amplitude, 0.00005),
            ("VOLT:OFFS", offset, 0.0005),
        ):
            actual = float(device.query(f"{src}:{setting}?"))
            if not math.isclose(actual, expected, rel_tol=0.0005, abs_tol=tolerance):
                raise AdapterError(f"{setting} read back {actual:g}, expected {expected:g}.")
        if enable:
            device.write(f"{out} ON")
        if device.query(f"{out}?").strip() != str(int(enable)):
            raise AdapterError("Unexpected output state after upload.")
        check_errors(device)
    except Exception as error:
        try:
            device.write(f"{out} OFF")
        except Exception as cleanup_error:
            raise AdapterError(
                f"Transfer failed ({error}). Could not turn CH{channel} off: {cleanup_error}. "
                "Check the output state on the instrument."
            ) from error
        raise
    confirmation = (f"AFG acknowledged {len(codes)} points in {memory}. Individual samples were not "
                    "read back. Verified settings" if acknowledged_only else
                    f"Verified {len(codes)} points in {memory}")
    return {
        "status": "sent", "adapter": ADAPTER, "identity": identity, "channel": channel,
        "points": len(codes), "frequency_hz": record.frequency, "output_enabled": enable,
        "sample_readback_verified": not acknowledged_only,
        "message": f"{confirmation} on CH{channel} at "
                   f"{record.frequency:g} Hz. Output is {'on' if enable else 'off'}.",
    }


def send_waveform(request):
    resource = request.get("resource", "")
    if not isinstance(resource, str) or not re.fullmatch(
        r"(?:USB\d*::(?:0x[0-9a-f]+|\d+)::(?:0x[0-9a-f]+|\d+)::[^:\s]+(?:::\d+)?"
        r"|TCPIP\d*::[\w.-]+(?:::inst\d+)?)::INSTR",
        resource, re.IGNORECASE,
    ):
        raise AdapterError("Select the AFG31252 USB or VXI-11 LAN INSTR resource.")
    options = request.get("options", {})
    if not isinstance(options, dict) or options.keys() - {"channel", "enable_output", "target_points"}:
        raise AdapterError("Unknown AFG31252 transfer option.")
    channel, enable = options.get("channel", 1), options.get("enable_output", False)
    if type(channel) is not int or channel not in (1, 2) or type(enable) is not bool:
        raise AdapterError("Expected channel 1 or 2 and a boolean enable_output.")
    doc = request.get("waveform")
    advanced = (isinstance(doc, dict) and isinstance(doc.get("AWG"), dict)
                and doc["AWG"].get("profileId") == "tek-afg31252-advanced")
    if not advanced and "target_points" in options:
        raise AdapterError("Select the Advanced profile to expand an editor record.")
    record = None if advanced else Record.parse(doc)
    try:
        with closing(pyvisa.ResourceManager()) as manager, manager.open_resource(resource) as device:
            device.timeout = 30000
            device.write_termination = "\n"
            is_lan = resource.upper().startswith("TCPIP")
            if is_lan:
                # Firmware 1.6.5 can respond to an immediate VXI-11 read with
                # VI_ERROR_INV_PROT while an edit-memory update is in progress.
                device.query_delay = 0.1
            for name, value in request.get("pyvisa_options", {}).items():
                if name not in {"read_termination", "write_termination", "query_delay", "send_end"}:
                    raise AdapterError(f"Unknown VISA session option {name}.")
                setattr(device, name, value)
            identity = identify(device)
            check_errors(device, startup=True)
            if advanced:
                from afg31252_advanced import transfer_advanced
                device.timeout = 120000
                return transfer_advanced(device, request, channel, enable, identity)
            return transfer(device, record, channel, enable, identity, is_lan)
    except pyvisa.errors.VisaIOError as error:
        raise AdapterError(f"VISA communication with the AFG31252 failed: {error}") from error


send_waveform.packed_sample_formats = ("s16le",)
