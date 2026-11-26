"""Advanced-mode file transfer for the AFG31252, firmware 1.6.5 or newer."""

from array import array
from contextlib import contextmanager
from hashlib import sha256
import math
import re
import struct
import sys
from tempfile import TemporaryFile
import time

from afg31252 import ADAPTER, AdapterError, check_errors, encoding_range, number


BASE_POINTS = 16 * 1024**2
MAX_POINTS = 128 * 1024**2
MIN_POINTS = 168
CHUNK_BYTES = 512 * 1024
DAC_PEAK = 8191
FILE_VPP = 2.0
PREVIEW_POINTS = 412


@contextmanager
def waveform_file(request, impedance=math.inf):
    """Encode volts or a packed signed PCM stream into a bounded-memory Tek file."""
    doc = request["waveform"]
    wave, awg = doc.get("waveform"), doc.get("AWG")
    if (doc.get("schema") != "arbdraw.waveform" or doc.get("version") != 1
            or not isinstance(wave, dict) or not isinstance(awg, dict)):
        raise AdapterError("Expected a version 1 selected-channel waveform.")
    source_count = wave.get("sampleCount")
    if type(source_count) is not int or source_count < 2 or awg.get("sampleCount") != source_count:
        raise AdapterError("Expected matching source point counts.")
    count = request.get("options", {}).get("target_points", source_count)
    if type(count) is not int or not max(MIN_POINTS, source_count) <= count <= MAX_POINTS:
        raise AdapterError(f"Advanced mode requires {MIN_POINTS} to {MAX_POINTS} points and cannot shorten a record.")
    low, high = (number(wave.get(key), key) for key in ("lowVoltage", "highVoltage"))
    if not -5 <= low <= high <= 5:
        raise AdapterError("Advanced waveform levels must be within ±5 V.")
    base, span = encoding_range(low, high, impedance)
    def dac_code(volts):
        return max(-DAC_PEAK, min(DAC_PEAK, round(((volts - base) * 2 / span - 1) * DAC_PEAK)))
    rate = number(awg.get("frequencyHz"), "record repetition frequency") * count
    if not 1e-6 <= rate <= 2e9:
        raise AdapterError(f"{count:,} points at the requested repetition need {rate:g} Sa/s. "
                           "Choose a longer duration or fewer points to fit 1 µSa/s to 2 GSa/s.")
    packed, values = request.get("packed_samples"), wave.get("values")
    if packed is None:
        if not isinstance(values, list) or len(values) != source_count:
            raise AdapterError("Sample count does not match the voltage buffer.")
        source = array("h")
        for value in values:
            if not low <= number(value, "sample voltage") <= high:
                raise AdapterError("A sample lies outside the declared voltage interval.")
            source.append(dac_code(value))
        source.append(source[0])  # The continuous record wraps at the final interval.
    elif not callable(getattr(packed, "read", None)) or values is not None or count != source_count:
        raise AdapterError("Expected one packed sample file from the bridge.")

    with TemporaryFile() as file:
        digest = sha256()
        # Native TFWX stores signed, left-aligned 14-bit DAC samples. The
        # 412-byte front-panel preview precedes the file's amplitude and offset.
        header = bytearray(512)
        struct.pack_into("<16sIII", header, 0, b"TEKAFG30K", 20050114, count, 1)
        struct.pack_into("<dd", header, 440, FILE_VPP, 0.0)
        file.write(header)
        preview = 0
        if packed is not None:
            # One small lookup table covers every signed input word. Quantize
            # once per possible value, including both exact full-scale endpoints.
            pcm_codes = array("h", (4 * dac_code(low + i * (high - low) / 65535)
                                    for i in range(65536)))
        for start in range(0, count, CHUNK_BYTES // 2):
            size = min(CHUNK_BYTES // 2, count - start)
            if packed is not None:
                data = packed.read(size * 2)
                if len(data) != size * 2:
                    raise AdapterError("Packed sample file ended early.")
                words = array("h", data)
                if sys.byteorder != "little":
                    words.byteswap()
                codes = array("h", (pcm_codes[v + 32768] for v in words))
            elif count == source_count:
                codes = array("h", (4 * code for code in source[start:start + size]))
            else:
                codes = array("h")
                for i in range(start, start + size):
                    left, fraction = divmod(i * source_count, count)
                    code = source[left] + round((source[left + 1] - source[left]) * fraction / count)
                    codes.append(4 * code)
            while preview < PREVIEW_POINTS and preview * count // PREVIEW_POINTS < start + size:
                sample = codes[preview * count // PREVIEW_POINTS - start]
                header[28 + preview] = (sample + 4 * DAC_PEAK) * 255 // (8 * DAC_PEAK)
                preview += 1
            if sys.byteorder != "little":
                codes.byteswap()
            data = codes.tobytes()
            file.write(data)
            digest.update(data)
        if packed is not None and packed.read(1):
            raise AdapterError("Packed sample file exceeds the declared point count.")
        file.seek(0)
        file.write(header)
        digest.update(header)
        file.seek(0)
        yield file, digest.hexdigest()[:24], count, rate, base, base + span


def completed(device, stage):
    if device.query("*OPC?").strip() != "1":
        raise AdapterError(f"AFG31252 did not complete {stage}.")
    try:
        check_errors(device)
    except AdapterError as error:
        raise AdapterError(f"While {stage}: {error}") from error


def destination(catalog, channel, digest, total):
    """Reuse a completed transfer, or choose a free name after an interrupted transfer."""
    stem = f"AD{channel}_{digest}"
    for attempt in range(100):
        suffix = f"_{attempt}" if attempt else ""
        name = f"{stem}{suffix}.tfwx"
        match = re.search(r'"' + re.escape(name) + r',,(\d+)"', catalog, re.I)
        if match is None or int(match.group(1)) == total:
            return name, match is not None
    raise AdapterError("Too many incomplete copies of this waveform in AFG internal storage.")


def upload_file(device, file, digest, count, channel):
    total = 512 + 2 * count
    # DATA:FILE takes a basename at the current mass-memory directory.
    directory = device.query("MMEM:CDIR?").strip().strip('"')
    device.write('MMEM:CDIR "M:/"')
    try:
        name, existing = destination(device.query("MMEM:CAT?"), channel, digest, total)
        if not existing:
            while block := file.read(CHUNK_BYTES):
                size = str(len(block))
                prefix = f'DATA:FILE "{name}",{total},#{len(size)}{size}'.encode("ascii")
                device.write_raw(prefix + block + b"\n")
                completed(device, "transferring the waveform file")
        return f"M:/{name}"
    finally:
        if directory and directory.rstrip("/") != "M:":
            device.write(f'MMEM:CDIR "{directory}"')


def transfer_advanced(device, request, channel, enable, identity):
    version = re.search(r"\bFV:(\d+)\.(\d+)\.(\d+)", identity, re.I)
    if not version or tuple(map(int, version.groups())) < (1, 6, 5):
        raise AdapterError("Advanced file upload requires AFG31252 firmware 1.6.5 or newer.")
    impedance = float(device.query(f"OUTP{channel}:IMP?"))
    with waveform_file(request, impedance) as (file, digest, count, rate, low, high):
        options = device.query("*OPT?").strip().upper()
        if count > BASE_POINTS and not any(flag in options for flag in ("AFG3MEM", "AFG3TRIAL", "AFG3DEMO")):
            raise AdapterError(f"This record exceeds the standard {BASE_POINTS}-point memory.")
        if any(device.query(f"OUTP{ch}?").strip() != "0" for ch in (1, 2)):
            raise AdapterError("Turn both outputs off before changing the shared Advanced-mode clock.")
        was_basic = device.query("SEQC:STAT?").strip() == "0"
        started_here = False
        try:
            if was_basic:
                device.write("SEQC:STAT ON")
                time.sleep(1)
                completed(device, "entering Advanced mode")
                if any(device.query(f"OUTP{ch}?").strip() != "0" for ch in (1, 2)):
                    raise AdapterError("Turn both Advanced outputs off before preparing a waveform.")
            running = device.query("SEQC:RSTAT?").strip() != "0"
            length = int(device.query("SEQ:LENG?"))
            mode = device.query("SEQC:RMOD?").strip()
            if length > 1 or (length and mode != "CONT" and any(
                    device.query(f"SEQ:ELEM1:WAV{ch}?").strip().strip('"') for ch in (1, 2))):
                raise AdapterError("Select a one-entry Continuous table before replacing a channel waveform.")
            other_path = device.query(f"SEQ:ELEM1:WAV{3-channel}?").strip().strip('"') if length else ""
            if other_path and (int(device.query(f'WLIST:WAV:LENG? "{other_path}"')) != count or
                               not math.isclose(float(device.query("SEQC:SRAT?")), rate, rel_tol=1e-9)):
                raise AdapterError("The other Advanced channel needs the same length and clock. "
                                   "Remove its assignment or match its timing.")
            src = f"SOUR{channel}"
            if device.query(f"{src}:VOLT:CONC?").strip() != "0":
                raise AdapterError("Turn off channel voltage coupling before sending.")
            owned = r"M:/AD[12]_[0-9a-f]{24}(?:_\d+)?\.tfwx"
            if running:
                current = device.query(f"SEQ:ELEM1:WAV{channel}?").strip().strip('"') if length else ""
                assigned = [p for p in (current, other_path) if p]
                if mode != "CONT" or length != 1 or not assigned or not all(re.fullmatch(owned, p) for p in assigned):
                    raise AdapterError("Stop Advanced playback before uploading.")
                device.write("SEQC:STOP")
                completed(device, "stopping muted playback")
            # Loading the engine can reset the physical gain of both channels.
            # Reapply the calibrated settings of an already prepared companion.
            levels = {channel: (high - low, (low + high) / 2)}
            if re.fullmatch(owned, other_path):
                other = f"SOUR{3-channel}:VOLT"
                if device.query(f"{other}:UNIT?").strip().upper() != "VPP":
                    raise AdapterError("Set the companion channel's voltage units to Vpp before sending.")
                levels[3-channel] = (float(device.query(other + "?")), float(device.query(other + ":OFFS?")))
            device.write("SEQC:RMOD CONT")
            completed(device, "selecting Continuous mode")
            path = upload_file(device, file, digest, count, channel)
            device.write(f'WLIST:WAV:IMP "{path}"')
            # VXI-11 on firmware 1.6.5 can reject an immediate read while the
            # front panel imports the file or loads the sequencer's DAC memory.
            settle = min(60, 0.5 + count / 2_000_000)
            time.sleep(settle)
            completed(device, "importing waveform")
            if int(device.query(f'WLIST:WAV:LENG? "{path}"')) != count:
                raise AdapterError("Advanced waveform-list length differs from the source.")
            if not length:
                device.write("SEQ:LENG 1")
            device.write(f'SEQ:ELEM1:WAV{channel} "{path}"')
            device.write(f"SEQC:SRAT {rate:.15g}")
            device.write(f"SEQC:SOUR{channel}:SCAL 100")
            device.write(f"SEQC:SOUR{channel}:OFFS 0")
            completed(device, "configuring playback")
            if (device.query(f"SEQ:ELEM1:WAV{channel}?").strip().strip('"') != path or
                    not math.isclose(float(device.query("SEQC:SRAT?")), rate, rel_tol=1e-8)):
                raise AdapterError("Advanced playback settings differ from the requested record.")
            started_here = True
            device.write("SEQC:RUN")
            time.sleep(settle)
            completed(device, "starting muted playback")
            if device.query("SEQC:RSTAT?").strip() != "1":
                raise AdapterError("The Advanced engine did not start.")
            for ch, (amplitude, offset) in levels.items():
                source = f"SOUR{ch}:VOLT"
                device.write(f"{source}:UNIT VPP")
                device.write(f"{source}:OFFS 0")
                device.write(f"{source} {amplitude:.12g}")
                device.write(f"{source}:OFFS {offset:.12g}")
                if (not math.isclose(float(device.query(source + "?")), amplitude, rel_tol=0.0005, abs_tol=0.00005)
                        or not math.isclose(float(device.query(source + ":OFFS?")), offset, abs_tol=0.0005)):
                    raise AdapterError(f"CH{ch} output levels differ from the requested record.")
            device.write(f"OUTP{channel}:POL NORM")
            check_errors(device)
            if enable:
                device.write(f"OUTP{channel} ON")
            if device.query(f"OUTP{channel}?").strip() != str(int(enable)):
                raise AdapterError("Unexpected Advanced output state.")
            check_errors(device)
        except Exception as error:
            try:
                device.write(f"OUTP{channel} OFF")
                if started_here:
                    device.write("SEQC:STOP")
                if was_basic:
                    device.write("SEQC:STAT OFF")
                    time.sleep(1)
            except Exception as cleanup_error:
                raise AdapterError(f"Transfer failed ({error}). Check CH{channel} on the instrument: "
                                   f"cleanup failed ({cleanup_error}).") from error
            raise
        return {"status": "sent", "adapter": ADAPTER, "identity": identity,
                "channel": channel, "points": count, "sample_rate_hz": rate,
                "frequency_hz": rate / count, "file": path, "output_enabled": enable,
                "message": f"Advanced CH{channel}: {count:,} points at {rate:g} Sa/s, "
                           f"{rate/count:g} Hz repetition. Output {'on' if enable else 'off'}."}
