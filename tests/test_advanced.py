from io import BytesIO
import struct
import unittest
from unittest.mock import patch

from afg31252 import AdapterError
from afg31252_advanced import destination, transfer_advanced, waveform_file


def record(count, values=None):
    wave = {"sampleCount": count, "lowVoltage": -0.5, "highVoltage": 0.5}
    if values is not None:
        wave["values"] = values
    return {"waveform": {"schema": "arbdraw.waveform", "version": 1,
                         "AWG": {"frequencyHz": 125, "sampleCount": count}, "waveform": wave}}


class AdvancedTests(unittest.TestCase):
    def test_channel_two_receives_multiple_native_blocks_and_arms_with_output_off(self):
        class Generator:
            def __init__(self):
                self.replies = {"*OPT?": "", "*OPC?": "1", "SYST:ERR?": '0,"No error"',
                                "OUTP1?": "0", "OUTP2?": "0", "MMEM:CDIR?": '"M:"',
                                "SEQC:STAT?": "1", "SEQC:RSTAT?": "0", "SEQ:LENG?": "0",
                                "SEQC:RMOD?": "CONT", "OUTP2:IMP?": "50", "MMEM:CAT?": "",
                                "SOUR2:VOLT:CONC?": "0"}
                self.blocks = []
                self.commands = []

            def query(self, cmd):
                if cmd.startswith("WLIST:WAV:LENG? "):
                    return "168"
                return self.replies[cmd]

            def write(self, cmd):
                self.commands.append(cmd)
                if cmd == "SEQC:RUN":
                    self.replies["SEQC:RSTAT?"] = "1"
                    return
                key, value = cmd.split(" ", 1)
                self.replies[key + "?"] = value

            def write_raw(self, cmd):
                self.blocks.append(cmd)

        device = Generator()
        with patch("afg31252_advanced.time.sleep"), patch("afg31252_advanced.CHUNK_BYTES", 128):
            result = transfer_advanced(device, record(168, [-0.5, 0.5] * 84), 2, False, "FV:1.6.5")
        encoded = bytearray()
        for cmd in device.blocks:
            prefix, binary = cmd.split(b"#", 1)
            self.assertTrue(prefix.startswith(b'DATA:FILE "AD2_'))
            self.assertTrue(prefix.endswith(b'",848,'))
            digits = int(binary[:1])
            size = int(binary[1:1 + digits])
            self.assertLessEqual(size, 128)
            self.assertEqual(len(binary), 1 + digits + size + 1)
            self.assertEqual(binary[-1:], b"\n")
            encoded.extend(binary[digits+1:-1])
        self.assertEqual(struct.unpack_from("<168h", encoded, 512), (-32764, 32764) * 84)
        self.assertEqual(device.replies["SEQ:ELEM1:WAV2?"], '"' + result["file"] + '"')
        self.assertEqual(device.replies["SEQC:SOUR2:SCAL?"], "100")
        self.assertLess(device.commands.index("SEQC:RUN"), device.commands.index("SOUR2:VOLT 1"))
        self.assertNotIn("OUTP2 ON", device.commands)
        self.assertFalse(result["output_enabled"])

    def test_native_reference_format_across_chunks(self):
        words = (-32768, -16384, 0, 32767) * 256
        request = dict(record(len(words)), packed_samples=BytesIO(struct.pack("<1024h", *words)))
        with patch("afg31252_advanced.CHUNK_BYTES", 74), waveform_file(request) as result:
            file, _, count, rate, low, high = result
            self.assertEqual((count, rate, low, high), (1024, 128000, -0.5, 0.5))
            data = file.read()
        self.assertEqual(len(data), 512 + 2 * count)
        self.assertEqual(struct.unpack_from("<16sIII", data), (b"TEKAFG30K".ljust(16, b"\0"), 20050114, 1024, 1))
        self.assertEqual(struct.unpack_from("<dd", data, 440), (2, 0))
        self.assertEqual(struct.unpack_from("<1024h", data, 512), (-32764, -16380, 0, 32764) * 256)

    def test_editor_interpolation_preserves_duration_and_wraps(self):
        request = dict(record(2, [-0.5, 0.5]), options={"target_points": 168})
        with waveform_file(request) as (file, _, count, rate, *_):
            file.seek(512)
            codes = struct.unpack("<168h", file.read())
        self.assertEqual((count, rate, rate / count), (168, 21000, 125))
        self.assertEqual(codes[::42], (-32764, 0, 32764, 0))
        self.assertEqual(codes[1], codes[-1])

    def test_dc_at_load_limit_uses_the_edge_of_a_finite_analog_range(self):
        request = record(168, [2.5] * 168)
        request["waveform"]["waveform"].update(lowVoltage=2.5, highVoltage=2.5)
        with waveform_file(request, impedance=50) as (file, _, count, _, low, high):
            file.seek(512)
            self.assertEqual(struct.unpack("<168h", file.read()), (32764,) * count)
        self.assertAlmostEqual(high - low, 0.001)
        self.assertEqual(high, 2.5)

    def test_limits_short_trailing_and_conflicting_input(self):
        for request in [
            dict(record(167), packed_samples=BytesIO()),
            dict(record(168), packed_samples=BytesIO(bytes(334))),
            dict(record(168), packed_samples=BytesIO(bytes(337))),
            dict(record(168, [0] * 168), packed_samples=BytesIO(bytes(336))),
            dict(record(168), options={"target_points": 134217729}),
            dict(record(168, [0] * 168), options={"target_points": 167}),
            dict(record(168, [0] * 168), options={"target_points": 134217728}),
        ]:
            with self.assertRaises(AdapterError), waveform_file(request):
                self.fail("Invalid record reached instrument transfer")

    def test_incomplete_transfer_names_preserve_previous_files(self):
        catalog = '"AD1_test.tfwx,,250","AD2_test.tfwx,,848"'
        self.assertEqual(destination(catalog, 1, "test", 848), ("AD1_test_1.tfwx", False))
        self.assertEqual(destination(catalog, 2, "test", 848), ("AD2_test.tfwx", True))

    def test_running_sequencer_is_preserved(self):
        class RunningAFG:
            def __init__(self):
                self.writes = []
            def query(self, cmd):
                return {"*OPT?": "AFG3MEM", "OUTP1?": "0", "OUTP2?": "0", "OUTP2:IMP?": "50",
                        "SEQC:STAT?": "1", "SEQC:RSTAT?": "1", "SEQ:LENG?": "1", "SEQC:RMOD?": "CONT",
                        "SEQ:ELEM1:WAV1?": '""', "SEQ:ELEM1:WAV2?": '"M:/user.tfwx"',
                        "SOUR2:VOLT:CONC?": "0"}[cmd]
            def write(self, cmd):
                self.writes.append(cmd)
        device = RunningAFG()
        with self.assertRaisesRegex(AdapterError, "Stop Advanced"):
            transfer_advanced(device, record(168, [0] * 168), 2, True, "FV:1.6.5")
        self.assertNotIn("SEQC:STOP", device.writes)
