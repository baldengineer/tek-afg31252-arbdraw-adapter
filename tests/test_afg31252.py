import json
import importlib.util
import os
import secrets
import threading
import unittest
from unittest.mock import MagicMock, patch
from urllib.request import Request, urlopen

from pyvisa.resources import MessageBasedResource

from afg31252 import AdapterError, LAN_READBACK_POINTS_1_6_5, MAX_POINTS, Record, send_waveform


def document(values=None):
    values = [-1, 0, 1, 0.5] if values is None else values
    return {"schema": "arbdraw.waveform", "version": 1,
            "AWG": {"frequencyHz": 1000, "sampleCount": len(values)},
            "waveform": {"frequencyHz": 2000, "cycles": 2, "sampleCount": len(values),
                         "highVoltage": 1, "lowVoltage": -1, "values": values}}


class FakeAFG:
    # Exercise PyVISA's real SCPI block framing all the way to write_raw.
    write_binary_values = MessageBasedResource.write_binary_values
    write_termination = _write_termination = "\n"
    encoding = _encoding = "ascii"

    def __init__(self, channel):
        self.channel = channel
        self.writes = []
        self.binary = b""
        self.replies = {
            "*IDN?": "TEKTRONIX,AFG31252,TEST,1", "*OPC?": "1", "SYST:ERR?": '0,"No error"',
            "SEQC:STAT?": "0", f"SOUR{channel}:RMOD?": "CONT",
            f"SOUR{channel}:FREQ:CONC?": "0", f"SOUR{channel}:VOLT:CONC?": "0",
            f"SOUR{3-channel}:FUNC?": "EMEM", f"OUTP{3-channel}?": "0", f"OUTP{channel}:IMP?": "50",
        }

    def write(self, command):
        self.writes.append(command)
        key, value = command.split(" ", 1)
        self.replies[key + "?"] = {"OFF": "0", "ON": "1", "EMEM1": "EMEM", "EMEM2": "EMEM"}.get(value, value)

    def write_raw(self, data):
        self.writes.append("block")
        self.binary = data
        return len(data)

    def query(self, command):
        return self.replies[command]

    def query_binary_values(self, command, **kwargs):
        assert command == f"TRAC:DATA? EMEM{self.channel}"
        assert kwargs["datatype"] == "H" and kwargs["is_big_endian"]
        return [0, 8191, 16382, 12286]


class UploadTests(unittest.TestCase):
    def send(self, afg, *, resource="USB0::0x0699::0x035E::TEST::INSTR", doc=None, **options):
        manager = MagicMock()
        manager.open_resource.return_value.__enter__.return_value = afg
        with patch("afg31252.pyvisa.ResourceManager", return_value=manager):
            try:
                return send_waveform({"resource": resource, "waveform": doc or document(), "options": options})
            finally:
                manager.close.assert_called_once()
                manager.open_resource.return_value.__exit__.assert_called_once()

    def test_binary_and_output_state_on_each_channel(self):
        for channel in (1, 2):
            afg = FakeAFG(channel)
            result = self.send(afg, channel=channel, enable_output=channel == 2)
            self.assertEqual(afg.binary, f"TRAC:DATA EMEM{channel},#18".encode() +
                             bytes.fromhex("0000 1fff 3ffe 2ffe 0a"))
            self.assertEqual(afg.writes[0], f"OUTP{channel} OFF")
            self.assertIn(f"SOUR{channel}:FREQ 1000", afg.writes)
            self.assertEqual(result["output_enabled"], channel == 2)
            self.assertEqual(afg.replies[f"OUTP{channel}?"], str(channel - 1))
            json.dumps(result, allow_nan=False)

    def test_refuses_wrong_target_coupled_or_shared_memory_before_writing(self):
        for key, value in [("*IDN?", "TEKTRONIX,MSO58B,X,1"), ("SEQC:STAT?", "1"),
                           ("SOUR1:FREQ:CONC?", "1"), ("SOUR2:FUNC?", "EMEM1"), ("OUTP2?", "1")]:
            afg = FakeAFG(1)
            afg.replies[key] = value
            with self.assertRaises(AdapterError):
                self.send(afg)
            self.assertEqual(afg.writes, [])

    def test_power_on_event_is_accepted_only_at_startup(self):
        power_on, no_error = '-500,"Power on"', '0,"No error"'
        for entries, failure in [
            ([power_on, no_error], None),
            ([power_on, '-113,"Undefined header"'], "Undefined header"),
            ([no_error, power_on], "Power on"),
        ]:
            with self.subTest(entries=entries):
                afg = FakeAFG(1)
                query = afg.query
                queue = iter(entries)
                afg.query = lambda cmd: next(queue, no_error) if cmd == "SYST:ERR?" else query(cmd)
                if failure:
                    with self.assertRaisesRegex(AdapterError, failure):
                        self.send(afg)
                    self.assertEqual(afg.writes, [])
                else:
                    self.assertEqual(self.send(afg)["status"], "sent")

    def test_verification_failure_leaves_output_off(self):
        afg = FakeAFG(2)
        afg.query_binary_values = lambda *args, **kwargs: [0, 8191]
        with self.assertRaisesRegex(AdapterError, "readback"):
            self.send(afg, channel=2, enable_output=True)
        self.assertEqual(afg.writes[-1], "OUTP2 OFF")
        self.assertNotIn("OUTP2 ON", afg.writes)

    def test_large_record_acknowledgement_is_limited_to_affected_lan_firmware(self):
        lan = "TCPIP0::afg::inst0::INSTR"
        usb = "USB0::0x0699::0x035E::TEST::INSTR"
        for resource, version, count, verified in [
            (lan, "1.6.5", LAN_READBACK_POINTS_1_6_5, True),
            (lan, "1.6.5", LAN_READBACK_POINTS_1_6_5 + 1, False),
            (lan, "1.6.5", MAX_POINTS, False),
            (lan, "1.6.50", MAX_POINTS, True),
            (usb, "1.6.5", MAX_POINTS, True),
        ]:
            with self.subTest(resource=resource, version=version, count=count):
                afg = FakeAFG(1)
                afg.replies["*IDN?"] += f" FV:{version}"
                afg.query_binary_values = MagicMock(return_value=[8191] * count)
                with patch("afg31252.time.sleep"):
                    result = self.send(afg, doc=document([0] * count), resource=resource)
                self.assertEqual(afg.query_binary_values.called, verified)
                if verified:
                    read_options = afg.query_binary_values.call_args.kwargs
                    if resource == lan and version == "1.6.5":
                        self.assertEqual(read_options["chunk_size"], 4096)
                        self.assertGreaterEqual(read_options["delay"], 0.6)
                    else:
                        self.assertNotIn("chunk_size", read_options)
                self.assertEqual(result["sample_readback_verified"], verified)
                self.assertEqual("Individual samples were not read back" in result["message"], not verified)
                self.assertEqual(len(afg.binary.split(b",", 1)[1]), 2 + len(str(2 * count)) + 2 * count + 1)

    def test_large_upload_requires_completion_before_selecting_memory(self):
        afg = FakeAFG(1)
        afg.replies["*IDN?"] += " FV:1.6.5"
        afg.replies["*OPC?"] = "0"
        with patch("afg31252.time.sleep"), self.assertRaisesRegex(AdapterError, "did not complete"):
            self.send(afg, resource="TCPIP0::afg::INSTR", doc=document([0] * MAX_POINTS), enable_output=True)
        self.assertNotIn("SOUR1:FUNC EMEM1", afg.writes)
        self.assertEqual(afg.writes[-1], "OUTP1 OFF")

    def test_point_limits_and_tier_transition(self):
        for count in (2, 16384, 16385, MAX_POINTS):
            doc = document([0] * count)
            limit = 2e9 if count <= 16384 else 250e6
            doc["AWG"]["frequencyHz"] = min(125e6, limit / count)
            self.assertEqual(len(Record.parse(doc).values), count)
            doc["AWG"]["frequencyHz"] *= 1.01
            with self.assertRaises(AdapterError):
                Record.parse(doc)
        for values in ([0], [0] * (MAX_POINTS + 1), [False, 0], [float("nan"), 0],
                       [0, float("inf")], ["0", 0], [0, 2]):
            with self.assertRaises(AdapterError):
                Record.parse(document(values))
        doc = document()
        doc["waveform"]["sampleCount"] += 1
        with self.assertRaises(AdapterError):
            Record.parse(doc)

    def test_flat_and_small_signals_retain_absolute_voltage(self):
        for low, high in [(0, 0), (2.5, 2.5), (-2.5, -2.5), (0.15, 0.1501)]:
            codes, span, offset = Record([low, high], low, high, 1000).encode(50)
            self.assertGreaterEqual(span, 0.001)
            for code, expected in zip(codes, [low, high]):
                self.assertAlmostEqual((code / 16382 - 0.5) * span + offset, expected, places=7)
        with self.assertRaises(AdapterError):
            Record([0, 3], 0, 3, 1000).encode(50)

    def test_invalid_options_or_transport_never_open_visa(self):
        with patch("afg31252.pyvisa.ResourceManager") as manager:
            for changes in [{"options": {"channel": True}}, {"options": {"channel": 3}},
                            {"options": {"enable_output": 1}}, {"options": {"persist": True}},
                            {"resource": "TCPIP0::scope::5025::SOCKET"}]:
                with self.assertRaises(AdapterError):
                    send_waveform({"resource": "USB0::0x0699::0x035E::TEST::INSTR",
                                   "waveform": document(), **changes})
            manager.assert_not_called()

    @unittest.skipUnless(importlib.util.find_spec("python_bridge"), "requires the ArbDraw bridge")
    def test_http_send_through_installed_entry_point(self):
        from python_bridge.server import BridgeService, create_server, discover_adapters

        service = BridgeService(adapters=discover_adapters())
        token = secrets.token_urlsafe(32)
        with patch.dict(os.environ, ARBDRAW_BRIDGE_TOKEN=token), create_server("127.0.0.1", 0, service) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                afg = FakeAFG(2)
                manager = MagicMock()
                manager.open_resource.return_value.__enter__.return_value = afg
                request = Request(
                    f"http://127.0.0.1:{server.server_port}/api/v1/waveforms/send",
                    data=json.dumps({"adapter": "tek-afg31252", "waveform": document(),
                                     "resource": "TCPIP0::test-afg::inst0::INSTR",
                                     "options": {"channel": 2}}).encode(),
                    headers={"Content-Type": "application/json", "X-ArbDraw-Token": token},
                )
                with patch("afg31252.pyvisa.ResourceManager", return_value=manager), urlopen(request, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.load(response)["channel"], 2)
                self.assertTrue(afg.binary.startswith(b"TRAC:DATA EMEM2,"))
                self.assertEqual(afg.query_delay, 0.1)
            finally:
                server.shutdown()
                thread.join()
